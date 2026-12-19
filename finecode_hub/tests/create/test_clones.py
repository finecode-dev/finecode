"""A clone's git directory as the Hub writes it (Task 5w.8)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path, PurePosixPath
from unittest import mock

import pytest

from finecode_hub.create.clones import write_clone
from finecode_hub.create.confine import (
    ConfinedTree,
    CreateWriteFailed,
    DirIdentity,
    WriteFailureCause,
)
from finecode_hub.gitsafe.limits import Budget, Limits
from finecode_hub.gitsafe.refs import read_refs
from finecode_hub.gitsafe.remote_rename import RenamePhase, inspect_clone
from finecode_hub.gitsafe.repository import PathMapping, open_clone
from tests.support import forge


def _identity(path: Path) -> DirIdentity:
    entry = os.stat(path)
    return DirIdentity(device=entry.st_dev, inode=entry.st_ino)


def _bare_store(tmp_path: Path, name: str = "store.git") -> tuple[Path, bytes]:
    """A bare store with two branches and a tag; returns (store, main tip hex)."""
    repo = forge.init_repo(tmp_path / "work")
    _ = (repo / "a.txt").write_bytes(b"a\n")
    _ = (repo / "data.bin").write_bytes(b"bin\n")
    _ = (repo / ".gitattributes").write_bytes(b"*.bin filter=lfs\n")
    _ = (repo / ".lfsconfig").write_bytes(b"[lfs]\nurl = https://example.invalid/lfs\n")
    _ = forge.git(repo, "add", "-A")
    _ = forge.git(repo, "commit", "-q", "-m", "first")
    _ = forge.git(repo, "branch", "feature")
    _ = forge.git(repo, "tag", "v1")
    tip = forge.git(repo, "rev-parse", "HEAD").strip()
    store = tmp_path / name
    _ = forge.git(tmp_path, "clone", "-q", "--bare", str(repo), str(store))
    return store, tip


def _write(
    tmp_path: Path, store: Path, *, view: PathMapping, workspace: str = "w1"
) -> tuple[Path, object]:
    wrapper = tmp_path / "wrapper"
    wrapper.mkdir(exist_ok=True)
    with ConfinedTree.open(wrapper, _identity(wrapper)) as tree:
        written = write_clone(
            tree,
            path=PurePosixPath("."),
            store=store,
            view=view,
            workspace=workspace,
            primary=True,
            limits=Limits(),
            budget=Budget(60.0),
        )
    return wrapper, written


def _identity_view(tmp_path: Path) -> PathMapping:
    return PathMapping(inside=PurePosixPath(str(tmp_path)), host=tmp_path)


def test_written_clone_checks_out_with_real_git_and_has_one_store_remote(
    tmp_path: Path,
) -> None:
    """A written clone checks out with real git and names only `store`.

    The clone's HEAD is the store's default tip under the workspace
    branch, every store head is a remote-tracking ref, the objects
    resolve through the alternate, and the Hub's clone inspection
    finds nothing to migrate.
    """
    store, tip = _bare_store(tmp_path)
    wrapper, _written = _write(tmp_path, store, view=_identity_view(tmp_path))
    source = wrapper / "source"
    assert forge.git(source, "remote").decode().splitlines() == ["store"]
    _ = forge.git(source, "checkout", "-f")
    assert forge.git(source, "rev-parse", "HEAD").strip() == tip
    _ = forge.git(source, "fsck", "--connectivity-only")
    remote_refs = (
        forge.git(source, "for-each-ref", "--format=%(refname)", "refs/remotes/store")
        .decode()
        .splitlines()
    )
    assert "refs/remotes/store/main" in remote_refs
    assert "refs/remotes/store/feature" in remote_refs
    assert "refs/remotes/store/HEAD" in remote_refs
    assert (source / "a.txt").read_bytes() == b"a\n"
    found = inspect_clone(source, resume=False, limits=Limits(), budget=Budget(60.0))
    assert found.phase is RenamePhase.NOTHING


def test_hub_reads_the_clone_on_host_paths(tmp_path: Path) -> None:
    """The Hub opens the written clone on host paths through its alternate.

    The clone's objects live in the store, reached by the relative
    alternate, so the Hub's own reader resolves HEAD's commit without
    any path mapping.
    """
    store, tip = _bare_store(tmp_path)
    wrapper, _written = _write(tmp_path, store, view=_identity_view(tmp_path))
    source = wrapper / "source"
    with open_clone(source, store=store, limits=Limits(), budget=Budget(60.0)) as clone:
        refs = read_refs(clone)
        assert refs.head is not None
        assert bytes(refs.head).hex().encode() == tip
        found = clone.objects.read(refs.head)
        assert found.kind.value == "commit"


def test_remote_url_is_the_store_as_the_container_sees_it(tmp_path: Path) -> None:
    """The remote URL spells the store as the container sees it.

    With a mapping whose inside root differs from the host root, the
    clone's store URL is the inside path, while the objects alternate
    stays relative so host reads keep working.
    """
    layout = tmp_path / "L"
    store_dir = layout / ".shared" / "git"
    store_dir.mkdir(parents=True)
    repo = forge.init_repo(tmp_path / "work")
    _ = (repo / "a.txt").write_bytes(b"a\n")
    _ = forge.git(repo, "add", "-A")
    _ = forge.git(repo, "commit", "-q", "-m", "first")
    store = store_dir / "..git"
    _ = forge.git(tmp_path, "clone", "-q", "--bare", str(repo), str(store))
    wrapper = layout / "p" / "w"
    _ = wrapper.mkdir(parents=True)
    view = PathMapping(inside=PurePosixPath("/workspaces/L"), host=layout)
    with ConfinedTree.open(wrapper, _identity(wrapper)) as tree:
        _ = write_clone(
            tree,
            path=PurePosixPath("."),
            store=store,
            view=view,
            workspace="w",
            primary=True,
            limits=Limits(),
            budget=Budget(60.0),
        )
    source = wrapper / "source"
    url = forge.git(source, "config", "--get", "remote.store.url").decode().strip()
    assert url == "/workspaces/L/.shared/git/..git"
    alternates = (
        (source / ".git" / "objects" / "info" / "alternates").read_text().strip()
    )
    assert alternates
    assert not os.path.isabs(alternates)
    resolved = os.path.normpath(str(source / ".git" / "objects" / alternates))
    assert os.path.realpath(resolved) == os.path.realpath(store / "objects")


def test_store_config_runs_nothing_and_is_not_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No store or global config runs during the write, and none is copied.

    Marker commands in the store's config and in a host global config
    never run, no process is started at all, and the clone's config
    holds only the Hub's own keys.
    """
    store, _tip = _bare_store(tmp_path)
    marker = tmp_path / "marker"
    _ = forge.git(store, "config", "core.sshCommand", f"touch {marker}")
    _ = forge.git(store, "config", "filter.lfs.process", f"touch {marker}")
    _ = forge.git(store, "config", "core.fsmonitor", f"touch {marker}")
    _ = forge.git(store, "config", "core.hooksPath", str(tmp_path))
    global_config = tmp_path / "global.gitconfig"
    _ = global_config.write_text(
        f'[filter "lfs"]\n\tprocess = touch {marker}\n', encoding="utf-8"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    wrapper = tmp_path / "wrapper"
    wrapper.mkdir()
    created: list[object] = []

    def forbidden(*args: object, **kwargs: object) -> None:
        created.append(args)
        raise AssertionError("a process was started")

    with (
        mock.patch.object(subprocess, "Popen", forbidden),
        mock.patch("asyncio.create_subprocess_exec", forbidden),
        ConfinedTree.open(wrapper, _identity(wrapper)) as tree,
    ):
        _ = write_clone(
            tree,
            path=PurePosixPath("."),
            store=store,
            view=_identity_view(tmp_path),
            workspace="w1",
            primary=True,
            limits=Limits(),
            budget=Budget(60.0),
        )
    assert created == []
    assert not marker.exists()
    source = wrapper / "source"
    keys = forge.git(source, "config", "--list", "--name-only").decode().splitlines()
    assert sorted(keys) == [
        "branch.w1.merge",
        "branch.w1.remote",
        "core.bare",
        "core.filemode",
        "core.logallrefupdates",
        "core.repositoryformatversion",
        "remote.store.fetch",
        "remote.store.url",
    ]


def test_store_with_a_config_include_fails_naming_it(tmp_path: Path) -> None:
    """A store whose config includes another file fails naming the config.

    The Hub never follows a store config include, so a store carrying
    one cannot supply a new clone.
    """
    store, _tip = _bare_store(tmp_path)
    config = store / "config"
    _ = config.write_text(
        config.read_text(encoding="utf-8") + "[include]\n\tpath = ../elsewhere\n",
        encoding="utf-8",
    )
    wrapper = tmp_path / "wrapper"
    wrapper.mkdir()
    with (
        ConfinedTree.open(wrapper, _identity(wrapper)) as tree,
        pytest.raises(CreateWriteFailed) as exc_info,
    ):
        _ = write_clone(
            tree,
            path=PurePosixPath("."),
            store=store,
            view=_identity_view(tmp_path),
            workspace="w1",
            primary=True,
            limits=Limits(),
            budget=Budget(60.0),
        )
    assert exc_info.value.cause is WriteFailureCause.STORE_UNREADABLE
    assert exc_info.value.path == config
    assert not (wrapper / "source" / ".git" / "config").exists()
