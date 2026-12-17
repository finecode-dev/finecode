"""Start's repeat after an interruption (Task 4.13)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import shutil
import signal
import subprocess
import sys
import typing
from pathlib import Path

import pytest

from finecode_hub.boundaries import targets
from finecode_hub.boundaries.engine import ContainerStatus
from finecode_hub.boundaries.records import (
    PrepareState,
    WorkspacePhase,
    read_workspace_record,
    workspace_record_path,
    write_workspace_record,
)
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.model import CallRequest
from finecode_hub.paths import HubPaths
from finecode_hub.records import RecordLoaded, read_record
from tests.support.boundary_hub import (
    OWN_ID,
    attach_container,
    call_operation,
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


async def _seed_interrupted_start(paths: HubPaths, workspace: str = "main") -> None:
    pid = await _dead_pid()
    entry = {
        "id": "e-dead-start",
        "operation": "start",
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


def _exec_argvs(fake: FakeEngine) -> list[tuple[str, ...]]:
    return [
        typing.cast(tuple[typing.Any, ...], call)[2]
        for call in fake.calls
        if call[0] == "exec" and len(call) > 2
    ]


async def test_repeat_after_interruption_before_creation_creates(
    tmp_path: Path,
) -> None:
    """Guard: cancelled before create, the repeat creates (already works)."""
    paths, layout_root = _setup(tmp_path)
    _ = make_workspace(paths, layout_root, "finecode", "main")
    fake = FakeEngine(paths)
    await _seed_interrupted_start(paths)
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "done"
    assert outcome["result"]["created"] is True
    assert outcome["result"]["repeated"] is True


@pytest.mark.parametrize(
    "status",
    [
        ContainerStatus.CREATED,
        ContainerStatus.EXITED,
        ContainerStatus.PAUSED,
        ContainerStatus.DEAD,
        ContainerStatus.RUNNING,
    ],
)
async def test_repeat_removes_an_unprepared_container_in_any_status(
    tmp_path: Path, status: ContainerStatus
) -> None:
    """Branch (b): an unprepared container is removed whatever its state."""
    paths, layout_root = _setup(tmp_path)
    record = attach_container(
        paths, layout_root, "main", container_id="cid-1", prepare=PrepareState.PENDING
    )
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            status,
            mounts=layout_mounts(layout_root),
            project=record.container.project,  # type: ignore[union-attr]
        )
    )
    await _seed_interrupted_start(paths)
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "done", outcome
    assert "cid-1" not in fake.containers
    assert ("sh", "start.sh") in _exec_argvs(fake)
    # No start command ever ran in the removed container.
    assert all(
        not (
            call[0] == "exec"
            and len(call) > 2
            and call[1] == "cid-1"
            and call[2] == ("sh", "start.sh")
        )
        for call in fake.calls
    )


async def test_stop_during_an_interrupted_start_is_refused(tmp_path: Path) -> None:
    """Guard: stop after a cancelled start is refused operation-interrupted."""
    paths, layout_root = _setup(tmp_path)
    _ = make_workspace(paths, layout_root, "finecode", "main")
    fake = FakeEngine(paths)
    await _seed_interrupted_start(paths)
    engine = engine_with_specs(paths, fake)
    with pytest.raises(HubRefusal) as exc_info:
        _ = await engine.call(
            CallRequest(
                operation="stop",
                target={"product": "finecode", "workspace": "main"},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
    assert exc_info.value.reason is ReasonName.OPERATION_INTERRUPTED


async def test_repeat_after_prepare_completed_finishes_and_reruns_start_commands(
    tmp_path: Path,
) -> None:
    """Branch (c): a completed container is finished and start commands rerun."""
    for label, status in (
        ("running", ContainerStatus.RUNNING),
        ("exited", ContainerStatus.EXITED),
        ("paused", ContainerStatus.PAUSED),
    ):
        paths, layout_root = _setup(tmp_path / label)
        _ = attach_container(paths, layout_root, "main", container_id="cid-1")
        fake = FakeEngine(paths)
        _ = fake.add_container(
            make_container(
                "cid-1", status, mounts=layout_mounts(layout_root), project="fch-proj"
            )
        )
        await _seed_interrupted_start(paths)
        outcome = await call_operation(
            engine_with_specs(paths, fake), paths, "start", "main"
        )
        assert outcome["status"] == "done", (label, outcome)
        assert outcome["result"]["repeated"] is True
        assert ("sh", "start.sh") in _exec_argvs(fake)
        assert fake.containers["cid-1"].status is ContainerStatus.RUNNING


async def test_repeat_of_out_of_date_stopped_container_ends_refused_not_completed(
    tmp_path: Path,
) -> None:
    """Branch (c) out-of-date: refused FAILED, not started, entry gone."""
    paths, layout_root = _setup(tmp_path)
    record = attach_container(paths, layout_root, "main", container_id="cid-1")
    stale = dataclasses.replace(
        record,
        container=dataclasses.replace(record.container, definition_digest="0" * 64),  # type: ignore[union-attr]
    )
    write_workspace_record(paths, stale)
    # A dead window's listing: the repeat cleans it before deciding.
    dead_dir = layout_root / "finecode" / "deadmade"
    dead_dir.mkdir(parents=True, exist_ok=True)
    entry = {
        "id": "dead-1",
        "install": OWN_ID,
        "operationId": "op-dead",
        "product": "finecode",
        "workspace": "deadmade",
        "containerId": "cid-x",
        "phase": "made",
        "paths": [{"path": str(dead_dir)}],
        "recordedAt": "2026-12-17T00:00:00+00:00",
    }
    _ = paths.made_paths_path.write_text(
        json.dumps({"format": 1, "windows": [entry]}), encoding="utf-8"
    )
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    await _seed_interrupted_start(paths)
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "boundary-out-of-date"
    assert fake.containers["cid-1"].status is ContainerStatus.EXITED
    assert not any(e["operation"] == "start" for e in _entries(paths))
    assert not dead_dir.exists()


async def test_repeat_finishes_a_running_container_without_the_out_of_date_check(
    tmp_path: Path,
) -> None:
    """Branch (c) running: finishes without the out-of-date check (D5.G62)."""
    paths, layout_root = _setup(tmp_path)
    record = attach_container(paths, layout_root, "main", container_id="cid-1")
    stale = dataclasses.replace(
        record,
        container=dataclasses.replace(record.container, definition_digest="0" * 64),  # type: ignore[union-attr]
    )
    write_workspace_record(paths, stale)
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.RUNNING,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    await _seed_interrupted_start(paths)
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "done", outcome
    assert ("sh", "start.sh") in _exec_argvs(fake)


async def test_failed_removal_in_a_repeat_stays_interrupted(tmp_path: Path) -> None:
    """Branch (b) removal failure leaves the operation interrupted (D5.G60)."""
    paths, layout_root = _setup(tmp_path)
    _ = attach_container(
        paths, layout_root, "main", container_id="cid-1", prepare=PrepareState.PENDING
    )
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    fake.fail_on.add("remove")
    await _seed_interrupted_start(paths)
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "interrupted"


def _kill_child_script(
    state_dir: Path, gate_name: str, ready: Path, layout_root: Path
) -> str:
    return (
        "import asyncio, pathlib, sys, time\n"
        "sys.path.insert(0, 'finecode_hub/src')\n"
        "sys.path.insert(0, 'finecode_hub')\n"
        "from finecode_hub.paths import HubPaths, InstallIdentity\n"
        "from finecode_hub.boundaries.ops import boundary_specs\n"
        "from finecode_hub.engine import Engine, OperationCatalogue\n"
        "from finecode_hub.model import CallRequest\n"
        "from finecode_hub.boundaries.records import read_workspace_record\n"
        "from tests.support.fake_engine import FakeEngine\n"
        "from tests.support.boundary_hub import layout_mounts, make_container\n"
        "from finecode_hub.boundaries.engine import ContainerStatus\n"
        f"paths = HubPaths(state_dir=pathlib.Path({str(state_dir)!r}), "
        "install=InstallIdentity(id='0000000000000000', prefix=pathlib.Path('/tmp')))\n"
        f"layout_root = pathlib.Path({str(layout_root)!r})\n"
        "async def main():\n"
        "    fake = FakeEngine(paths)\n"
        f"    gate = fake.gate({gate_name!r})\n"
        "    record = read_workspace_record(paths, 'finecode', 'main')\n"
        "    if record is not None and record.container is not None and record.container.container_id:\n"
        "        hidden = record.container.hidden\n"
        "        fake.add_container(make_container(record.container.container_id, ContainerStatus.EXITED, mounts=layout_mounts(layout_root, hidden), project=record.container.project))\n"
        "    def _block_prepare(argv):\n"
        "        if argv == ('sh', 'prepare.sh'):\n"
        "            time.sleep(60)\n"
        "    if " + repr(gate_name) + " == 'exec':\n"
        "        fake.on_exec = _block_prepare\n"
        "    engine = Engine(paths=paths, catalogue=OperationCatalogue(boundary_specs(paths, fake)), release='0.1.0')\n"
        "    started = await engine.call(CallRequest(operation='start', target={'product': 'finecode', 'workspace': 'main'}, params={}, subscribe=False), subscriber=None)\n"
        f"    pathlib.Path({str(ready)!r}).write_text(getattr(started, 'operation_id', 'started'))\n"
        "    await asyncio.sleep(3600)\n"
        "asyncio.run(main())\n"
    )


def _spawn_kill_child(
    paths: HubPaths, gate_name: str, ready: Path, layout_root: Path
) -> subprocess.Popen[bytes]:
    script = _kill_child_script(paths.state_dir, gate_name, ready, layout_root)
    return subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(Path(__file__).resolve().parents[3]),
    )


def _ready_exists(ready: Path) -> bool:
    return ready.exists()


async def _wait_ready(ready: Path) -> None:
    for _ in range(300):
        if _ready_exists(ready):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("child never became ready")


async def test_server_killed_during_prepare_then_repeat(tmp_path: Path) -> None:
    """Kill -9 during prepare: the repeat removes and recreates (D5.G51)."""
    paths, layout_root = _setup(tmp_path)
    _ = make_workspace(paths, layout_root, "finecode", "main")
    ready = tmp_path / "child-ready"
    child = _spawn_kill_child(paths, "exec", ready, layout_root)
    try:
        await _wait_ready(ready)
        await asyncio.sleep(0.5)
    finally:
        child.send_signal(signal.SIGKILL)
        _ = child.wait(timeout=10)
    record = read_workspace_record(paths, "finecode", "main")
    assert record is not None and record.container is not None
    assert record.container.container_id is not None
    killed_id = record.container.container_id
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            killed_id,
            ContainerStatus.RUNNING,
            mounts=layout_mounts(layout_root),
            project=record.container.project,
        )
    )
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "done", outcome
    assert ("remove", killed_id) in fake.calls
    assert ("sh", "prepare.sh") in _exec_argvs(fake)


async def test_server_killed_inside_the_window_then_repeat_cleans_first(
    tmp_path: Path,
) -> None:
    """Kill inside a window: repeat cleans dead windows first (row D5.G66)."""
    paths, layout_root = _setup(tmp_path)
    sibling = layout_root / "finecode" / "sibling"
    sibling.mkdir(parents=True)
    record = attach_container(
        paths, layout_root, "main", container_id="cid-1", hidden=(sibling,)
    )
    _ = record
    shutil.rmtree(sibling)
    ready = tmp_path / "child-ready"
    child = _spawn_kill_child(paths, "start", ready, layout_root)
    try:
        await _wait_ready(ready)
        await asyncio.sleep(0.5)
        assert sibling.is_dir()  # the window made it
    finally:
        child.send_signal(signal.SIGKILL)
        _ = child.wait(timeout=10)
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.RUNNING,
            mounts=layout_mounts(layout_root, (sibling,)),
            project="fch-proj",
        )
    )
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "done", outcome
    assert not sibling.exists()
    assert targets.listed_empty_paths(paths) == frozenset()
    assert ("sh", "start.sh") in _exec_argvs(fake)


async def test_window_refusal_in_each_repeat_branch(tmp_path: Path) -> None:
    """A planted symlink: (a)/(b) fail, (c) stays interrupted (routed T5)."""
    # Branch (a): no container, creation path refused.
    paths, layout_root = _setup(tmp_path / "a")
    _ = make_workspace(paths, layout_root, "finecode", "main")
    other_ws = make_workspace(paths, layout_root, "finecode", "other")
    sibling = other_ws.wrapper
    shutil.rmtree(sibling)
    sibling.symlink_to(layout_root / ".shared", target_is_directory=True)
    fake = FakeEngine(paths)
    await _seed_interrupted_start(paths)
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "hidden-path-unsafe"
    assert fake.containers == {}
    record_a = read_workspace_record(paths, "finecode", "main")
    assert record_a is not None and record_a.container is None
    assert not any(e["operation"] == "start" for e in _entries(paths))

    # Branch (b): unprepared container removed, then creation refused.
    paths2, layout2 = _setup(tmp_path / "b")
    _ = attach_container(
        paths2, layout2, "main", container_id="cid-1", prepare=PrepareState.PENDING
    )
    other2 = make_workspace(paths2, layout2, "finecode", "other")
    sibling2 = other2.wrapper
    shutil.rmtree(sibling2)
    sibling2.symlink_to(layout2 / ".shared", target_is_directory=True)
    fake2 = FakeEngine(paths2)
    _ = fake2.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout2),
            project="fch-proj",
        )
    )
    await _seed_interrupted_start(paths2)
    outcome2 = await call_operation(
        engine_with_specs(paths2, fake2), paths2, "start", "main"
    )
    assert outcome2["status"] == "failed"
    assert outcome2["reason"] == "hidden-path-unsafe"
    assert fake2.containers == {}
    assert not any(e["operation"] == "start" for e in _entries(paths2))

    # Branch (c): completed exited container stays interrupted.
    paths3, layout3 = _setup(tmp_path / "c")
    _ = attach_container(
        paths3,
        layout3,
        "main",
        container_id="cid-1",
        hidden=(layout3 / "finecode" / "other",),
    )
    sibling3 = layout3 / "finecode" / "other"
    sibling3.parent.mkdir(parents=True, exist_ok=True)
    sibling3.symlink_to(layout3 / ".shared", target_is_directory=True)
    fake3 = FakeEngine(paths3)
    _ = fake3.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout3),
            project="fch-proj",
        )
    )
    await _seed_interrupted_start(paths3)
    outcome3 = await call_operation(
        engine_with_specs(paths3, fake3), paths3, "start", "main"
    )
    assert outcome3["status"] == "interrupted"
    assert "other" in str(outcome3["concerns"])
    assert fake3.containers["cid-1"].status is ContainerStatus.EXITED
    engine3 = engine_with_specs(paths3, fake3)
    with pytest.raises(HubRefusal) as exc_info:
        _ = await engine3.call(
            CallRequest(
                operation="stop",
                target={"product": "finecode", "workspace": "main"},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
    assert exc_info.value.reason is ReasonName.OPERATION_INTERRUPTED
    _ = workspace_record_path(paths3, "finecode", "main")
    _ = WorkspacePhase.COMPLETE
    _ = os.getcwd()
