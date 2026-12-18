"""In-process Hub values: frozen dataclasses parsed from wire JSON."""

from __future__ import annotations

import dataclasses

from finecode_jsonrpc import JsonObject

from .api_types import OperationScope, OperationStatus, OutcomeStatus
from .errors import Concerns, HubRefusal


@dataclasses.dataclass(frozen=True)
class ApiVersion:
    major: int
    minor: int


API_VERSION = ApiVersion(1, 0)


@dataclasses.dataclass(frozen=True)
class Target:
    product: str | None
    workspace: str | None


@dataclasses.dataclass(frozen=True)
class InstallRef:
    id: str
    prefix: str | None
    command: str | None
    socket: str | None


@dataclasses.dataclass(frozen=True)
class Handshake:
    api_version: ApiVersion
    client: str
    client_release: str


@dataclasses.dataclass(frozen=True)
class HandshakeReply:
    api_version: ApiVersion
    release: str
    install: InstallRef


@dataclasses.dataclass(frozen=True)
class OperationInfo:
    name: str
    scope: OperationScope


@dataclasses.dataclass(frozen=True)
class CallRequest:
    operation: str
    target: JsonObject
    params: JsonObject
    subscribe: bool


@dataclasses.dataclass(frozen=True)
class Started:
    operation_id: str


@dataclasses.dataclass(frozen=True)
class Answered:
    result: JsonObject


CallResult = Started | Answered


@dataclasses.dataclass(frozen=True)
class ProgressEvent:
    operation_id: str
    seq: int
    message: str
    data: JsonObject | None


@dataclasses.dataclass(frozen=True)
class OperationState:
    operation_id: str
    operation: str
    target: Target
    install: str
    release: str
    status: OperationStatus
    started_at: str
    last_progress: ProgressEvent | None
    interrupted_reason: str | None


@dataclasses.dataclass(frozen=True)
class Outcome:
    operation_id: str
    operation: str
    target: Target
    status: OutcomeStatus
    reason: str | None
    concerns: Concerns
    result: JsonObject | None
    started_at: str
    ended_at: str


@dataclasses.dataclass(frozen=True)
class FinishedEvent:
    operation_id: str
    outcome: Outcome


@dataclasses.dataclass(frozen=True)
class ProductView:
    name: str
    owner: InstallRef
    owned_here: bool
    supported_hub_versions: str | None
    otel_on: bool = False


@dataclasses.dataclass(frozen=True)
class CloneMigrationView:
    """One clone's refused or unfinished remote migration, as shown."""

    repository: str
    state: str
    reason: str | None
    cause: str | None
    boundary_state: str | None
    container: str | None
    path: str | None


@dataclasses.dataclass(frozen=True)
class WorkspaceView:
    """One workspace boundary as the overview shows it."""

    product: str
    workspace: str
    phase: str
    boundary_state: str
    container: str | None
    foreign: tuple[str, ...]
    record_disagrees: bool
    image_id: str | None
    repo_digest: str | None
    prepared_under_definition: str | None
    remote_migration: tuple[CloneMigrationView, ...] = ()


@dataclasses.dataclass(frozen=True)
class WrapperRef:
    """A real directory under a product with no workspace record."""

    product: str
    path: str


@dataclasses.dataclass(frozen=True)
class MadePathView:
    """One Hub-made path listed by a window entry."""

    path: str
    product: str
    workspace: str
    operation_id: str
    phase: str


@dataclasses.dataclass(frozen=True)
class ServiceView:
    """One product service as the overview shows it."""

    product: str
    service: str
    state: str
    container: str | None
    url: str | None = None


@dataclasses.dataclass(frozen=True)
class Overview:
    install: InstallRef
    release: str
    api_version: ApiVersion
    products: tuple[ProductView, ...]
    operations: tuple[OperationState, ...]
    outcomes: tuple[Outcome, ...]
    record_problems: tuple[HubRefusal, ...]
    workspaces: tuple[WorkspaceView, ...] = ()
    unregistered_wrappers: tuple[WrapperRef, ...] = ()
    made_paths: tuple[MadePathView, ...] = ()
    services: tuple[ServiceView, ...] = ()
