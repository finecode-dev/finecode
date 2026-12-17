"""A workspace start starts its product's services before its start commands."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import typing
from pathlib import Path

from finecode_hub.boundaries.definition import definition_digest
from finecode_hub.boundaries.engine import ContainerStatus
from finecode_hub.boundaries.records import (
    PrepareState,
    read_workspace_record,
    write_workspace_record,
)
from finecode_hub.boundaries.service_templates import (
    forwarder_project,
    service_project,
)
from finecode_hub.paths import HubPaths
from tests.support.boundary_hub import (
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


def _setup_create(tmp_path: Path) -> tuple[HubPaths, Path, FakeEngine]:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    _ = make_workspace(paths, layout_root, "finecode", "main")
    return paths, layout_root, FakeEngine(paths)


def _call_index(
    fake: FakeEngine, predicate: typing.Callable[[tuple[object, ...]], bool]
) -> int:
    for index, call in enumerate(fake.calls):
        if predicate(call):
            return index
    raise AssertionError(f"call not found in {fake.calls!r}")


async def test_create_path_starts_falkordb_before_the_first_start_command(
    tmp_path: Path,
) -> None:
    """FalkorDB starts after the workspace window and before start commands run."""
    paths, _layout, fake = _setup_create(tmp_path)
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "done", outcome
    result = outcome["result"]
    assert result["services"][0]["outcome"] == "started"
    falkordb_id = result["services"][0]["container"]
    workspace_start = _call_index(
        fake, lambda c: len(c) > 1 and c[0] == "start" and c[1] == result["container"]
    )
    falkordb_start = _call_index(
        fake, lambda c: len(c) > 1 and c[0] == "start" and c[1] == falkordb_id
    )
    start_exec = _call_index(
        fake,
        lambda c: len(c) > 2 and c[0] == "exec" and c[2] == ("sh", "start.sh"),
    )
    assert workspace_start < falkordb_start < start_exec


async def test_running_workspace_start_starts_services_and_a_missing_forwarder(
    tmp_path: Path,
) -> None:
    """A Part 4 boundary already running gains FalkorDB and its forwarder on start."""
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    _ = attach_container(paths, layout_root, "main", container_id="cid-1")
    fake = FakeEngine(paths)
    fake.networks.add("fch-proj_default")
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.RUNNING,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "done", outcome
    result = outcome["result"]
    assert result["services"][0]["outcome"] == "started"
    assert result["forwarder"]["outcome"] == "started"
    exec_argvs = [c[2] for c in fake.calls if len(c) > 2 and c[0] == "exec"]
    assert ("sh", "start.sh") not in exec_argvs
    fwd = [
        c
        for c in fake.containers.values()
        if c.project == forwarder_project("fch-proj")
    ]
    assert fwd and fwd[0].status is ContainerStatus.RUNNING


async def test_failing_falkordb_pull_leaves_the_start_done_and_named(
    tmp_path: Path,
) -> None:
    """A failing FalkorDB pull never fails the workspace start."""
    paths, _layout, fake = _setup_create(tmp_path)
    fake.pull_failures.add("falkordb/falkordb:v4.18.4-alpine")
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "done", outcome
    assert outcome["result"]["services"][0]["outcome"] == "failed"
    assert "pull failed" in outcome["result"]["services"][0]["detail"]


async def test_refused_start_runs_no_services_step(tmp_path: Path) -> None:
    """A refused start makes no call creating or starting any service or forwarder."""
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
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
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "failed", outcome
    service_projects = {
        service_project("finecode", "falkordb"),
        forwarder_project("fch-proj"),
    }
    assert not any(
        len(c) > 1 and c[0] == "create" and c[1] in service_projects for c in fake.calls
    )
    assert not fake.network_labels


async def test_workspace_digest_is_unchanged_by_services(tmp_path: Path) -> None:
    """Enabling services does not change the workspace container's digest."""
    paths, layout_root, fake = _setup_create(tmp_path)
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "done", outcome
    record = read_workspace_record(paths, "finecode", "main")
    assert record is not None and record.container is not None
    assert record.container.definition_digest == definition_digest(
        layout_root, "finecode", "main", container_settings()
    )


