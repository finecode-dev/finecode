"""Observation: the state of one workspace's boundary (Task 4.10)."""

from __future__ import annotations

import enum
import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from finecode_hub.errors import HubRefusal
from finecode_hub.paths import HubPaths

from .definition import project_name
from .engine import (
    ContainerEngine,
    ContainerInfo,
    ContainerStatus,
    EngineUnavailable,
    MountKind,
)
from .records import PrepareState, WorkspaceRecord, list_workspace_records


class BoundaryState(enum.StrEnum):
    """The combined state of a workspace's boundaries."""

    NOT_STARTED = "not-started"
    RUNNING = "running"
    STOPPED = "stopped"
    PARTLY_STOPPED = "partly-stopped"
    UNOBSERVABLE = "unobservable"


def state_of(status: ContainerStatus | None) -> BoundaryState:
    """Map one engine status (None = absent) to a boundary state."""
    if status is None:
        return BoundaryState.NOT_STARTED
    if status is ContainerStatus.RUNNING:
        return BoundaryState.RUNNING
    if status in (ContainerStatus.CREATED, ContainerStatus.EXITED):
        return BoundaryState.STOPPED
    return BoundaryState.PARTLY_STOPPED


@dataclass(frozen=True)
class Observation:
    """One observation of a workspace record against the engine."""

    own: ContainerInfo | None
    own_state: BoundaryState
    foreign: tuple[ContainerInfo, ...]
    leftover: tuple[ContainerInfo, ...]
    state: BoundaryState
    record_disagrees: bool


def combine_states(states: list[BoundaryState]) -> BoundaryState:
    if BoundaryState.RUNNING in states:
        return BoundaryState.RUNNING
    if BoundaryState.PARTLY_STOPPED in states:
        return BoundaryState.PARTLY_STOPPED
    if all(state is BoundaryState.NOT_STARTED for state in states):
        return BoundaryState.NOT_STARTED
    if BoundaryState.UNOBSERVABLE in states:
        return BoundaryState.UNOBSERVABLE
    return BoundaryState.STOPPED


def holds(container: ContainerInfo, wrapper: Path) -> bool:
    """Whether a container holds ``wrapper`` through a bind mount (D5.foreign)."""
    wrapper_posix = PurePosixPath(os.fspath(wrapper))
    for mount in container.mounts:
        if mount.kind is not MountKind.BIND or mount.source is None:
            continue
        source = PurePosixPath(mount.source)
        if wrapper_posix != source and source not in wrapper_posix.parents:
            continue
        destination = PurePosixPath(mount.destination)
        try:
            relative = wrapper_posix.relative_to(source)
        except ValueError:
            continue
        wrapper_in_container = destination / relative
        covered = False
        for other in container.mounts:
            if other is mount:
                continue
            other_point = PurePosixPath(other.destination)
            if other_point == wrapper_in_container:
                covered = True
                break
            if (
                other_point == destination or destination in other_point.parents
            ) and other_point in wrapper_in_container.parents:
                covered = True
                break
        if not covered:
            return True
    return False


def holder_states(
    containers: tuple[ContainerInfo, ...], wrapper: Path
) -> tuple[tuple[ContainerInfo, BoundaryState], ...]:
    """Every container holding ``wrapper``, with its boundary state.

    Unlike :func:`observe_containers`, Hub-started containers of other
    workspaces count: any container that holds the wrapper, and does
    not hide it, keeps its clones from being edited under it.
    """
    return tuple(
        (container, state_of(container.status))
        for container in containers
        if holds(container, wrapper)
    )


async def observe(
    engine: ContainerEngine,
    paths: HubPaths,
    record: WorkspaceRecord,
    layout_root: Path,
) -> Observation:
    """Observe one record with one engine listing."""
    try:
        containers = await engine.list_containers()
    except EngineUnavailable:
        return Observation(
            own=None,
            own_state=BoundaryState.UNOBSERVABLE,
            foreign=(),
            leftover=(),
            state=BoundaryState.UNOBSERVABLE,
            record_disagrees=False,
        )
    return observe_containers(containers, paths, record, layout_root)


def observe_containers(
    containers: tuple[ContainerInfo, ...],
    paths: HubPaths,
    record: WorkspaceRecord,
    layout_root: Path,
) -> Observation:
    """Observe one record from an already-taken container listing."""
    wrapper = layout_root / record.product / record.workspace
    container_record = record.container
    own: ContainerInfo | None = None
    if container_record is not None and container_record.container_id is not None:
        own = next(
            (c for c in containers if c.id == container_record.container_id), None
        )
    own_state = state_of(own.status if own is not None else None)

    project = (
        container_record.project
        if container_record is not None
        else project_name(record.product, record.workspace)
    )
    own_id = own.id if own is not None else None
    leftover = tuple(c for c in containers if c.project == project and c.id != own_id)

    hub_started: set[str] = set()
    for item in list_workspace_records(paths):
        if isinstance(item, HubRefusal):
            continue
        if item.container is not None and item.container.container_id is not None:
            hub_started.add(item.container.container_id)

    foreign = tuple(
        c
        for c in containers
        if c.id not in hub_started and c.id != own_id and holds(c, wrapper)
    )
    states = [own_state, *[state_of(c.status) for c in foreign]]
    disagrees = False
    if (
        container_record is not None
        and container_record.container_id is not None
        and own is None
    ):
        disagrees = True
    if (
        container_record is not None
        and container_record.prepare is PrepareState.PENDING
        and own is not None
        and own.status is ContainerStatus.RUNNING
    ):
        disagrees = True
    return Observation(
        own=own,
        own_state=own_state,
        foreign=foreign,
        leftover=leftover,
        state=combine_states(states),
        record_disagrees=disagrees,
    )
