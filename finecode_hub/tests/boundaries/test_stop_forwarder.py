"""Stop stops the workspace's forwarder and never its product's services."""

from __future__ import annotations

from pathlib import Path

from finecode_hub.boundaries.definition import project_name
from finecode_hub.boundaries.engine import ContainerInfo, ContainerStatus, ExecResult
from finecode_hub.boundaries.service_templates import (
    FORWARDER_PRODUCT_LABEL,
    FORWARDER_TEMPLATE_LABEL,
    FORWARDER_WORKSPACE_LABEL,
    forwarder_project,
)
from finecode_hub.paths import HubPaths
from tests.support.boundary_hub import (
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


def _forwarder(
    cid: str, workspace: str, status: ContainerStatus, ws_project: str
) -> ContainerInfo:
    return ContainerInfo(
        id=cid,
        name=f"fwd-{cid}",
        status=status,
        project=forwarder_project(ws_project),
        mounts=(),
        image_id="sha256:y",
        hub_labels=(
            (FORWARDER_PRODUCT_LABEL, "finecode"),
            (FORWARDER_TEMPLATE_LABEL, "1"),
            (FORWARDER_WORKSPACE_LABEL, workspace),
        ),
    )


def _setup_two(tmp_path: Path) -> tuple[HubPaths, FakeEngine]:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    fake = FakeEngine(paths)
    for workspace, cid, other in (
        ("main", "cid-a", "other"),
        ("other", "cid-b", "main"),
    ):
        project = f"fch-{workspace}"
        hidden = (layout_root / "finecode" / other,)
        _ = attach_container(
            paths,
            layout_root,
            workspace,
            container_id=cid,
            project=project,
            hidden=hidden,
        )
        _ = fake.add_container(
            make_container(
                cid,
                ContainerStatus.EXITED,
                mounts=layout_mounts(layout_root, hidden),
                project=project,
            )
        )
        fake.networks.add(f"{project}_default")
    return paths, fake


async def test_stop_of_a_leaves_services_and_b_running(tmp_path: Path) -> None:
    """Stopping A stops only A's forwarder; FalkorDB and B keep running."""
    paths, fake = _setup_two(tmp_path)
    engine = engine_with_specs(paths, fake)
    start_a = await call_operation(engine, paths, "start", "main")
    start_b = await call_operation(engine, paths, "start", "other")
    assert start_a["status"] == "done" and start_b["status"] == "done", (
        start_a,
        start_b,
    )
    falkordb_id = start_a["result"]["services"][0]["container"]
    fwd_b_id = start_b["result"]["forwarder"]["container"]
    outcome = await call_operation(engine, paths, "stop", "main")
    assert outcome["status"] == "done", outcome
    assert outcome["result"]["forwarder"]["outcome"] == "stopped"
    assert fake.containers[falkordb_id].status is ContainerStatus.RUNNING
    assert fake.containers["cid-b"].status is ContainerStatus.RUNNING
    assert fake.containers[fwd_b_id].status is ContainerStatus.RUNNING


async def test_stop_of_a_stopped_boundary_stops_a_running_forwarder(
    tmp_path: Path,
) -> None:
    """A stopped workspace's running forwarder is still stopped by its stop."""
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    _ = attach_container(
        paths, layout_root, "main", container_id="cid-1", project="fch-proj"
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
    _ = fake.add_container(
        _forwarder("fwd-1", "main", ContainerStatus.RUNNING, "fch-proj")
    )
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "stop", "main"
    )
    assert outcome["status"] == "done", outcome
    assert outcome["result"]["forwarder"]["outcome"] == "stopped"
    assert fake.containers["fwd-1"].status is ContainerStatus.EXITED


async def test_forwarder_stop_failure_leaves_the_stop_done_and_named(
    tmp_path: Path,
) -> None:
    """A forwarder that cannot be stopped is named; the stop stays done."""
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    _ = attach_container(
        paths, layout_root, "main", container_id="cid-1", project="fch-proj"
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
    _ = fake.add_container(
        _forwarder("fwd-1", "main", ContainerStatus.RUNNING, "fch-proj")
    )
    fake.stop_leaves_running.add("fwd-1")
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "stop", "main"
    )
    assert outcome["status"] == "done", outcome
    assert outcome["result"]["boundaryState"] == "stopped"
    assert outcome["result"]["forwarder"]["outcome"] == "failed"


async def test_rollback_removes_the_forwarder_first(tmp_path: Path) -> None:
    """Rollback removes the forwarder before the workspace network."""
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    _ = make_workspace(paths, layout_root, "finecode", "main")
    fake = FakeEngine(paths)
    ws_project = project_name("finecode", "main")
    _ = fake.add_container(
        _forwarder("fwd-1", "main", ContainerStatus.RUNNING, ws_project)
    )
    fake.exec_results[("sh", "prepare.sh")] = ExecResult(3, False, "prep boom")
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "failed", outcome
    remove_fwd = next(
        i
        for i, c in enumerate(fake.calls)
        if len(c) > 1 and c[0] == "remove" and c[1] == "fwd-1"
    )
    remove_net = next(
        i
        for i, c in enumerate(fake.calls)
        if len(c) > 1 and c[0] == "remove_network" and c[1] == f"{ws_project}_default"
    )
    assert remove_fwd < remove_net
    assert "fwd-1" not in fake.containers
