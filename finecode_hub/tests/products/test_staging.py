"""The staging list: listed before creation, reused by reruns (Task 3.3)."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.objects import ObjectId
from finecode_hub.paths import HubPaths, InstallIdentity


def _load() -> tuple[ModuleType, ModuleType]:
    # Deferred so each red test fails with an ImportError on the new
    # module instead of a collection error.
    # Staging first: its ImportError is this module's red-run failure.
    from finecode_hub.products import staging as _staging  # noqa: I001, PLC0415
    from finecode_hub.products import records as _records  # noqa: PLC0415

    return _records, _staging


def _paths_at(state_dir: Path) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity(id="0" * 16, prefix=state_dir),
    )


def _make_staging_dir(paths: HubPaths) -> None:
    """Pre-create the staging root so wrapped mkdirs only build listed paths."""
    paths.staging_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(paths.staging_dir, 0o700)


def _store_spec(staging: ModuleType, layout_root: Path, digest: str = "d" * 64) -> Any:
    return staging.StagedSpec(
        path=layout_root / ".shared" / "git" / ".staging-reg-1" / "..git",
        role=staging.StagedPathRole.STAGED_STORE,
        repository=".",
        url="https://example.com/finecode.git",
        definition_digest=digest,
        tips={b"refs/heads/main": ObjectId(b"\xab" * 20)},
    )


def _chain_specs(
    staging: ModuleType, layout_root: Path, digest: str = "d" * 64
) -> list[Any]:
    staging_dir = layout_root / ".shared" / "git" / ".staging-reg-1"
    return [
        staging.StagedSpec(
            path=layout_root,
            role=staging.StagedPathRole.LAYOUT_ROOT,
            repository=None,
            url=None,
            definition_digest=None,
            tips=None,
        ),
        staging.StagedSpec(
            path=layout_root / ".shared",
            role=staging.StagedPathRole.SHARED,
            repository=None,
            url=None,
            definition_digest=None,
            tips=None,
        ),
        staging.StagedSpec(
            path=layout_root / ".shared" / "git",
            role=staging.StagedPathRole.GIT_DIR,
            repository=None,
            url=None,
            definition_digest=None,
            tips=None,
        ),
        staging.StagedSpec(
            path=staging_dir,
            role=staging.StagedPathRole.STAGED_STORE,
            repository=None,
            url=None,
            definition_digest=None,
            tips=None,
        ),
        _store_spec(staging, layout_root, digest),
    ]


def test_entry_is_on_disk_before_the_path_is_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list names a path as listed before its directory exists.

    A kill between the listing and the creation must leave an entry the
    rerun can complete; creating a directory with no entry on disk would
    leave work no rerun owns.
    """
    _records, staging = _load()
    paths = _paths_at(tmp_path / "state")
    _make_staging_dir(paths)
    layout_root = tmp_path / "layout"
    specs = _chain_specs(staging, layout_root)
    list_path = tmp_path / "state" / "staging" / "p.json"

    real_mkdir = os.mkdir
    seen: list[str] = []
    wanted = {os.fspath(spec.path) for spec in specs}

    def _checked_mkdir(path: str | Path, mode: int = 0o777) -> None:
        if os.fspath(path) in wanted:
            document = json.loads(list_path.read_text(encoding="utf-8"))
            states = {entry["path"]: entry["state"] for entry in document["paths"]}
            seen.append(states.get(os.fspath(path), "absent"))
        real_mkdir(path, mode)

    monkeypatch.setattr(os, "mkdir", _checked_mkdir)
    result = staging.ensure_chain(paths, "p", "reg-1", specs)
    assert seen == ["listed"] * 5
    assert [entry.state for entry in result.paths] == [
        staging.StagedPathState.CREATED,
    ] * 5
    assert layout_root.is_dir()


def test_rerun_reuses_what_it_created_and_recreates_a_listed_absent_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rerun completes a killed listing and keeps finished work.

    An entry recorded as listed but never created is created by the
    rerun; an entry recorded as created with a matching identity is left
    alone, so a kill between the writes loses nothing and duplicates
    nothing.
    """
    _records, staging = _load()
    paths = _paths_at(tmp_path / "state")
    _make_staging_dir(paths)
    layout_root = tmp_path / "layout"
    specs = _chain_specs(staging, layout_root)

    real_mkdir = os.mkdir
    killed = False
    wanted = {os.fspath(spec.path) for spec in specs}

    def _dying_mkdir(path: str | Path, mode: int = 0o777) -> None:
        nonlocal killed
        if not killed and os.fspath(path) in wanted:
            killed = True
            raise RuntimeError("killed between listing and creation")
        real_mkdir(path, mode)

    with monkeypatch.context() as patch:
        patch.setattr(os, "mkdir", _dying_mkdir)
        with pytest.raises(RuntimeError, match="killed between listing"):
            _ = staging.ensure_chain(paths, "p", "reg-1", specs)

    first = staging.read_staging_list(paths, "p")
    assert first is not None
    assert first.paths[0].state == staging.StagedPathState.LISTED

    second = staging.ensure_chain(paths, "p", "reg-1", specs)
    assert [entry.state for entry in second.paths] == [
        staging.StagedPathState.CREATED,
    ] * 5
    assert layout_root.is_dir()

    marker = layout_root / "kept"
    _ = marker.write_text("kept", encoding="utf-8")
    third = staging.ensure_chain(paths, "p", "reg-1", specs)
    assert third.paths[0].device == second.paths[0].device
    assert third.paths[0].inode == second.paths[0].inode
    assert marker.read_text(encoding="utf-8") == "kept"


def _listed_layout(
    staging: ModuleType,
    paths: HubPaths,
    layout_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run a registration listing that dies before its first creation."""
    _make_staging_dir(paths)
    wanted = {os.fspath(spec.path) for spec in _chain_specs(staging, layout_root)}
    killed = False
    real_mkdir = os.mkdir

    def _dying_mkdir(*args: Any, **kwargs: Any) -> None:
        nonlocal killed
        if not killed and os.fspath(args[0]) in wanted:
            killed = True
            raise RuntimeError("killed between listing and creation")
        real_mkdir(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "mkdir", _dying_mkdir)
        with pytest.raises(RuntimeError, match="killed between listing"):
            _ = staging.ensure_chain(
                paths, "p", "reg-1", _chain_specs(staging, layout_root)
            )


