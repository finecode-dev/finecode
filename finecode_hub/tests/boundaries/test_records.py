"""The workspace record and lifecycle refusals (Task 4.8)."""

from __future__ import annotations

import dataclasses
import json
import shutil
import typing
from pathlib import Path
from types import ModuleType

import pytest

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.paths import HubPaths, InstallIdentity, ensure_state_dir
from tests.support.workspaces import make_workspace


def _records() -> ModuleType:
    from finecode_hub.boundaries import records as module  # noqa: PLC0415

    return module


def _paths(tmp_path: Path) -> HubPaths:
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )
    ensure_state_dir(paths)
    return paths


def _layout(tmp_path: Path) -> Path:
    layout_root = tmp_path / "layout"
    (layout_root / ".shared").mkdir(parents=True)
    return layout_root


def _container_record(records: ModuleType) -> typing.Any:
    return records.ContainerRecord(
        project="fch-abc",
        container_id="cid-1",
        definition_digest="d" * 64,
        hidden=(Path("/layout/other/w"),),
        image="img:1",
        image_id="sha256:imgid",
        repo_digest="img@sha256:digest",
        prepare=records.PrepareState.COMPLETED,
        product_definition_digest="e" * 64,
        created_at="2026-12-17T00:00:00+00:00",
        prepared_at="2026-12-17T00:01:00+00:00",
    )


def test_workspace_record_round_trips_and_keeps_unknown_keys(tmp_path: Path) -> None:
    records = _records()
    paths = _paths(tmp_path)
    layout_root = _layout(tmp_path)
    wrapper = layout_root / "finecode" / "main"
    record = records.WorkspaceRecord(
        format=records.WORKSPACE_FORMAT,
        product="finecode",
        workspace="main",
        wrapper=wrapper,
        phase=records.WorkspacePhase.COMPLETE,
        container=_container_record(records),
        extra={"futureKey": "keep"},
    )
    records.write_workspace_record(paths, record)
    read_back = records.read_workspace_record(paths, "finecode", "main")
    assert read_back == record
    # Unknown keys survive a rewrite.
    records.write_workspace_record(paths, read_back)
    text = records.workspace_record_path(paths, "finecode", "main").read_text(
        encoding="utf-8"
    )
    assert json.loads(text)["futureKey"] == "keep"


def test_unknown_phase_reads_as_unreadable_naming_the_format(tmp_path: Path) -> None:
    records = _records()
    paths = _paths(tmp_path)
    layout_root = _layout(tmp_path)
    _ = make_workspace(paths, layout_root, "finecode", "main")
    path = records.workspace_record_path(paths, "finecode", "main")
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["phase"] = "partial"
    _ = path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(HubRefusal) as exc_info:
        _ = records.read_workspace_record(paths, "finecode", "main")
    assert exc_info.value.reason is ReasonName.RECORD_UNREADABLE
    assert exc_info.value.concerns.get("path") == str(path)
    assert exc_info.value.concerns.get("format") == "partial"


