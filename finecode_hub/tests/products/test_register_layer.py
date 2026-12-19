"""Registration and re-confirmation of the personal layer (Task 5w.6)."""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from finecode_hub.create.roots import ProtectedPaths
from finecode_hub.create.supply import supply_layer
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.limits import Budget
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
from finecode_hub.products import staging as staging_mod
from finecode_hub.products.records import read_product_data
from tests.support import forge
from tests.support.definitions import CONTAINER_TABLE


def _hub_and_paths(tmp_path: Path, log: Path, cert: Path) -> tuple[HubPaths, HubGit]:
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
    return paths, HubGit(
        repositories_root=paths.repositories_dir,
        environment=environment,
        user_home=home,
    )


def _definition(primary_url: str, extra: str = "") -> bytes:
    return (
        'format = 1\ntemplates = ["templates/personal"]\n'
        + extra
        + f'\n[[repositories]]\npath = "."\nurl = "{primary_url}"\n'
        + CONTAINER_TABLE
    ).encode()


def _serve(
    tmp_path: Path,
    definition: bytes,
    *,
    template_files: dict[str, bytes] | None = None,
    name: str = "primary",
) -> Path:
    primary = forge.init_repo(tmp_path / name)
    personal = primary / "templates" / "personal"
    personal.mkdir(parents=True, exist_ok=True)
    _ = (personal / "owner.toml").write_text("owner = true\n", encoding="utf-8")
    for relative, data in (template_files or {}).items():
        target = personal / relative
        _ = target.parent.mkdir(parents=True, exist_ok=True)
        _ = target.write_bytes(data)
    _ = (primary / "finecode-product.toml").write_bytes(definition)
    _ = forge.git(primary, "add", "-A")
    _ = forge.git(primary, "commit", "-q", "-m", "product")
    return primary


def _publish(tmp_path: Path, primary: Path) -> Path:
    target = tmp_path / "forge" / "primary.git"
    shutil.rmtree(target, ignore_errors=True)
    _ = forge.git(tmp_path, "clone", "-q", "--bare", str(primary), str(target))
    return target


async def _confirmed(
    git: HubGit,
    url: str,
    definition: bytes,
    layout: Path,
    *,
    host_dir: str | None = None,
) -> Any:
    remote = await git.ls_remote(
        parse_remote_url(url), credentials=(), forbidden_roots=[layout]
    )
    assert remote.head_symref is not None and remote.head_symref in remote.refs
    return _api.parse_confirmed_registration(
        {
            "layoutRoot": str(layout),
            "source": {"kind": "fetched", "url": url, "ref": None},
            "commit": bytes(remote.refs[remote.head_symref]).hex(),
            "definitionDigest": hashlib.sha256(definition).hexdigest(),
            "credentials": [],
            "templatesHostDir": host_dir,
            "existingStores": [],
        }
    )


class _Context:
    async def widen_exclusion(self) -> None:
        return None


async def test_registration_with_an_unsupplied_file_records_nothing(
    tmp_path: Path,
) -> None:
    """An unsupplied listed file refuses registration recording nothing.

    No product record and no staged store may appear when the personal
    layer the definition lists is not supplied by any root.
    """
    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        url = f"{base}/primary.git"
        definition = _definition(url, 'personal_files = [".env"]\n')
        _ = _publish(tmp_path, _serve(tmp_path, definition))
        paths, git = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = await _confirmed(git, url, definition, layout)
        with pytest.raises(HubRefusal) as exc_info:
            _ = await _pipeline.run_registration(
                paths, git, "p", confirmed, context=_Context()
            )
        assert exc_info.value.reason is ReasonName.FILE_UNSUPPLIED
        assert exc_info.value.concerns.get("path") == ".env"
        assert read_product_data(paths, "p") is None
        assert staging_mod.read_staging_list(paths, "p") is None


async def test_registration_refuses_a_template_file_entry(tmp_path: Path) -> None:
    """A template entry that is a file refuses registration naming it."""
    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        url = f"{base}/primary.git"
        definition = (
            'format = 1\ntemplates = ["templates/single.toml"]\n'
            f'[[repositories]]\npath = "."\nurl = "{url}"\n' + CONTAINER_TABLE
        ).encode()
        primary = _serve(tmp_path, definition)
        _ = (primary / "templates" / "single.toml").write_bytes(b"x = 1\n")
        _ = forge.git(primary, "add", "-A")
        _ = forge.git(primary, "commit", "-q", "-m", "file template")
        _ = _publish(tmp_path, primary)
        paths, git = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = await _confirmed(git, url, definition, layout)
        with pytest.raises(HubRefusal) as exc_info:
            _ = await _pipeline.run_registration(
                paths, git, "p", confirmed, context=_Context()
            )
        assert exc_info.value.reason is ReasonName.DEFINITION_INVALID
        assert "templates/single.toml" in exc_info.value.message
        assert read_product_data(paths, "p") is None


async def test_host_dir_under_the_state_dir_is_refused_by_the_new_reason(
    tmp_path: Path,
) -> None:
    """A host directory under the state directory gets the host-dir reason."""
    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        url = f"{base}/primary.git"
        definition = _definition(url)
        _ = _publish(tmp_path, _serve(tmp_path, definition))
        paths, git = _hub_and_paths(tmp_path, log, cert)
        host = paths.state_dir / "host-templates"
        host.mkdir(parents=True)
        layout = tmp_path / "layout"
        confirmed = await _confirmed(git, url, definition, layout, host_dir=str(host))
        with pytest.raises(HubRefusal) as exc_info:
            _ = await _pipeline.run_registration(
                paths, git, "p", confirmed, context=_Context()
            )
        assert exc_info.value.reason is ReasonName.TEMPLATES_HOST_DIR_UNUSABLE
        assert exc_info.value.concerns.get("cause") == "under-state-dir"
        assert exc_info.value.concerns.get("path") == str(host)
        assert read_product_data(paths, "p") is None