def test_symlink_or_foreign_entry_at_a_listed_path_refuses_naming_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A planted entry at a listed path refuses naming it.

    A symlink, a replaced directory or leftovers where an empty
    directory was promised mean someone else owns the path; the rerun
    refuses with the path and touches nothing it does not own.
    """
    _records, staging = _load()
    paths = _paths_at(tmp_path / "state")

    linked = tmp_path / "linked"
    _listed_layout(staging, paths, linked, monkeypatch)
    elsewhere = tmp_path / "elsewhere"
    _ = elsewhere.mkdir()
    marker = elsewhere / "marker"
    _ = marker.write_text("untouched", encoding="utf-8")
    _ = linked.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(HubRefusal) as exc_info:
        _ = staging.ensure_chain(paths, "p", "reg-1", _chain_specs(staging, linked))
    assert exc_info.value.reason == ReasonName.STAGING_CONFLICT
    assert exc_info.value.concerns.get("path") == str(linked)
    assert marker.read_text(encoding="utf-8") == "untouched"

    replaced = tmp_path / "replaced"
    _listed_layout(staging, paths, replaced, monkeypatch)
    replaced_specs = _chain_specs(staging, replaced)
    created = staging.ensure_chain(paths, "p", "reg-1", replaced_specs)
    donor = tmp_path / "donor"
    _ = donor.mkdir()
    assert (donor.stat().st_dev, donor.stat().st_ino) != (
        created.paths[0].device,
        created.paths[0].inode,
    )
    _ = shutil.rmtree(replaced)
    _ = donor.rename(replaced)
    with pytest.raises(HubRefusal) as foreign_info:
        _ = staging.ensure_chain(paths, "p", "reg-1", replaced_specs)
    assert foreign_info.value.reason == ReasonName.STAGING_CONFLICT
    assert foreign_info.value.concerns.get("path") == str(replaced)

    nonempty = tmp_path / "nonempty"
    _listed_layout(staging, paths, nonempty, monkeypatch)
    _ = nonempty.mkdir()
    _ = (nonempty / "leftover").write_text("someone was here", encoding="utf-8")
    with pytest.raises(HubRefusal) as leftover_info:
        _ = staging.ensure_chain(
            paths, "p", "reg-1", _chain_specs(staging, nonempty)[:1]
        )
    assert leftover_info.value.reason == ReasonName.STAGING_CONFLICT
    assert leftover_info.value.concerns.get("path") == str(nonempty)


def test_complete_staged_store_is_reused_only_when_unchanged(
    tmp_path: Path,
) -> None:
    """A finished staged store is reused only for the same fetch.

    When the recorded tips, URL and digest still match, the rerun keeps
    the built store; when anything changed, the stale store is removed
    and an empty directory is listed for the rebuild.
    """
    _records, staging = _load()
    paths = _paths_at(tmp_path / "state")
    layout_root = tmp_path / "layout"
    specs = _chain_specs(staging, layout_root)
    store_dir = layout_root / ".shared" / "git" / ".staging-reg-1" / "..git"

    _ = staging.ensure_chain(paths, "p", "reg-1", specs)
    _ = staging.mark_complete(
        paths, "p", store_dir, {b"refs/heads/main": ObjectId(b"\xab" * 20)}
    )
    marker = store_dir / "built"
    _ = marker.write_text("built-store", encoding="utf-8")

    reused = staging.ensure_chain(paths, "p", "reg-1", specs)
    assert reused.paths[-1].state == staging.StagedPathState.COMPLETE
    assert marker.read_text(encoding="utf-8") == "built-store"

    changed = staging.ensure_chain(
        paths, "p", "reg-1", _chain_specs(staging, layout_root, digest="e" * 64)
    )
    assert changed.paths[-1].state == staging.StagedPathState.CREATED
    assert store_dir.is_dir()
    assert not marker.exists()
    assert list(store_dir.iterdir()) == []
