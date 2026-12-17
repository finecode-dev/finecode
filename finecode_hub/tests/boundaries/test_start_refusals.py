"""Start refusals in their fixed order (Task 4.12a)."""

from __future__ import annotations

import dataclasses
import shutil
import typing
from pathlib import Path

import pytest

from finecode_hub.boundaries.engine import ContainerStatus, MountInfo, MountKind
from finecode_hub.boundaries.records import (
    WorkspacePhase,
    workspace_record_path,
    write_workspace_record,
)
from finecode_hub.engine import Engine
from finecode_hub.model import CallRequest, Started
from finecode_hub.paths import HubPaths
from finecode_hub.products.records import read_product_data, write_product_data
from tests.support.boundary_hub import (
    attach_container,
    container_settings,
    engine_with_specs,
    layout_mounts,
    make_container,
    make_layout,
    make_paths,
    outcomes,
    register_product,
    wait_for_outcome,
)
from tests.support.fake_engine import FakeEngine
from tests.support.workspaces import make_workspace


def _setup(tmp_path: Path) -> tuple[HubPaths, Path]:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    return paths, layout_root


def _add(
    layout_root: Path,
    fake: FakeEngine,
    cid: str,
    status: ContainerStatus,
    *,
    project: str = "fch-proj",
    hidden: tuple[Path, ...] = (),
) -> None:
    _ = fake.add_container(
        make_container(
            cid, status, mounts=layout_mounts(layout_root, hidden), project=project
        )
    )


async def _start(
    engine: Engine, paths: HubPaths, workspace: str = "main"
) -> typing.Any:
    request = CallRequest(
        operation="start",
        target={"product": "finecode", "workspace": workspace},
        params={},
        subscribe=False,
    )
    started = await engine.call(request, subscriber=None)
    assert isinstance(started, Started)
    return await wait_for_outcome(paths, f"finecode/{workspace}")


async def test_start_refusal_order(tmp_path: Path) -> None:
    """Refusals fire in D5.start's order where several would apply."""
    paths, layout_root = _setup(tmp_path)
    record = attach_container(
        paths, layout_root, "main", container_id="cid-1", hidden=()
    )
    wrapper = layout_root / "finecode" / "main"
    foreign = MountInfo(MountKind.BIND, str(wrapper), str(wrapper))

    # Stale stopped own + running foreign -> foreign wins over out-of-date.
    stale = dataclasses.replace(
        record,
        container=dataclasses.replace(record.container, definition_digest="0" * 64),  # type: ignore[union-attr]
    )
    _ = write_workspace_record(paths, stale)
    fake = FakeEngine(paths)
    _add(layout_root, fake, "cid-1", ContainerStatus.EXITED)
    _ = fake.add_container(
        make_container(
            "foreign-1", ContainerStatus.RUNNING, mounts=(foreign,), project="other"
        )
    )
    outcome = await _start(engine_with_specs(paths, fake), paths)
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "foreign-boundary-running"

    # Stale partly stopped, no foreign -> partly-stopped wins over out-of-date.
    fake2 = FakeEngine(paths)
    _add(layout_root, fake2, "cid-1", ContainerStatus.PAUSED)
    outcome = await _start(engine_with_specs(paths, fake2), paths)
    assert outcome["reason"] == "boundary-partly-stopped"

    # Stale running -> done unchanged (no out-of-date check).
    fake3 = FakeEngine(paths)
    _add(layout_root, fake3, "cid-1", ContainerStatus.RUNNING)
    outcome = await _start(engine_with_specs(paths, fake3), paths)
    assert outcome["status"] == "done"

    # Unobservable with a stale record -> engine-unobservable.
    fake4 = FakeEngine(paths)
    fake4.unavailable_on.add("list_containers")
    outcome = await _start(engine_with_specs(paths, fake4), paths)
    assert outcome["reason"] == "engine-unobservable"


