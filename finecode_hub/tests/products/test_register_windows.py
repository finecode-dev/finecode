"""Registration takes turns with hidden-path windows (Task 4.7c)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any

from finecode_hub.boundaries import targets
from finecode_hub.gitsafe.runner import HubGit
from finecode_hub.gitsafe.urls import parse_remote_url
from finecode_hub.paths import (
    HubPaths,
    InstallIdentity,
    ensure_state_dir,
    server_environment,
)
from finecode_hub.products import api as _api
from finecode_hub.products import pipeline as _pipeline
from finecode_hub.records import StateLock, read_registry
from tests.support import forge
from tests.support.definitions import CONTAINER_TABLE


def _hub_and_paths(
    tmp_path: Path, log: Path, cert: Path | None
) -> tuple[HubPaths, HubGit, Path]:
    wrapper = forge.git_wrapper(tmp_path, "bin", str(log), cert)
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )
    ensure_state_dir(paths)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    environment = dict(server_environment(paths))
    environment["PATH"] = os.pathsep.join([str(wrapper), "/usr/bin", "/bin"])
    git = HubGit(
        repositories_root=paths.repositories_dir,
        environment=environment,
        user_home=home,
    )
    return paths, git, home


def _definition(primary_url: str, second_url: str) -> bytes:
    return (
        "format = 1\n"
        'templates = ["templates/personal"]\n'
        "\n"
        "[[repositories]]\n"
        'path = "."\n'
        f'url = "{primary_url}"\n'
        "\n"
        "[[repositories]]\n"
        'path = "extensions/second"\n'
        f'url = "{second_url}"\n'
        "optional = true\n" + CONTAINER_TABLE
    ).encode()


def _serve_primary(tmp_path: Path, definition: bytes) -> Path:
    primary = forge.init_repo(tmp_path / "primary")
    _ = forge.git(primary, "config", "user.name", "Test")
    _ = forge.git(primary, "config", "user.email", "test@example.com")
    _ = forge.git(primary, "config", "commit.gpgsign", "false")
    personal = primary / "templates" / "personal"
    personal.mkdir(parents=True, exist_ok=True)
    _ = (personal / "owner.toml").write_text("owner = true\n", encoding="utf-8")
    _ = (primary / "finecode-product.toml").write_bytes(definition)
    _ = forge.git(primary, "add", "-A")
    _ = forge.git(primary, "commit", "-q", "-m", "product")
    return primary


def _serve_second(tmp_path: Path) -> Path:
    second = forge.init_repo(tmp_path / "second")
    _ = forge.git(second, "config", "user.name", "Test")
    _ = forge.git(second, "config", "user.email", "test@example.com")
    _ = forge.git(second, "config", "commit.gpgsign", "false")
    _ = (second / "lib.txt").write_text("second\n", encoding="utf-8")
    _ = forge.git(second, "add", "-A")
    _ = forge.git(second, "commit", "-q", "-m", "second")
    return second


def _publish(tmp_path: Path, primary: Path, second: Path | None = None) -> None:
    target = tmp_path / "forge" / "primary.git"
    shutil.rmtree(target, ignore_errors=True)
    _ = forge.git(tmp_path, "clone", "-q", "--bare", str(primary), str(target))
    if second is not None:
        target2 = tmp_path / "forge" / "second.git"
        shutil.rmtree(target2, ignore_errors=True)
        _ = forge.git(tmp_path, "clone", "-q", "--bare", str(second), str(target2))


async def _confirmed(
    git: HubGit, primary_url: str, definition: bytes, layout: Path
) -> Any:
    remote = await git.ls_remote(
        parse_remote_url(primary_url), credentials=(), forbidden_roots=[layout]
    )
    assert remote.head_symref is not None and remote.head_symref in remote.refs
    tip = remote.refs[remote.head_symref]
    return _api.parse_confirmed_registration(
        {
            "layoutRoot": str(layout),
            "source": {"kind": "fetched", "url": primary_url, "ref": None},
            "commit": bytes(tip).hex(),
            "definitionDigest": hashlib.sha256(definition).hexdigest(),
            "credentials": [],
            "templatesHostDir": None,
            "existingStores": [],
        }
    )


async def _run_registration_while_held(tmp_path: Path) -> None:
    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = await _confirmed(git, primary_url, definition, layout)
        async with targets.hold_window(paths, None):
            task = asyncio.create_task(
                _pipeline.run_registration(paths, git, "p", confirmed)
            )
            await asyncio.sleep(1.5)
            registry = read_registry(paths.registry_path)
            assert "p" not in registry.products
            assert not task.done()
        _ = await asyncio.wait_for(task, timeout=60)
        registry = read_registry(paths.registry_path)
        assert "p" in registry.products


async def _run_reconfirmation_while_held(tmp_path: Path) -> None:
    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary)  # second repo missing (optional)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = await _confirmed(git, primary_url, definition, layout)
        _ = await _pipeline.run_registration(paths, git, "p", confirmed)
        new_store = layout / ".shared" / "git" / "extensions" / "second.git"
        assert not new_store.exists()
        _publish(tmp_path, primary, second)
        _ = forge.git(primary, "commit", "-q", "--allow-empty", "-m", "again")
        _publish(tmp_path, primary, second)
        confirmed = await _confirmed(git, primary_url, definition, layout)
        async with targets.hold_window(paths, None):
            task = asyncio.create_task(
                _pipeline.run_reconfirmation(paths, git, "p", confirmed)
            )
            await asyncio.sleep(2.0)
            assert not new_store.exists()
            assert not task.done()
        _ = await asyncio.wait_for(task, timeout=60)
        assert new_store.is_dir()


async def test_registration_waits_for_an_open_window_and_is_not_refused(
    tmp_path: Path,
) -> None:
    """While a window is open, registration waits and then completes unrefused."""
    await _run_registration_while_held(tmp_path)


async def test_reconfirmation_placement_waits_for_an_open_window(
    tmp_path: Path,
) -> None:
    """While a window is open, a reconfirmation's placement does not happen."""
    await _run_reconfirmation_while_held(tmp_path)


async def test_registration_cleans_a_dead_window_first(tmp_path: Path) -> None:
    """A dead window's listed empty directory is gone after registration."""
    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        made_dir = layout / "other-product" / "gone"
        made_dir.mkdir(parents=True)
        entry = {
            "id": "dead-1",
            "install": "0" * 16,
            "operationId": "op-dead",
            "product": "other-product",
            "workspace": "gone",
            "containerId": "cid-dead",
            "phase": "made",
            "paths": [{"path": str(made_dir)}],
            "recordedAt": "2026-12-17T00:00:00+00:00",
        }
        _ = paths.made_paths_path.write_text(
            json.dumps({"format": 1, "windows": [entry]}), encoding="utf-8"
        )
        confirmed = await _confirmed(git, primary_url, definition, layout)
        _ = await _pipeline.run_registration(paths, git, "p", confirmed)
        assert not made_dir.exists()
        assert targets.read_made_paths(paths).windows == ()


async def test_registration_waits_without_holding_the_state_lock(
    tmp_path: Path,
) -> None:
    """While registration waits for a window, the state lock stays available."""
    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = await _confirmed(git, primary_url, definition, layout)
        async with targets.hold_window(paths, None):
            task = asyncio.create_task(
                _pipeline.run_registration(paths, git, "p", confirmed)
            )
            await asyncio.sleep(0.5)
            with StateLock(paths).hold(timeout_s=1.0):
                pass
        _ = await asyncio.wait_for(task, timeout=60)
