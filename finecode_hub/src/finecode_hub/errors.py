"""Stable refusal reasons and the refusal record (Part 1 members)."""

from __future__ import annotations

import enum
import typing
from typing import TypedDict

from finecode_jsonrpc import JsonValue

if typing.TYPE_CHECKING:
    from .api_types import ApiVersion, InstallRef


class ReasonName(enum.StrEnum):
    """Wire names of every refusal this release can report."""

    INCOMPATIBLE_API_VERSION = "incompatible-api-version"
    HANDSHAKE_REQUIRED = "handshake-required"
    UNKNOWN_OPERATION = "unknown-operation"
    UNKNOWN_PRODUCT = "unknown-product"
    INVALID_TARGET = "invalid-target"
    NOT_OWNER = "not-owner"
    HUB_VERSION_UNSUPPORTED = "hub-version-unsupported"
    OPERATION_RUNNING = "operation-running"
    OPERATION_INTERRUPTED = "operation-interrupted"
    NOT_CANCELLABLE = "not-cancellable"
    UNKNOWN_OPERATION_ID = "unknown-operation-id"
    SERVER_REPLACED = "server-replaced"
    CLIENT_TOO_SLOW = "client-too-slow"
    REQUEST_TOO_LARGE = "request-too-large"
    INVALID_REQUEST = "invalid-request"
    SERVER_START_FAILED = "server-start-failed"
    SERVER_RELEASE_MISMATCH = "server-release-mismatch"
    RECORD_UNREADABLE = "record-unreadable"
    RECORD_LOCK_TIMEOUT = "record-lock-timeout"
    STATE_DIR_UNSAFE = "state-dir-unsafe"
    SOCKET_PATH_TOO_LONG = "socket-path-too-long"
    CONFIG_UNSUPPORTED = "config-unsupported"
    OPERATION_TIMED_OUT = "operation-timed-out"
    OPERATION_CANCELLED = "operation-cancelled"
    OPERATION_FAILED = "operation-failed"
    DEFINITION_INVALID = "definition-invalid"
    DEFINITION_FORMAT_UNSUPPORTED = "definition-format-unsupported"
    URL_REFUSED = "url-refused"
    LAYOUT_ROOT_UNSAFE = "layout-root-unsafe"
    LAYOUT_ROOT_MISMATCH = "layout-root-mismatch"
    STORE_CONFLICT = "store-conflict"
    STAGING_CONFLICT = "staging-conflict"
    FETCH_FAILED = "fetch-failed"
    PROPOSAL_STALE = "proposal-stale"
    CREDENTIAL_REFUSED = "credential-refused"
    ALREADY_REGISTERED = "already-registered"


class Concerns(TypedDict, total=False):
    """Named values a refusal carries so the caller can act on it."""

    operation: str
    operationId: str
    product: str
    workspace: str
    install: InstallRef
    path: str
    key: str
    url: str
    repository: str
    layoutRoot: str
    otherPath: str
    release: str
    range: str | None
    supportedFormat: int
    format: JsonValue
    cause: str
    limit: int
    serverApiVersion: ApiVersion
    clientApiVersion: ApiVersion
    serverRelease: str
    clientRelease: str


class Refusal(TypedDict):
    """The JSON-RPC error data of a refused call."""

    reason: str
    message: str
    concerns: Concerns


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_api_version(value: object) -> ApiVersion | None:
    if not isinstance(value, dict):
        return None
    major = value.get("major")
    minor = value.get("minor")
    if not _is_int(major) or not _is_int(minor):
        return None
    return {"major": major, "minor": minor}  # type: ignore[typeddict-item]


def _check_install_ref(value: object) -> InstallRef | None:
    if not isinstance(value, dict):
        return None
    ident = value.get("id")
    prefix = value.get("prefix")
    command = value.get("command")
    socket = value.get("socket")
    if not isinstance(ident, str):
        return None
    if prefix is not None and not isinstance(prefix, str):
        return None
    if command is not None and not isinstance(command, str):
        return None
    if socket is not None and not isinstance(socket, str):
        return None
    return {"id": ident, "prefix": prefix, "command": command, "socket": socket}


def _check_concerns(raw: dict[str, JsonValue]) -> Concerns:
    """Keep the concerns this release knows, each only when it has its type."""
    concerns: Concerns = {}
    if isinstance(value := raw.get("operation"), str):
        concerns["operation"] = value
    if isinstance(value := raw.get("operationId"), str):
        concerns["operationId"] = value
    if isinstance(value := raw.get("product"), str):
        concerns["product"] = value
    if isinstance(value := raw.get("workspace"), str):
        concerns["workspace"] = value
    if isinstance(value := raw.get("path"), str):
        concerns["path"] = value
    if isinstance(value := raw.get("key"), str):
        concerns["key"] = value
    if isinstance(value := raw.get("url"), str):
        concerns["url"] = value
    if isinstance(value := raw.get("repository"), str):
        concerns["repository"] = value
    if isinstance(value := raw.get("layoutRoot"), str):
        concerns["layoutRoot"] = value
    if isinstance(value := raw.get("otherPath"), str):
        concerns["otherPath"] = value
    if isinstance(value := raw.get("release"), str):
        concerns["release"] = value
    if isinstance(value := raw.get("cause"), str):
        concerns["cause"] = value
    if isinstance(value := raw.get("serverRelease"), str):
        concerns["serverRelease"] = value
    if isinstance(value := raw.get("clientRelease"), str):
        concerns["clientRelease"] = value
    if "range" in raw:
        range_value = raw["range"]
        if range_value is None or isinstance(range_value, str):
            concerns["range"] = range_value
    limit = raw.get("limit")
    if isinstance(limit, int) and not isinstance(limit, bool):
        concerns["limit"] = limit
    supported = raw.get("supportedFormat")
    if isinstance(supported, int) and not isinstance(supported, bool):
        concerns["supportedFormat"] = supported
    if "format" in raw:
        concerns["format"] = raw["format"]
    if (version := _check_api_version(raw.get("serverApiVersion"))) is not None:
        concerns["serverApiVersion"] = version
    if (version := _check_api_version(raw.get("clientApiVersion"))) is not None:
        concerns["clientApiVersion"] = version
    if (install := _check_install_ref(raw.get("install"))) is not None:
        concerns["install"] = install
    return concerns


class HubRefusal(Exception):
    """A refused Hub call, carrying typed reason, message and concerns."""

    def __init__(
        self, reason: ReasonName, message: str, **concerns: typing.Unpack[Concerns]
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.concerns: Concerns = concerns

    def to_wire(self) -> Refusal:
        """The JSON form of this refusal, as carried in a JSON-RPC error."""
        return {
            "reason": self.reason.value,
            "message": self.message,
            "concerns": self.concerns,
        }

    @classmethod
    def from_wire(cls, data: JsonValue) -> HubRefusal | None:
        """Parse a refusal received from a peer; None when it is not one."""
        if not isinstance(data, dict):
            return None
        reason = data.get("reason")
        message = data.get("message")
        if not isinstance(reason, str) or not isinstance(message, str):
            return None
        try:
            name = ReasonName(reason)
        except ValueError:
            return None
        raw_concerns = data.get("concerns")
        if not isinstance(raw_concerns, dict):
            return cls(name, message)
        return cls(name, message, **_check_concerns(raw_concerns))