async def test_reconfirm_replaces_and_drops_the_host_dir(tmp_path: Path) -> None:
    """Re-confirmation records the host directory it names, or none."""
    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        url = f"{base}/primary.git"
        definition = _definition(url)
        _ = _publish(tmp_path, _serve(tmp_path, definition))
        paths, git = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        host_a = tmp_path / "host-a"
        host_a.mkdir()
        host_b = tmp_path / "host-b"
        host_b.mkdir()
        confirmed = await _confirmed(git, url, definition, layout, host_dir=str(host_a))
        _ = await _pipeline.run_registration(
            paths, git, "p", confirmed, context=_Context()
        )
        record = read_product_data(paths, "p")
        assert record is not None and record.templates_host_dir == str(host_a)
        confirmed_b = await _confirmed(
            git, url, definition, layout, host_dir=str(host_b)
        )
        _ = await _pipeline.run_reconfirmation(
            paths, git, "p", confirmed_b, context=_Context()
        )
        record = read_product_data(paths, "p")
        assert record is not None and record.templates_host_dir == str(host_b)
        confirmed_none = await _confirmed(git, url, definition, layout)
        _ = await _pipeline.run_reconfirmation(
            paths, git, "p", confirmed_none, context=_Context()
        )
        record = read_product_data(paths, "p")
        assert record is not None and record.templates_host_dir is None


async def test_confirmed_commit_survives_force_push_prune_and_gc(
    tmp_path: Path,
) -> None:
    """The confirmed commit stays readable after force-push, prune and gc.

    Registration pins the confirmed commit in the Hub-owned
    repository, so an upstream force-push plus a pruned re-fetch and
    garbage collection cannot lose the templates it recorded.
    """
    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        url = f"{base}/primary.git"
        definition = _definition(url, 'personal_files = [".env"]\n')
        primary = _serve(
            tmp_path, definition, template_files={"source/.env": b"pinned\n"}
        )
        bare = _publish(tmp_path, primary)
        paths, git = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = await _confirmed(git, url, definition, layout)
        _ = await _pipeline.run_registration(
            paths, git, "p", confirmed, context=_Context()
        )
        record = read_product_data(paths, "p")
        assert record is not None
        # Force-push an unrelated history (orphan root) to the bare remote.
        other = forge.init_repo(tmp_path / "other")
        _ = (other / "finecode-product.toml").write_bytes(definition + b"# unrelated\n")
        _ = forge.git(other, "add", "-A")
        _ = forge.git(other, "commit", "-q", "-m", "unrelated")
        _ = forge.git(other, "push", "-q", "--force", str(bare), "HEAD:refs/heads/main")
        with pytest.raises(HubRefusal):
            _ = await _pipeline.run_reconfirmation(
                paths, git, "p", confirmed, context=_Context()
            )
        primary_dir = paths.repositories_dir / "p" / "primary.git"
        _ = forge.git(primary_dir, "gc", "--prune=now", "-q")
        layer = supply_layer(
            record.definition,
            host_dir=None,
            primary_repo=primary_dir,
            commit=record.commit,
            protected=ProtectedPaths(
                layout_root=layout,
                state_dir=paths.state_dir,
                endpoints_root=paths.endpoints_root,
            ),
            mountinfo="",
            budget=Budget(60.0),
        )
        assert [(f.path.as_posix(), f.data) for f in layer.files] == [
            (".env", b"pinned\n")
        ]


async def test_host_file_registration_pins_the_commit_its_fetch_yielded(
    tmp_path: Path,
) -> None:
    """Registration pins its commit; a later push is not read in its place."""
    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        url = f"{base}/primary.git"
        definition = _definition(url, 'personal_files = [".env"]\n')
        primary = _serve(
            tmp_path, definition, template_files={"source/.env": b"at-confirm\n"}
        )
        _ = _publish(tmp_path, primary)
        paths, git = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = await _confirmed(git, url, definition, layout)
        _ = await _pipeline.run_registration(
            paths, git, "p", confirmed, context=_Context()
        )
        record = read_product_data(paths, "p")
        assert record is not None
        primary_dir = paths.repositories_dir / "p" / "primary.git"
        pin = (
            forge.git(
                primary_dir, "rev-parse", f"refs/finecode-hub/confirmed/{record.commit}"
            )
            .decode()
            .strip()
        )
        assert pin == record.commit
        _ = (primary / "templates" / "personal" / "source" / ".env").write_bytes(
            b"later\n"
        )
        _ = forge.git(primary, "commit", "-qam", "later")
        _ = _publish(tmp_path, primary)
        _ = await _pipeline.fetch_product(paths, git, "p", confirmed)
        layer = supply_layer(
            record.definition,
            host_dir=None,
            primary_repo=primary_dir,
            commit=record.commit,
            protected=ProtectedPaths(
                layout_root=layout,
                state_dir=paths.state_dir,
                endpoints_root=paths.endpoints_root,
            ),
            mountinfo="",
            budget=Budget(60.0),
        )
        assert [f.data for f in layer.files] == [b"at-confirm\n"]
