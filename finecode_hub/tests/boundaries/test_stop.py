"""Stop operation (Task 4.11)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from finecode_hub.boundaries.engine import ContainerStatus, MountInfo, MountKind
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.model import CallRequest
from finecode_hub.paths import HubPaths
from tests.support.boundary_hub import (
    attach_container,
    call_operation,
    engine_with_specs,
    entries,
    layout_mounts,
    make_container,
    make_layout,
    make_paths,
    register_product,
)
from tests.support.fake_engine import FakeEngine


def _setup(
    tmp_path: Path, status: ContainerStatus, *, cid: str = "cid-1"
) -> tuple[HubPaths, Path, FakeEngine]:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    _record = attach_container(paths, layout_root, "main", container_id=cid)
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            cid,
            status,
            mounts=layout_mounts(layout_root),
            project=_record.container.project if _record.container else "fch-proj",
        )
    )
    return paths, layout_root, fake


async def test_stop_succeeds_only_when_the_container_is_down(tmp_path: Path) -> None:
    """Exit after stop succeeds; still running after stop fails as running."""
    paths, _layout, fake = _setup(tmp_path, ContainerStatus.RUNNING)
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "stop", "main")
    assert outcome["status"] == "done"
    assert fake.containers["cid-1"].status is ContainerStatus.EXITED

    # A stop that leaves it running fails, and a repeated stop runs again.
    paths2 = make_paths(tmp_path / "second")
    layout2 = make_layout(tmp_path / "second")
    _ = register_product(paths2, layout2)
    _ = attach_container(paths2, layout2, "main", container_id="cid-1")
    fake2 = FakeEngine(paths2)
    _ = fake2.add_container(
        make_container("cid-1", ContainerStatus.RUNNING, mounts=layout_mounts(layout2))
    )
    fake2.stop_leaves_running.add("cid-1")
    engine2 = engine_with_specs(paths2, fake2)
    outcome2 = await call_operation(engine2, paths2, "stop", "main")
    assert outcome2["status"] == "failed"
    assert outcome2["reason"] == "stop-failed"
    assert fake2.containers["cid-1"].status is ContainerStatus.RUNNING
    outcome3 = await call_operation(engine2, paths2, "stop", "main")
    assert outcome3["status"] == "failed"
    assert sum(1 for call in fake2.calls if call[0] == "stop") >= 2


async def test_stop_of_a_stopped_boundary_is_unchanged(tmp_path: Path) -> None:
    """Stopping an exited container mutates nothing."""
    paths, _layout, fake = _setup(tmp_path, ContainerStatus.EXITED)
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "stop", "main")
    assert outcome["status"] == "done"
    assert all(call[0] != "stop" for call in fake.calls)
    assert fake.containers["cid-1"].status is ContainerStatus.EXITED


async def test_foreign_running_boundary_stop_stops_own_then_fails_naming_it(
    tmp_path: Path,
) -> None:
    """A foreign running boundary: own is stopped, then the stop fails naming it."""
    paths, layout_root, fake = _setup(tmp_path, ContainerStatus.RUNNING)
    wrapper = layout_root / "finecode" / "main"
    foreign = make_container(
        "foreign-1",
        ContainerStatus.RUNNING,
        mounts=(MountInfo(MountKind.BIND, str(wrapper), str(wrapper)),),
        project="other",
    )
    _ = fake.add_container(foreign)
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "stop", "main")
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "foreign-boundary-running"
    assert "foreign-1" in str(outcome["concerns"]) or "name-foreign-1" in str(
        outcome["concerns"]
    )
    assert fake.containers["cid-1"].status is ContainerStatus.EXITED
    assert fake.containers["foreign-1"].status is ContainerStatus.RUNNING


async def test_stop_while_another_operation_runs_is_refused(tmp_path: Path) -> None:
    """A gated start in progress refuses stop with operation-running."""
    paths, _layout_root, fake = _setup(tmp_path, ContainerStatus.CREATED)
    # No container recorded as running: start takes the creation path and
    # blocks at the gated create, holding the workspace exclusion.
    fake.containers.clear()
    _gate = fake.gate("create")
    engine = engine_with_specs(paths, fake)
    task = asyncio.create_task(call_operation(engine, paths, "start", "main"))
    await asyncio.sleep(0.3)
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
    assert exc_info.value.reason is ReasonName.OPERATION_RUNNING
    _gate.set()
    _ = await asyncio.wait_for(task, timeout=10)


async def test_stop_never_touches_another_container(tmp_path: Path) -> None:
    """Stopping workspace A leaves workspace B's container running and uncalled."""
    paths, layout_root, fake = _setup(tmp_path, ContainerStatus.RUNNING)
    _ = attach_container(
        paths, layout_root, "other", container_id="cid-2", project="fch-other"
    )
    _ = fake.add_container(
        make_container(
            "cid-2",
            ContainerStatus.RUNNING,
            mounts=layout_mounts(layout_root),
            project="fch-other",
        )
    )
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "stop", "main")
    assert outcome["status"] == "done"
    assert fake.containers["cid-2"].status is ContainerStatus.RUNNING
    assert all(
        "cid-2" not in str(call)
        for call in fake.calls
        if call and call[0] in ("stop", "remove", "start")
    )
    _ = entries(paths)
