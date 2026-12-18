"""Wire types of the Hub API v1.0 (JSON-RPC 2.0, camelCase keys)."""

from __future__ import annotations

import enum
import typing
from typing import Literal, NotRequired, TypedDict

from finecode_jsonrpc import JsonObject, JsonValue

if typing.TYPE_CHECKING:
    from .errors import Concerns, Refusal


class ApiVersion(TypedDict):
    major: int
    minor: int


class InstallRef(TypedDict):
    id: str
    prefix: str | None
    command: str | None
    socket: str | None


class HandshakeParams(TypedDict):
    apiVersion: ApiVersion
    client: str
    clientRelease: str


class HandshakeResult(TypedDict):
    apiVersion: ApiVersion
    release: str
    install: InstallRef


class Target(TypedDict):
    product: str | None
    workspace: str | None


class OperationScope(enum.StrEnum):
    QUERY = "query"
    WORKSPACE = "workspace"
    PRODUCT = "product"


class OperationInfo(TypedDict):
    name: str
    scope: OperationScope


class OperationList(TypedDict):
    operations: list[OperationInfo]


class CallParams(TypedDict):
    operation: str
    target: Target
    params: JsonObject
    subscribe: bool


class StartedCallResult(TypedDict):
    kind: Literal["started"]
    operationId: str


class AnsweredCallResult(TypedDict):
    kind: Literal["answered"]
    result: JsonObject


CallResult = StartedCallResult | AnsweredCallResult


class ProgressEvent(TypedDict):
    operationId: str
    seq: int
    message: str
    data: JsonObject | None


class OperationStatus(enum.StrEnum):
    RUNNING = "running"
    INTERRUPTED = "interrupted"


class OperationState(TypedDict):
    operationId: str
    operation: str
    target: Target
    install: str
    release: str
    status: OperationStatus
    startedAt: str
    lastProgress: ProgressEvent | None
    interruptedReason: str | None


class OutcomeStatus(enum.StrEnum):
    DONE = "done"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class Outcome(TypedDict):
    operationId: str
    operation: str
    target: Target
    status: OutcomeStatus
    reason: str | None
    concerns: Concerns
    result: JsonObject | None
    startedAt: str
    endedAt: str


class FinishedEvent(TypedDict):
    operationId: str
    outcome: Outcome


class ReplaceParams(TypedDict):
    release: str


class DisconnectedEvent(TypedDict):
    reason: str


class ProductView(TypedDict):
    name: str
    owner: InstallRef
    ownedHere: bool
    supportedHubVersions: NotRequired[str | None]
    otelOn: NotRequired[bool]


class CloneMigrationWire(TypedDict):
    """One clone's refused or unfinished remote migration on the wire."""

    repository: str
    state: str
    reason: str | None
    cause: str | None
    boundaryState: str | None
    container: str | None
    path: str | None


class WorkspaceViewWire(TypedDict):
    product: str
    workspace: str
    phase: str
    boundaryState: str
    container: str | None
    foreign: list[str]
    recordDisagrees: bool
    imageId: str | None
    repoDigest: str | None
    preparedUnderDefinition: str | None
    remoteMigration: NotRequired[list[CloneMigrationWire]]


class WrapperRefWire(TypedDict):
    product: str
    path: str


class MadePathViewWire(TypedDict):
    path: str
    product: str
    workspace: str
    operationId: str
    phase: str


class ServiceViewWire(TypedDict):
    product: str
    service: str
    state: str
    container: str | None
    url: NotRequired[str | None]


class Overview(TypedDict):
    install: InstallRef
    release: str
    apiVersion: ApiVersion
    products: list[ProductView]
    operations: list[OperationState]
    outcomes: list[Outcome]
    recordProblems: list[Refusal]
    workspaces: list[WorkspaceViewWire]
    unregisteredWrappers: list[WrapperRefWire]
    madePaths: list[MadePathViewWire]
    services: list[ServiceViewWire]


class Reported(TypedDict):
    reported: Literal[True]
    value: JsonValue