def test_lifecycle_refusals_name_their_reason(tmp_path: Path) -> None:
    records = _records()
    paths = _paths(tmp_path)
    layout_root = _layout(tmp_path)

    # S1: no record, wrapper absent.
    with pytest.raises(HubRefusal) as exc_info:
        _ = records.check_lifecycle(paths, "finecode", "ghost", layout_root)
    assert exc_info.value.reason is ReasonName.UNKNOWN_WORKSPACE

    # S2: no record, wrapper present.
    orphan = layout_root / "finecode" / "orphan"
    orphan.mkdir(parents=True)
    with pytest.raises(HubRefusal) as exc_info:
        _ = records.check_lifecycle(paths, "finecode", "orphan", layout_root)
    assert exc_info.value.reason is ReasonName.WORKSPACE_NOT_REGISTERED
    assert exc_info.value.concerns.get("path") == str(orphan)

    # S13: REMOVED record.
    removed = make_workspace(paths, layout_root, "finecode", "gone")
    removed = dataclasses.replace(removed, phase=records.WorkspacePhase.REMOVED)
    records.write_workspace_record(paths, removed)
    with pytest.raises(HubRefusal) as exc_info:
        _ = records.check_lifecycle(paths, "finecode", "gone", layout_root)
    assert exc_info.value.reason is ReasonName.WORKSPACE_REMOVED

    # S14: unreadable record.
    broken = make_workspace(paths, layout_root, "finecode", "broken")
    _ = broken
    broken_path = records.workspace_record_path(paths, "finecode", "broken")
    _ = broken_path.write_text("{damaged", encoding="utf-8")
    with pytest.raises(HubRefusal) as exc_info:
        _ = records.check_lifecycle(paths, "finecode", "broken", layout_root)
    assert exc_info.value.reason is ReasonName.RECORD_UNREADABLE
    assert exc_info.value.concerns.get("path") == str(broken_path)

    # S15: wrapper deleted, then replaced by a symlink.
    record = make_workspace(paths, layout_root, "finecode", "main")
    wrapper = record.wrapper
    shutil.rmtree(wrapper)
    with pytest.raises(HubRefusal) as exc_info:
        _ = records.check_lifecycle(paths, "finecode", "main", layout_root)
    assert exc_info.value.reason is ReasonName.WRAPPER_MISSING
    assert exc_info.value.concerns.get("path") == str(wrapper)
    target = layout_root / ".shared"
    wrapper.symlink_to(target, target_is_directory=True)
    with pytest.raises(HubRefusal) as exc_info:
        _ = records.check_lifecycle(paths, "finecode", "main", layout_root)
    assert exc_info.value.reason is ReasonName.WRAPPER_MISSING


def test_hub_made_path_is_not_a_wrapper(tmp_path: Path) -> None:
    records = _records()

    paths = _paths(tmp_path)
    layout_root = _layout(tmp_path)
    made_dir = layout_root / "finecode" / "ghost"
    made_dir.mkdir(parents=True)
    entry = {
        "id": "entry-1",
        "install": "0" * 16,
        "operationId": "op-1",
        "product": "finecode",
        "workspace": "ghost",
        "containerId": "cid-1",
        "phase": "starting",
        "paths": [{"path": str(made_dir)}],
        "recordedAt": "2026-12-17T00:00:00+00:00",
    }
    _ = paths.made_paths_path.write_text(
        json.dumps({"format": 1, "windows": [entry]}), encoding="utf-8"
    )
    # No record: listed empty directory counts as absent (S1, not S2).
    with pytest.raises(HubRefusal) as exc_info:
        _ = records.check_lifecycle(paths, "finecode", "ghost", layout_root)
    assert exc_info.value.reason is ReasonName.UNKNOWN_WORKSPACE

    # With a record: wrapper-missing.
    record = make_workspace(paths, layout_root, "finecode", "main")
    main_wrapper = record.wrapper
    shutil_wrapper = main_wrapper
    shutil.rmtree(shutil_wrapper)
    _ = shutil_wrapper.mkdir(parents=True)
    entry_main = dict(entry)
    entry_main = {
        **entry,
        "id": "entry-2",
        "workspace": "main",
        "paths": [{"path": str(main_wrapper)}],
    }
    _ = paths.made_paths_path.write_text(
        json.dumps({"format": 1, "windows": [entry_main]}), encoding="utf-8"
    )
    with pytest.raises(HubRefusal) as exc_info:
        _ = records.check_lifecycle(paths, "finecode", "main", layout_root)
    assert exc_info.value.reason is ReasonName.WRAPPER_MISSING

    # The same directory with a file in it is a wrapper again (S2 for ghost).
    _ = (made_dir / "content.txt").write_text("x", encoding="utf-8")
    _ = paths.made_paths_path.write_text(
        json.dumps({"format": 1, "windows": [entry]}), encoding="utf-8"
    )
    with pytest.raises(HubRefusal) as exc_info:
        _ = records.check_lifecycle(paths, "finecode", "ghost", layout_root)
    assert exc_info.value.reason is ReasonName.WORKSPACE_NOT_REGISTERED

    # An unreadable made-paths record refuses naming made-paths.json.
    _ = paths.made_paths_path.write_text("{broken", encoding="utf-8")
    with pytest.raises(HubRefusal) as exc_info:
        _ = records.check_lifecycle(paths, "finecode", "ghost", layout_root)
    assert exc_info.value.reason is ReasonName.RECORD_UNREADABLE
    assert exc_info.value.concerns.get("path") == str(paths.made_paths_path)
