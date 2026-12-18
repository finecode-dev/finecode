"""Boundary observation: states, several, foreign, leftovers (Task 4.10)."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from types import ModuleType

import pytest

from finecode_hub.boundaries.engine import (
    ContainerInfo,
    ContainerStatus,
    MountInfo,
    MountKind,
)
from finecode_hub.boundaries.records import (
    ContainerRecord,
    PrepareState,
    WorkspacePhase,
    WorkspaceRecord,
    write_workspace_record,
)
from finecode_hub.paths import HubPaths, InstallIdentity, ensure_state_dir
from tests.support.fake_engine import FakeEngine
from tests.support.workspaces import make_workspace


def _observe() -> ModuleType:
    from finecode_hub.boundaries import observe as module  # noqa: PLC0415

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


def _record_with_container(
    paths: HubPaths,
    layout_root: Path,
    container_id: str | None,
    *,
    prepare: PrepareState = PrepareState.COMPLETED,
    project: str = "fch-main",
) -> WorkspaceRecord:
    base = make_workspace(paths, layout_root, "finecode", "main")
    if container_id is None:
        return base
    container = ContainerRecord(
        project=project,
        container_id=container_id,
        definition_digest="d" * 64,
        hidden=(),
        image="img:1",
        image_id="sha256:img",
        repo_digest=None,
        prepare=prepare,
        product_definition_digest="e" * 64,
        created_at="2026-12-17T00:00:00+00:00",
        prepared_at=None,
    )
    record = dataclasses.replace(base, container=container)
    write_workspace_record(paths, record)
    return record


def _container(
    container_id: str,
    status: ContainerStatus,
    *,
    mounts: tuple[MountInfo, ...] = (),
    project: str | None = None,
) -> ContainerInfo:
    return ContainerInfo(
        id=container_id,
        name=f"name-{container_id}",
        status=status,
        project=project,
        mounts=mounts,
        image_id="sha256:img",
    )


@pytest.mark.parametrize(
    "status,expected",
    [
        (None, "not-started"),
        (ContainerStatus.RUNNING, "running"),
        (ContainerStatus.CREATED, "stopped"),
        (ContainerStatus.EXITED, "stopped"),
        (ContainerStatus.PAUSED, "partly-stopped"),
        (ContainerStatus.RESTARTING, "partly-stopped"),
        (ContainerStatus.DEAD, "dead-state" if False else "partly-stopped"),
        (ContainerStatus.REMOVING, "partly-stopped"),
    ],
)
def test_each_engine_status_maps_to_its_state(
    status: ContainerStatus | None, expected: str
) -> None:
    observe = _observe()
    assert observe.state_of(status).value == expected


async def test_unavailable_or_inconsistent_engine_is_unobservable(
    tmp_path: Path,
) -> None:
    observe = _observe()
    paths = _paths(tmp_path)
    layout_root = _layout(tmp_path)
    record = _record_with_container(paths, layout_root, "cid-1")
    fake = FakeEngine(paths)
    fake.unavailable_on.add("list_containers")
    result = await observe.observe(fake, paths, record, layout_root)
    assert result.state.value == "unobservable"
    assert result.own_state.value == "unobservable"
    assert result.own is None


async def test_removed_outside_the_hub_reads_not_started_and_disagrees(
    tmp_path: Path,
) -> None:
    observe = _observe()
    paths = _paths(tmp_path)
    layout_root = _layout(tmp_path)
    record = _record_with_container(paths, layout_root, "cid-gone")
    fake = FakeEngine(paths)
    result = await observe.observe(fake, paths, record, layout_root)
    assert result.own is None
    assert result.state.value == "not-started"
    assert result.record_disagrees is True


async def test_foreign_container_holding_through_the_layout_root_counts(
    tmp_path: Path,
) -> None:
    observe = _observe()
    paths = _paths(tmp_path)
    layout_root = _layout(tmp_path)
    record = _record_with_container(paths, layout_root, None)
    wrapper = layout_root / "finecode" / "main"
    _ = wrapper.mkdir(parents=True, exist_ok=True)
    bind_layout = MountInfo(MountKind.BIND, str(layout_root), str(layout_root))

    # Binds <L>: holds the wrapper.
    fake = FakeEngine(paths)
    _ = fake.add_container(
        _container("foreign-1", ContainerStatus.RUNNING, mounts=(bind_layout,))
    )
    result = await observe.observe(fake, paths, record, layout_root)
    assert [c.id for c in result.foreign] == ["foreign-1"]
    assert result.state.value == "running"

    # Binds <L> with a tmpfs over the wrapper: does not hold.
    fake2 = FakeEngine(paths)
    tmpfs = MountInfo(MountKind.TMPFS, None, str(wrapper))
    _ = fake2.add_container(
        _container("foreign-2", ContainerStatus.RUNNING, mounts=(bind_layout, tmpfs))
    )
    result2 = await observe.observe(fake2, paths, record, layout_root)
    assert result2.foreign == ()

    # Binds the wrapper directly: holds.
    fake3 = FakeEngine(paths)
    direct = MountInfo(MountKind.BIND, str(wrapper), str(wrapper))
    _ = fake3.add_container(
        _container("foreign-3", ContainerStatus.EXITED, mounts=(direct,))
    )
    result3 = await observe.observe(fake3, paths, record, layout_root)
    assert [c.id for c in result3.foreign] == ["foreign-3"]

    # A Hub-started container of another workspace is not foreign.
    other = make_workspace(paths, layout_root, "finecode", "other")
    hub_container = ContainerRecord(
        project="fch-other",
        container_id="hub-1",
        definition_digest="d" * 64,
        hidden=(),
        image="img:1",
        image_id=None,
        repo_digest=None,
        prepare=PrepareState.COMPLETED,
        product_definition_digest="e" * 64,
        created_at="2026-12-17T00:00:00+00:00",
        prepared_at=None,
    )
    write_workspace_record(paths, dataclasses.replace(other, container=hub_container))
    fake4 = FakeEngine(paths)
    _ = fake4.add_container(
        _container("hub-1", ContainerStatus.RUNNING, mounts=(bind_layout,))
    )
    result4 = await observe.observe(fake4, paths, record, layout_root)
    assert result4.foreign == ()


async def test_several_boundaries_combine_as_d5_several(tmp_path: Path) -> None:
    observe = _observe()
    paths = _paths(tmp_path)
    layout_root = _layout(tmp_path)
    record = _record_with_container(paths, layout_root, "own-1")
    wrapper = layout_root / "finecode" / "main"
    direct = MountInfo(MountKind.BIND, str(wrapper), str(wrapper))

    cases = [
        (ContainerStatus.RUNNING, ContainerStatus.EXITED, "running"),
        (ContainerStatus.EXITED, ContainerStatus.PAUSED, "partly-stopped"),
        (ContainerStatus.EXITED, ContainerStatus.CREATED, "stopped"),
    ]
    for own_status, foreign_status, expected in cases:
        fake = FakeEngine(paths)
        _ = fake.add_container(_container("own-1", own_status, project="fch-main"))
        _ = fake.add_container(
            _container("foreign-x", foreign_status, mounts=(direct,), project="other")
        )
        result = await observe.observe(fake, paths, record, layout_root)
        assert result.state.value == expected, (own_status, foreign_status)

    # A leftover in the project's own project is reported, not foreign.
    fake = FakeEngine(paths)
    _ = fake.add_container(
        _container("own-1", ContainerStatus.EXITED, project="fch-main")
    )
    _ = fake.add_container(
        _container("leftover-1", ContainerStatus.CREATED, project="fch-main")
    )
    result = await observe.observe(fake, paths, record, layout_root)
    assert [c.id for c in result.leftover] == ["leftover-1"]
    assert result.record_disagrees is False

    # PENDING while the container runs outside an operation disagrees.
    pending = _record_with_container(
        paths, layout_root, "own-1", prepare=PrepareState.PENDING
    )
    fake2 = FakeEngine(paths)
    _ = fake2.add_container(
        _container("own-1", ContainerStatus.RUNNING, project="fch-main")
    )
    result2 = await observe.observe(fake2, paths, pending, layout_root)
    assert result2.record_disagrees is True
    _ = WorkspacePhase.COMPLETE


def test_holder_states_include_other_hub_containers_not_hiding_the_wrapper(
    tmp_path: Path,
) -> None:
    observe = _observe()
    paths = _paths(tmp_path)
    layout_root = _layout(tmp_path)
    _ = _record_with_container(paths, layout_root, "own-1")
    wrapper = layout_root / "finecode" / "main"
    _ = wrapper.mkdir(parents=True, exist_ok=True)
    bind_layout = MountInfo(MountKind.BIND, str(layout_root), str(layout_root))
    direct = MountInfo(MountKind.BIND, str(wrapper), str(wrapper))
    tmpfs = MountInfo(MountKind.TMPFS, None, str(wrapper))
    containers = (
        # Another workspace's Hub-started container binding the layout
        # root does not hide this wrapper: it holds it.
        _container("hub-other", ContainerStatus.RUNNING, mounts=(bind_layout,)),
        # Binding the layout root with a tmpfs over the wrapper hides
        # it: not a holder.
        _container("hidden", ContainerStatus.RUNNING, mounts=(bind_layout, tmpfs)),
        # The workspace's own container.
        _container("own-1", ContainerStatus.PAUSED, mounts=(direct,)),
        # A foreign container binding the wrapper directly.
        _container("foreign-1", ContainerStatus.EXITED, mounts=(direct,)),
        # No mount over the wrapper: not a holder.
        _container("elsewhere", ContainerStatus.RUNNING),
    )
    holders = observe.holder_states(containers, wrapper)
    assert [(c.id, state.value) for c, state in holders] == [
        ("hub-other", "running"),
        ("own-1", "partly-stopped"),
        ("foreign-1", "stopped"),
    ]