async def _dead_pid() -> int:
    child = await asyncio.create_subprocess_exec(
        "true", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    await child.wait()
    assert child.pid is not None
    return child.pid


async def _seed_interrupted(paths: HubPaths) -> None:
    pid = await _dead_pid()
    entry = {
        "id": "e-dead-start",
        "operation": "start",
        "scope": "workspace",
        "product": "finecode",
        "workspace": "main",
        "install": "0" * 16,
        "release": "0.1.0",
        "server_pid": pid,
        "server_started": 0.0,
        "started_at": "2026-01-01T00:00:00+00:00",
        "excludes_workspaces": False,
        "if_server_dies": "interrupted",
        "status": "running",
        "interrupted_reason": None,
    }
    _ = paths.operations_path.write_text(
        json.dumps({"format": 1, "entries": [entry], "outcomes": {}}), encoding="utf-8"
    )


async def test_existing_container_start_starts_falkordb(tmp_path: Path) -> None:
    """A stopped prepared container's start starts FalkorDB before start commands."""
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    _ = attach_container(paths, layout_root, "main", container_id="cid-1")
    fake = FakeEngine(paths)
    fake.networks.add("fch-proj_default")
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "done", outcome
    result = outcome["result"]
    assert result["services"][0]["outcome"] == "started"
    falk_start = _call_index(
        fake,
        lambda c: (
            len(c) > 1
            and c[0] == "start"
            and c[1] == result["services"][0]["container"]
        ),
    )
    start_exec = _call_index(
        fake, lambda c: len(c) > 2 and c[0] == "exec" and c[2] == ("sh", "start.sh")
    )
    assert falk_start < start_exec


async def test_repeat_ends_run_the_services_step(tmp_path: Path) -> None:
    """Every successful repeat end carries services and a running forwarder."""
    for branch in ("a-unprepared", "b-leftover", "c-running", "c-stopped"):
        paths = make_paths(tmp_path / branch)
        layout_root = make_layout(tmp_path / branch)
        _ = register_product(paths, layout_root)
        fake = FakeEngine(paths)
        if branch == "a-unprepared":
            _ = attach_container(
                paths,
                layout_root,
                "main",
                container_id="cid-1",
                prepare=PrepareState.PENDING,
            )
            _ = fake.add_container(
                make_container(
                    "cid-1",
                    ContainerStatus.EXITED,
                    mounts=layout_mounts(layout_root),
                    project="fch-proj",
                )
            )
        elif branch == "b-leftover":
            _ = attach_container(paths, layout_root, "main", container_id="cid-1")
            fake.networks.add("fch-proj_default")
            _ = fake.add_container(
                make_container(
                    "left-1",
                    ContainerStatus.EXITED,
                    mounts=layout_mounts(layout_root),
                    project="fch-proj",
                )
            )
        elif branch == "c-running":
            _ = attach_container(paths, layout_root, "main", container_id="cid-1")
            fake.networks.add("fch-proj_default")
            _ = fake.add_container(
                make_container(
                    "cid-1",
                    ContainerStatus.RUNNING,
                    mounts=layout_mounts(layout_root),
                    project="fch-proj",
                )
            )
        else:
            _ = attach_container(paths, layout_root, "main", container_id="cid-1")
            fake.networks.add("fch-proj_default")
            _ = fake.add_container(
                make_container(
                    "cid-1",
                    ContainerStatus.EXITED,
                    mounts=layout_mounts(layout_root),
                    project="fch-proj",
                )
            )
        await _seed_interrupted(paths)
        outcome = await call_operation(
            engine_with_specs(paths, fake), paths, "start", "main"
        )
        assert outcome["status"] == "done", (branch, outcome)
        result = outcome["result"]
        assert result["services"][0]["outcome"] in ("started", "already-running"), (
            branch,
            result,
        )
        assert result["forwarder"]["container"] is not None, (branch, result)
        fwd = fake.containers.get(typing.cast(str, result["forwarder"]["container"]))
        assert fwd is not None and fwd.status is ContainerStatus.RUNNING, (
            branch,
            result,
        )


async def test_out_of_date_repeat_runs_no_services_step(tmp_path: Path) -> None:
    """The repeat's refused out-of-date end makes no service call."""
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    record = attach_container(paths, layout_root, "main", container_id="cid-1")
    stale = dataclasses.replace(
        record,
        container=dataclasses.replace(record.container, definition_digest="0" * 64),  # type: ignore[union-attr]
    )
    write_workspace_record(paths, stale)
    fake = FakeEngine(paths)
    fake.networks.add("fch-proj_default")
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    await _seed_interrupted(paths)
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "failed", outcome
    assert not fake.network_labels


async def test_self_exited_workspace_keeps_services(tmp_path: Path) -> None:
    """A self-exited workspace leaves FalkorDB running for its next start."""
    paths, _layout, fake = _setup_create(tmp_path)
    engine = engine_with_specs(paths, fake)
    first = await call_operation(engine, paths, "start", "main")
    assert first["status"] == "done", first
    workspace_id = first["result"]["container"]
    falkordb_id = first["result"]["services"][0]["container"]
    fake.set_status(workspace_id, ContainerStatus.EXITED)
    second = await call_operation(engine, paths, "start", "main")
    assert second["status"] == "done", second
    assert second["result"]["container"] == workspace_id
    assert second["result"]["services"][0]["outcome"] == "already-running"
    assert fake.containers[falkordb_id].status is ContainerStatus.RUNNING
