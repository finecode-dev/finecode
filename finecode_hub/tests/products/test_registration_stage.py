"""Registration staging: staged stores built by the Hub, never by git (Task 3.8)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from finecode_hub.errors import HubRefusal
from finecode_hub.gitsafe.limits import Budget, Limits
from finecode_hub.gitsafe.refs import read_refs
from finecode_hub.gitsafe.repository import open_bare
from finecode_hub.gitsafe.runner import HubGit
from finecode_hub.gitsafe.urls import parse_remote_url
from finecode_hub.paths import HubPaths, InstallIdentity, server_environment
from finecode_hub.products import api
from finecode_hub.products import staging as staging_mod
from tests.support import forge
from tests.support.definitions import CONTAINER_TABLE


def _load() -> ModuleType:
    # Deferred so the red tests fail with an AttributeError on the new
    # function instead of a collection error.
    from finecode_hub.products import pipeline as _pipeline  # noqa: PLC0415

    return _pipeline


def _hub_and_paths(
    tmp_path: Path, log: Path, cert: Path | None = None, *, wrapper_name: str = "bin"
) -> tuple[HubPaths, HubGit, Path]:
    wrapper = forge.git_wrapper(tmp_path, wrapper_name, str(log), cert)
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )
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


def _definition(primary_url: str, second_url: str, optional: bool = True) -> bytes:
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
        f"optional = {'true' if optional else 'false'}\n"
        + CONTAINER_TABLE
    ).encode()


def _serve_primary(tmp_path: Path, definition: bytes, *, name: str = "primary") -> Path:
    primary = forge.init_repo(tmp_path / name)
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


def _publish(tmp_path: Path, primary: Path, second: Path | None = None) -> None:
    for source, repo_name in ((primary, "primary.git"),):
        target = tmp_path / "forge" / repo_name
        shutil.rmtree(target, ignore_errors=True)
        _ = forge.git(tmp_path, "clone", "-q", "--bare", str(source), str(target))
    if second is not None:
        target = tmp_path / "forge" / "second.git"
        shutil.rmtree(target, ignore_errors=True)
        _ = forge.git(tmp_path, "clone", "-q", "--bare", str(second), str(target))


def _serve_second(tmp_path: Path, *, name: str = "second") -> Path:
    second = forge.init_repo(tmp_path / name)
    _ = forge.git(second, "config", "user.name", "Test")
    _ = forge.git(second, "config", "user.email", "test@example.com")
    _ = forge.git(second, "config", "commit.gpgsign", "false")
    _ = (second / "lib.txt").write_text("second\n", encoding="utf-8")
    _ = forge.git(second, "add", "-A")
    _ = forge.git(second, "commit", "-q", "-m", "second")
    return second


def _digest_of(definition: bytes) -> str:
    return hashlib.sha256(definition).hexdigest()


def _anon_staging(relative: Path) -> Path:
    """Blank the per-attempt staging directory name."""
    parts = [
        ".staging-reg" if part.startswith(".staging-reg-") else part
        for part in relative.parts
    ]
    return Path(*parts)


def _normalised(relative: Path) -> str:
    """A layout-relative path with content-hash pack names blanked."""
    if relative.name.startswith("pack-") and relative.suffix in (".pack", ".idx"):
        return os.fspath(relative.parent / ("pack" + relative.suffix))
    return os.fspath(relative)


async def _fetch_product(
    pipeline: ModuleType,
    paths: HubPaths,
    git: HubGit,
    product: str,
    primary_url: str,
    definition: bytes,
    layout: Path,
    *,
    existing: list[str] | None = None,
) -> tuple[Any, Any]:
    named = parse_remote_url(primary_url)
    remote = await git.ls_remote(named, credentials=(), forbidden_roots=[layout])
    assert remote.head_symref is not None and remote.head_symref in remote.refs
    tip = remote.refs[remote.head_symref]
    commit = bytes(tip).hex()
    params: dict[str, Any] = {
        "layoutRoot": str(layout),
        "source": {"kind": "fetched", "url": primary_url, "ref": None},
        "commit": commit,
        "definitionDigest": _digest_of(definition),
        "credentials": [],
    }
    if existing:
        params["existingStores"] = existing
    confirmed = api.parse_confirmed_registration(params)
    fetched = await pipeline.fetch_product(paths, git, product, confirmed)
    return confirmed, fetched


def _read_refs(store: Path) -> dict[bytes, str]:
    with open_bare(store, limits=Limits(), budget=Budget(60.0)) as repository:
        refs = read_refs(repository)
        found = {name: bytes(oid).hex() for name, oid in refs.refs.items()}
    return found


async def test_staged_store_holds_every_head_and_tag_and_passes_fsck(
    tmp_path: Path,
) -> None:
    """A staged store holds every head and tag and passes a strict fsck.

    The Hub writes the store with its own code; only the test runs git
    on it, to prove the staged objects are a faithful copy of the
    Hub-owned repository's refs.
    """
    pipeline = _load()
    _ = pipeline.build_staged_store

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
        _ = forge.git(primary, "branch", "feature")
        _ = forge.git(primary, "tag", "v1")
        second = _serve_second(tmp_path)
        _ = forge.git(second, "tag", "release")
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        _confirmed, fetched = await _fetch_product(
            pipeline, paths, git, "p", primary_url, definition, layout
        )
        primary_fetched = next(
            entry for entry in fetched.repositories if entry.key == "primary"
        )
        staged = layout / ".shared" / "git" / ".staging-t1" / "primary.git"
        staged.parent.mkdir(parents=True, exist_ok=True)
        tips = await pipeline.build_staged_store(
            git,
            primary_fetched.path,
            paths.repositories_dir / primary_fetched.path,
            staged,
            primary_fetched.definition.url,
            primary_fetched.tips,
        )
        assert set(tips) == set(primary_fetched.tips)
        assert _read_refs(staged) == {
            name: bytes(oid).hex() for name, oid in primary_fetched.tips.items()
        }
        completed = await asyncio.to_thread(
            subprocess.run,
            ["git", "fsck", "--strict"],
            cwd=staged,
            capture_output=True,
            timeout=120,
        )
        assert completed.returncode == 0, completed.stderr.decode("utf-8")


async def test_no_process_names_the_store_or_a_clone(tmp_path: Path) -> None:
    """No git process names the staged store or a clone.

    The whole staging run names only paths below the repositories
    directory; the stores are written by the Hub's code, never by a
    spawned git.
    """
    pipeline = _load()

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
        confirmed, fetched = await _fetch_product(
            pipeline, paths, git, "p", primary_url, definition, layout
        )
        _ = log.write_text("", encoding="utf-8")
        _ = await pipeline.stage_repositories(
            paths, git, "p", "reg-proc", confirmed, fetched
        )
        lines = log.read_text(encoding="utf-8")
        assert "clone" not in lines
        assert ".staging" not in lines
        assert os.fspath(layout) not in lines


async def test_layout_root_chain_is_listed_before_each_create_and_only_absent_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An existing layout chain is never listed or created.

    Only absent paths are listed as listed before their mkdir; a
    pre-existing layout root and shared git directory are left alone.
    """
    pipeline = _load()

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
        (layout / ".shared" / "git").mkdir(parents=True, exist_ok=True)
        confirmed, fetched = await _fetch_product(
            pipeline, paths, git, "p", primary_url, definition, layout
        )

        real_mkdir = os.mkdir
        seen: dict[str, str] = {}
        list_path = paths.staging_dir / "p.json"

        def _checked_mkdir(path: str | Path, mode: int = 0o777) -> None:
            text = os.fspath(path)
            staging_home = layout / ".shared" / "git" / ".staging-reg-chain"
            chain_roots = {
                os.fspath(layout),
                os.fspath(layout / ".shared"),
                os.fspath(layout / ".shared" / "git"),
                os.fspath(staging_home),
            }
            chain_path = text in chain_roots or Path(text).parent == staging_home
            if text.startswith(os.fspath(layout)) and text not in seen and chain_path:
                try:
                    document = json.loads(list_path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    seen[text] = "no-list"
                else:
                    states = {
                        entry["path"]: entry["state"] for entry in document["paths"]
                    }
                    seen[text] = states.get(text, "absent")
            real_mkdir(path, mode)

        monkeypatch.setattr(os, "mkdir", _checked_mkdir)
        _ = await pipeline.stage_repositories(
            paths, git, "p", "reg-chain", confirmed, fetched
        )
        assert os.fspath(layout) not in seen
        assert os.fspath(layout / ".shared") not in seen
        assert os.fspath(layout / ".shared" / "git") not in seen
        for text, state in seen.items():
            assert state == "listed", (text, state)
        document = json.loads(list_path.read_text(encoding="utf-8"))
        listed = {entry["path"] for entry in document["paths"]}
        assert os.fspath(layout) not in listed
        assert os.fspath(layout / ".shared" / "git") not in listed


async def test_rerun_after_a_kill_at_each_staging_write_reuses_or_rebuilds_and_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kill at each staging write is followed by a completing rerun.

    The rerun reuses what the killed run created and rebuilds what it
    left half-written; every rerun completes with the same staged refs.
    """
    pipeline = _load()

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

        class _Killed(Exception):
            pass

        def _fingerprint(layout: Path) -> list[str]:
            return sorted(
                _normalised(_anon_staging(path.relative_to(layout)))
                for path in layout.rglob("*")
                if path.is_file() or path.is_symlink()
            )

        def _staged_refs(layout: Path, key: str, attempt: int) -> dict[bytes, str]:
            return _read_refs(
                layout / ".shared" / "git" / f".staging-reg-{attempt}" / f"{key}.git"
            )

        final: list[str] | None = None
        total = 120
        for attempt in range(1, total + 1):
            product = f"pkill{attempt}"
            paths, git, _home = _hub_and_paths(
                tmp_path, log, cert, wrapper_name=f"bin{attempt}"
            )
            layout = tmp_path / f"layout-{attempt}"
            primary = _serve_primary(tmp_path, definition, name=f"primary-{attempt}")
            second = _serve_second(tmp_path, name=f"second-{attempt}")
            _ = forge.git(second, "commit", "-q", "--allow-empty", "-m", str(attempt))
            _publish(tmp_path, primary, second)
            confirmed, fetched = await _fetch_product(
                pipeline, paths, git, product, primary_url, definition, layout
            )
            calls = 0
            real_mkdir = os.mkdir
            real_rename = os.rename
            real_write = staging_mod.write_record_atomic

            def _mkdir(
                path: str | Path,
                mode: int = 0o777,
                _attempt: int = attempt,
                _real: object = real_mkdir,
            ) -> None:
                nonlocal calls
                calls += 1
                if calls == _attempt:
                    raise _Killed()
                _real(path, mode)  # type: ignore[operator]

            def _rename(
                source: str | Path,
                target: str | Path,
                _attempt: int = attempt,
                _real: object = real_rename,
            ) -> None:
                nonlocal calls
                calls += 1
                if calls == _attempt:
                    raise _Killed()
                _real(source, target)  # type: ignore[operator]

            def _write(
                path: Path,
                record: object,
                _attempt: int = attempt,
                _real: object = real_write,
            ) -> None:
                nonlocal calls
                calls += 1
                if calls == _attempt:
                    raise _Killed()
                _real(path, record)  # type: ignore[operator]

            monkeypatch.setattr(os, "mkdir", _mkdir)
            monkeypatch.setattr(os, "rename", _rename)
            monkeypatch.setattr(staging_mod, "write_record_atomic", _write)
            try:
                _ = await pipeline.stage_repositories(
                    paths, git, product, f"reg-{attempt}", confirmed, fetched
                )
            except _Killed:
                killed = True
            else:
                killed = False
            finally:
                monkeypatch.undo()
            # Every rerun from the killed state completes.
            _ = await pipeline.stage_repositories(
                paths, git, product, f"reg-{attempt}", confirmed, fetched
            )
            staged = layout / ".shared" / "git" / f".staging-reg-{attempt}"
            assert staged.is_dir()
            fingerprint = _fingerprint(layout)
            if final is None:
                final = fingerprint
            # Same product shape each time, and every staged store holds
            # this attempt's fetched refs.
            assert fingerprint == final
            for repo in fetched.repositories:
                if repo.missing_reason is None:
                    assert _staged_refs(layout, repo.key, attempt) == {
                        name: bytes(oid).hex() for name, oid in repo.tips.items()
                    }
            if not killed:
                break
        else:
            pytest.fail("staging never completed without a kill")


async def test_planted_entry_symlink_or_other_inode_at_a_listed_path_refuses_the_rerun(
    tmp_path: Path,
) -> None:
    """A planted symlink or foreign directory at a listed path refuses.

    The rerun names the path and touches nothing outside the listed
    paths; the symlink's target is left alone.
    """
    pipeline = _load()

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
        confirmed, fetched = await _fetch_product(
            pipeline, paths, git, "p", primary_url, definition, layout
        )
        _ = await pipeline.stage_repositories(
            paths, git, "p", "reg-plant", confirmed, fetched
        )
        entry = staging_mod.read_staging_list(paths, "p")
        assert entry is not None
        staged = next(
            item.path for item in entry.paths if item.path.name == "primary.git"
        )
        outside = tmp_path / "outside"
        outside.mkdir()
        marker = outside / "marker.txt"
        _ = marker.write_text("untouched\n", encoding="utf-8")
        shutil.rmtree(staged)
        os.symlink(outside, staged)
        with pytest.raises(HubRefusal) as exc_info:
            _ = await pipeline.stage_repositories(
                paths, git, "p", "reg-plant", confirmed, fetched
            )
        assert exc_info.value.reason.value == "staging-conflict"
        assert exc_info.value.concerns.get("path") == os.fspath(staged)
        assert marker.read_text(encoding="utf-8") == "untouched\n"
        assert list(outside.iterdir()) == [marker]


async def test_confirmed_existing_store_that_is_absent_is_refused(
    tmp_path: Path,
) -> None:
    """A confirmed existing store that is absent refuses naming it."""
    pipeline = _load()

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
        confirmed, fetched = await _fetch_product(
            pipeline,
            paths,
            git,
            "p",
            primary_url,
            definition,
            layout,
            existing=["extensions/second"],
        )
        with pytest.raises(HubRefusal) as exc_info:
            _ = await pipeline.stage_repositories(
                paths, git, "p", "reg-existing", confirmed, fetched
            )
        assert exc_info.value.reason.value == "store-conflict"
        assert "extensions/second" in exc_info.value.message