async def test_lifecycle_state_refuses_before_any_engine_call(tmp_path: Path) -> None:
    """S1/S2/S13/S14/S15 refuse start before any engine call."""
    paths, layout_root = _setup(tmp_path)
    fake = FakeEngine(paths)
    engine = engine_with_specs(paths, fake)

    async def refused(workspace: str) -> str:
        outcome = await _start(engine, paths, workspace)
        assert outcome["status"] == "failed"
        return str(outcome["reason"])

    assert await refused("ghost") == "unknown-workspace"
    orphan = layout_root / "finecode" / "orphan"
    orphan.mkdir(parents=True)
    assert await refused("orphan") == "workspace-not-registered"

    removed = make_workspace(paths, layout_root, "finecode", "gone")
    _ = write_workspace_record(
        paths, dataclasses.replace(removed, phase=WorkspacePhase.REMOVED)
    )
    assert await refused("gone") == "workspace-removed"

    broken = make_workspace(paths, layout_root, "finecode", "broken")
    _ = workspace_record_path(paths, "finecode", "broken").write_text(
        "{bad", encoding="utf-8"
    )
    assert await refused("broken") == "record-unreadable"
    _ = broken

    main = make_workspace(paths, layout_root, "finecode", "main")
    shutil.rmtree(main.wrapper)
    assert await refused("main") == "wrapper-missing"
    assert all(
        call[0] not in ("pull", "create", "start", "stop", "exec")
        for call in fake.calls
    )


@pytest.mark.parametrize(
    "status",
    [
        ContainerStatus.PAUSED,
        ContainerStatus.RESTARTING,
        ContainerStatus.DEAD,
        ContainerStatus.REMOVING,
    ],
)
async def test_partly_stopped_refuses_naming_the_state(
    tmp_path: Path, status: ContainerStatus
) -> None:
    paths, layout_root = _setup(tmp_path)
    _ = attach_container(paths, layout_root, "main", container_id="cid-1")
    fake = FakeEngine(paths)
    _add(layout_root, fake, "cid-1", status)
    outcome = await _start(engine_with_specs(paths, fake), paths)
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "boundary-partly-stopped"
    assert status.value in str(outcome["concerns"]) or outcome["concerns"].get(
        "boundaryState"
    ) in {"paused", "restarting", "dead", "removing", "partly-stopped"}


async def test_out_of_date_names_the_change(tmp_path: Path) -> None:
    paths, layout_root = _setup(tmp_path)
    record = attach_container(paths, layout_root, "main", container_id="cid-1")
    fake = FakeEngine(paths)
    _add(layout_root, fake, "cid-1", ContainerStatus.EXITED)

    # Changed image (definition digest) -> change=definition.
    stale = dataclasses.replace(
        record,
        container=dataclasses.replace(record.container, definition_digest="0" * 64),  # type: ignore[union-attr]
    )
    _ = write_workspace_record(paths, stale)
    outcome = await _start(engine_with_specs(paths, fake), paths)
    assert outcome["reason"] == "boundary-out-of-date"
    assert outcome["concerns"].get("change") == "definition"

    # New recorded wrapper not hidden -> change=wrapper + path.
    _ = write_workspace_record(paths, record)
    _ = attach_container(paths, layout_root, "late", container_id="cid-late")
    outcome = await _start(engine_with_specs(paths, fake), paths)
    assert outcome["reason"] == "boundary-out-of-date"
    assert outcome["concerns"].get("change") == "wrapper"
    assert outcome["concerns"].get("path") == str(layout_root / "finecode" / "late")

    # A changed start command only is not out of date.
    _ = workspace_record_path(paths, "finecode", "late").unlink()
    product_data = read_product_data(paths, "finecode")
    assert product_data is not None
    _ = register_product(
        paths,
        layout_root,
        settings=container_settings(start=(("sh", "new-start.sh"),)),
    )
    outcome = await _start(engine_with_specs(paths, fake), paths)
    assert outcome["status"] == "done"

    # An unrecorded new directory forces nothing.
    (layout_root / "finecode" / "unrecorded").mkdir(parents=True, exist_ok=True)
    fake.set_status("cid-1", ContainerStatus.EXITED)
    outcome = await _start(engine_with_specs(paths, fake), paths)
    assert outcome["status"] == "done"
    _ = outcomes(paths)


async def test_container_settings_missing_is_refused(tmp_path: Path) -> None:
    """A product record without a container table refuses start naming it."""
    paths, layout_root = _setup(tmp_path)
    data = read_product_data(paths, "finecode")
    assert data is not None
    # Rewrite the product record with container=None.
    no_container = dataclasses.replace(
        data, definition=dataclasses.replace(data.definition, container=None)
    )
    write_product_data(paths, "finecode", no_container)
    _ = attach_container(paths, layout_root, "main", container_id="cid-1")
    fake = FakeEngine(paths)
    _add(layout_root, fake, "cid-1", ContainerStatus.EXITED)
    outcome = await _start(engine_with_specs(paths, fake), paths)
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "container-settings-missing"
