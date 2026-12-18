"""The container-engine interface the Hub drives (Task 4.6)."""

from __future__ import annotations

import enum
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class ContainerStatus(enum.StrEnum):
    """Docker's ``.State.Status`` values."""

    CREATED = "created"
    RUNNING = "running"
    PAUSED = "paused"
    RESTARTING = "restarting"
    EXITED = "exited"
    DEAD = "dead"
    REMOVING = "removing"


class MountKind(enum.StrEnum):
    """The kind of one container mount."""

    BIND = "bind"
    VOLUME = "volume"
    TMPFS = "tmpfs"
    OTHER = "other"


@dataclass(frozen=True)
class MountInfo:
    """One mount of a container, as the engine reports it."""

    kind: MountKind
    source: str | None
    destination: str


@dataclass(frozen=True)
class PublishedPort:
    """One host-published port of a container."""

    private_port: int
    protocol: str
    host_ip: str
    host_port: int


@dataclass(frozen=True)
class ContainerInfo:
    """One container: identity, state, project label and mounts."""

    id: str
    name: str
    status: ContainerStatus
    project: str | None
    mounts: tuple[MountInfo, ...]
    image_id: str
    hub_labels: tuple[tuple[str, str], ...] = ()
    published: tuple[PublishedPort, ...] = ()


def label_of(container: ContainerInfo, key: str) -> str | None:
    for label_key, value in container.hub_labels:
        if label_key == key:
            return value
    return None


@dataclass(frozen=True)
class ImageInfo:
    """One pulled image."""

    reference: str
    image_id: str
    repo_digest: str | None


@dataclass(frozen=True)
class ExecResult:
    """The outcome of one exec; ``exit_status`` is None on a timeout."""

    exit_status: int | None
    timed_out: bool
    output_tail: str


@dataclass(frozen=True)
class ComposeProject:
    """A generated compose project: name, file and directory."""

    name: str
    file: Path
    directory: Path


class EngineUnavailable(Exception):
    """The engine did not answer, answered inconsistently, or is absent."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


class EngineAbsent(EngineUnavailable):
    """The engine's command-line program is not found on the server's PATH."""


class EngineCommandFailed(Exception):
    """The engine answered and refused the command."""

    def __init__(
        self, argv: tuple[str, ...], exit_status: int, output_tail: str
    ) -> None:
        super().__init__(output_tail)
        self.argv = argv
        self.exit_status = exit_status
        self.output_tail = output_tail


class ContainerEngine(Protocol):
    """Every container operation the Hub needs from an engine."""

    async def list_containers(self) -> tuple[ContainerInfo, ...]: ...

    async def inspect(self, container_id: str) -> ContainerInfo | None: ...

    async def pull(self, image: str) -> ImageInfo: ...

    async def create(self, project: ComposeProject) -> str: ...

    async def start(self, container_id: str) -> None: ...

    async def stop(self, container_id: str, grace_s: float) -> None: ...

    async def remove(self, container_id: str) -> None: ...

    async def copy_in(
        self, container_id: str, source: Path, destination: str
    ) -> None: ...

    async def remove_volume(self, name: str) -> None: ...

    async def remove_network(self, name: str) -> None: ...

    async def ensure_network(self, name: str, labels: Mapping[str, str]) -> None: ...

    async def exec(
        self,
        container_id: str,
        argv: Sequence[str],
        *,
        user: str | None,
        workdir: str,
        env: Mapping[str, str],
        bound_s: float,
    ) -> ExecResult: ...
