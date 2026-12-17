"""Recreate and its repeat (Task 4.14)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import shutil
import typing
from pathlib import Path

import pytest

from finecode_hub.boundaries.engine import (
    ContainerStatus,
    ExecResult,
    MountInfo,
    MountKind,
)
from finecode_hub.boundaries.records import (
    PrepareState,
    read_workspace_record,
    write_workspace_record,
)
from finecode_hub.engine import Engine
from finecode_hub.model import CallRequest
from finecode_hub.paths import HubPaths
from finecode_hub.records import RecordLoaded, read_record
from tests.support.boundary_hub import (
    OWN_ID,
    attach_container,
    call_operation,
    container_settings,
    engine_with_specs,
    layout_mounts,
    make_container,
    make_layout,
    make_paths,
    register_product,
)
from tests.support.fake_engine import FakeEngine
from tests.support.workspaces import make_workspace


def _entries(paths: HubPaths) -> typing.Any:
    loaded = read_record(paths.operations_path)
    assert isinstance(loaded, RecordLoaded)
    return loaded.data.get("entries") or []


async def _dead_pid() -> int:
    child = await asyncio.create_subprocess_exec(
        "true", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    await child.wait()
    assert child.pid is not None
    return child.pid


async def _seed_interrupted(
    paths: HubPaths, operation: str = "recreate", workspace: str = "main"
) -> None:
    pid = await _dead_pid()
    entry = {
        "id": "e-dead",
        "operation": operation,
        "scope": "workspace",
        "product": "finecode",
        "workspace": workspace,
        "install": OWN_ID,
        "release": "0.1.0",
        "server_pid": pid,
        "server_started": 0.0,
        "started_at": "2026-01-01T00:00:00+00:00",
        "excludes_workspaces": False,
        "if_server_dies": "interrupted",
        "status": "running",
        "interrupted_reason": None,
    }
    payload: dict[str, typing.Any] = {"format": 1, "entries": [entry], "outcomes": {}}
    _ = paths.operations_path.write_text(json.dumps(payload), encoding="utf-8")


def _setup(tmp_path: Path) -> tuple[HubPaths, Path]:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    return paths, layout_root


async def _recreate(
    engine: Engine, paths: HubPaths, workspace: str = "main", ack: bool | None = True
) -> typing.Any:
    params: dict[str, typing.Any] = {}
    if ack is not None:
        params["layerLossAcknowledged"] = ack
    return await call_operation(engine, paths, "recreate", workspace, params)


async def test_recreate_requires_acknowledgement_and_changes_nothing_without_it(
    tmp_path: Path,
) -> None:
    paths, layout_root = _setup(tmp_path)
    _ = attach_container(paths, layout_root, "main", container_id="cid-1")
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    outcome = await _recreate(engine_with_specs(paths, fake), paths, ack=False)
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "recreate-not-acknowledged"
    assert "cid-1" in fake.containers
    assert all(call[0] not in ("remove", "create", "start") for call in fake.calls)


async def test_recreate_is_refused_unless_stopped_and_no_foreign_runs(
    tmp_path: Path,
) -> None:
    paths, layout_root = _setup(tmp_path)
    _ = attach_container(paths, layout_root, "main", container_id="cid-1")
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.RUNNING,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    outcome = await _recreate(engine_with_specs(paths, fake), paths)
    assert outcome["reason"] == "boundary-not-stopped"
    assert fake.containers["cid-1"].status is ContainerStatus.RUNNING

    # Partly stopped also refuses.
    fake.set_status("cid-1", ContainerStatus.PAUSED)
    outcome = await _recreate(engine_with_specs(paths, fake), paths)
    assert outcome["reason"] == "boundary-not-stopped"

    # A running foreign boundary refuses.
    fake.set_status("cid-1", ContainerStatus.EXITED)
    wrapper = layout_root / "finecode" / "main"
    _ = fake.add_container(
        make_container(
            "foreign-1",
            ContainerStatus.RUNNING,
            mounts=(MountInfo(MountKind.BIND, str(wrapper), str(wrapper)),),
            project="other",
        )
    )
    outcome = await _recreate(engine_with_specs(paths, fake), paths)
    assert outcome["reason"] == "foreign-boundary-running"
    assert "cid-1" in fake.containers

    # An interrupted start refuses recreate at admission.
    paths2, layout2 = _setup(tmp_path / "second")
    _ = attach_container(paths2, layout2, "main", container_id="cid-1")
    await _seed_interrupted(paths2, operation="start")
    engine2 = engine_with_specs(paths2, FakeEngine(paths2))
    with pytest.raises(Exception) as exc_info:
        _ = await engine2.call(
            CallRequest(
                operation="recreate",
                target={"product": "finecode", "workspace": "main"},
                params={"layerLossAcknowledged": True},
                subscribe=False,
            ),
            subscriber=None,
        )
    assert broaden_reason(exc_info.value) == "operation-interrupted"


def broaden_reason(exc: BaseException) -> str:
    return str(getattr(exc, "reason", "")) or str(exc)


async def test_recreate_hides_new_wrappers_prepares_and_leaves_it_stopped(
    tmp_path: Path,
) -> None:
    paths, layout_root = _setup(tmp_path)
    _ = attach_container(paths, layout_root, "main", container_id="cid-1")
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    # A wrapper created after the first container exists now.
    late = make_workspace(paths, layout_root, "finecode", "late")
    outcome = await _recreate(engine_with_specs(paths, fake), paths)
    assert outcome["status"] == "done", outcome
    assert outcome["result"]["boundaryState"] == "stopped"
    record = read_workspace_record(paths, "finecode", "main")
    assert record is not None and record.container is not None
    assert late.wrapper in record.container.hidden
    new_id = outcome["result"]["container"]
    assert fake.containers[new_id].status is ContainerStatus.EXITED
    exec_argvs = [call[2] for call in fake.calls if call[0] == "exec" and len(call) > 2]
    assert ("sh", "prepare.sh") in exec_argvs
    assert ("sh", "start.sh") not in exec_argvs


async def test_recreate_whose_final_stop_fails_is_reported_failed(
    tmp_path: Path,
) -> None:
    paths, layout_root = _setup(tmp_path)
    _ = attach_container(paths, layout_root, "main", container_id="cid-1")
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    # The new container (second created) refuses to stop: mark by id pattern
    # after creation is unknown; instead fail stops for every container
    # except pre-existing removal (remove does not stop in step 1 for an
    # EXITED container, so failing stop only hits the final stop).
    fake.stop_leaves_running.add("fake-container-1")
    outcome = await _recreate(engine_with_specs(paths, fake), paths)
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "stop-failed"


async def test_recreate_interrupted_before_removal_repeats_by_removing_the_old(
    tmp_path: Path,
) -> None:
    """Cancel after PENDING write, before remove: repeat removes the old."""
    paths, layout_root = _setup(tmp_path)
    record = attach_container(paths, layout_root, "main", container_id="cid-1")
    pending = dataclasses.replace(
        record,
        container=dataclasses.replace(record.container, prepare=PrepareState.PENDING),  # type: ignore[union-attr]
    )
    write_workspace_record(paths, pending)
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    await _seed_interrupted(paths)
    outcome = await _recreate(engine_with_specs(paths, fake), paths, ack=True)
    assert outcome["status"] == "done", outcome
    assert "cid-1" not in fake.containers
    new_id = outcome["result"]["container"]
    assert fake.containers[new_id].status is ContainerStatus.EXITED


async def test_recreate_interrupted_after_removal_or_during_prepare_repeats(
    tmp_path: Path,
) -> None:
    paths, layout_root = _setup(tmp_path)
    _ = attach_container(
        paths, layout_root, "main", container_id="cid-1", prepare=PrepareState.PENDING
    )
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.RUNNING,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    await _seed_interrupted(paths)
    outcome = await _recreate(engine_with_specs(paths, fake), paths, ack=True)
    assert outcome["status"] == "done", outcome
    assert "cid-1" not in fake.containers
    execs = [call[2] for call in fake.calls if call[0] == "exec" and len(call) > 2]
    assert ("sh", "prepare.sh") in execs


async def test_recreate_interrupted_after_prepare_completed_repeat_only_stops(
    tmp_path: Path,
) -> None:
    paths, layout_root = _setup(tmp_path)
    record = attach_container(paths, layout_root, "main", container_id="cid-1")
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.RUNNING,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    await _seed_interrupted(paths)
    # A definition confirmed meanwhile must not affect the repeat.
    _ = register_product(
        paths, layout_root, settings=container_settings(image="other.invalid/img:2")
    )
    outcome = await _recreate(engine_with_specs(paths, fake), paths, ack=True)
    assert outcome["status"] == "done", outcome
    execs = [call[2] for call in fake.calls if call[0] == "exec" and len(call) > 2]
    assert ("sh", "prepare.sh") not in execs
    assert fake.containers["cid-1"].status is ContainerStatus.EXITED
    # The next start names the change.
    stale_record = read_workspace_record(paths, "finecode", "main")
    assert stale_record is not None
    _ = record
    outcome2 = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome2["reason"] == "boundary-out-of-date"


async def test_recreate_whose_engine_start_fails_or_is_refused_leaves_it_not_started(
    tmp_path: Path,
) -> None:
    # Symlink at a hidden path.
    paths, layout_root = _setup(tmp_path / "symlink")
    _ = attach_container(paths, layout_root, "main", container_id="cid-1")
    sibling = make_workspace(paths, layout_root, "finecode", "other").wrapper
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    shutil.rmtree(sibling)
    sibling.symlink_to(layout_root / ".shared", target_is_directory=True)
    outcome = await _recreate(engine_with_specs(paths, fake), paths)
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "hidden-path-unsafe"
    assert fake.containers == {}
    record = read_workspace_record(paths, "finecode", "main")
    assert record is not None and record.container is None
    # A following start creates it again once the symlink is removed.
    sibling.unlink()
    sibling.mkdir()
    outcome2 = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome2["status"] == "done", outcome2

    # Engine refuses the start.
    paths2, layout2 = _setup(tmp_path / "refused")
    _ = attach_container(paths2, layout2, "main", container_id="cid-1")
    fake2 = FakeEngine(paths2)
    _ = fake2.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout2),
            project="fch-proj",
        )
    )
    fake2.fail_on.add("start")
    outcome3 = await _recreate(engine_with_specs(paths2, fake2), paths2)
    assert outcome3["status"] == "failed"
    assert fake2.containers == {}

    # Mount-check failure.
    paths3, layout3 = _setup(tmp_path / "mount")
    _ = attach_container(paths3, layout3, "main", container_id="cid-1")
    fake3 = FakeEngine(paths3)
    _ = fake3.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout3),
            project="fch-proj",
        )
    )
    fake3.exec_results[("cat", "/proc/self/mountinfo")] = ExecResult(1, False, "no")
    outcome4 = await _recreate(engine_with_specs(paths3, fake3), paths3)
    assert outcome4["status"] == "failed"
    assert outcome4["reason"] == "boundary-contract-failed"
    assert fake3.containers == {}


async def test_recreate_repeat_window_refusal_is_failed_not_started(
    tmp_path: Path,
) -> None:
    paths, layout_root = _setup(tmp_path)
    _ = attach_container(
        paths, layout_root, "main", container_id="cid-1", prepare=PrepareState.PENDING
    )
    sibling = make_workspace(paths, layout_root, "finecode", "other").wrapper
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    shutil.rmtree(sibling)
    sibling.symlink_to(layout_root / ".shared", target_is_directory=True)
    await _seed_interrupted(paths)
    outcome = await _recreate(engine_with_specs(paths, fake), paths, ack=True)
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "hidden-path-unsafe"
    assert fake.containers == {}
    assert not any(e["operation"] == "recreate" for e in _entries(paths))
