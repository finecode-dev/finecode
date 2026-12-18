"""Atomic shared records and the cross-process state lock."""

from __future__ import annotations

import collections.abc
import contextlib
import dataclasses
import enum
import fcntl
import itertools
import json
import os
import stat
import time
import typing
from pathlib import Path
from typing import NotRequired, TypedDict

from finecode_jsonrpc import JsonObject, JsonValue

from . import model
from .api_types import OperationStatus, OutcomeStatus, Target
from .errors import Concerns, HubRefusal, ReasonName, Refusal
from .paths import HubPaths

RECORD_FORMAT = 1
MAX_RECORD_BYTES = 8 * 1024 * 1024


class UnreadableCause(enum.StrEnum):
    """Why a record on disk could not be used."""

    DAMAGED = "damaged"
    NOT_UTF8 = "not-utf8"
    TOO_LARGE = "too-large"
    UNKNOWN_FORMAT = "unknown-format"
    NOT_REGULAR_FILE = "not-regular-file"


@dataclasses.dataclass(frozen=True)
class RecordMissing:
    """No record exists at the path."""

    path: Path


@dataclasses.dataclass(frozen=True)
class RecordLoaded:
    """The record parsed cleanly."""

    path: Path
    data: JsonObject


@dataclasses.dataclass(frozen=True)
class RecordUnreadable:
    """Something exists at the path but it cannot be used as a record."""

    path: Path
    cause: UnreadableCause
    format: JsonValue


def read_record(
    path: Path, *, max_bytes: int = MAX_RECORD_BYTES
) -> RecordMissing | RecordLoaded | RecordUnreadable:
    """Read one record, telling a missing record apart from an unreadable one."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return RecordMissing(path=path)
    except OSError:
        return RecordUnreadable(
            path=path, cause=UnreadableCause.NOT_REGULAR_FILE, format=None
        )
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return RecordUnreadable(
                path=path, cause=UnreadableCause.NOT_REGULAR_FILE, format=None
            )
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        else:
            return RecordUnreadable(
                path=path, cause=UnreadableCause.TOO_LARGE, format=None
            )
        raw = b"".join(chunks)
    finally:
        os.close(fd)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return RecordUnreadable(path=path, cause=UnreadableCause.NOT_UTF8, format=None)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return RecordUnreadable(path=path, cause=UnreadableCause.DAMAGED, format=None)
    if not isinstance(data, dict):
        return RecordUnreadable(path=path, cause=UnreadableCause.DAMAGED, format=None)
    record = typing.cast(JsonObject, data)
    version = record.get("format")
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version != RECORD_FORMAT
    ):
        return RecordUnreadable(
            path=path, cause=UnreadableCause.UNKNOWN_FORMAT, format=version
        )
    return RecordLoaded(path=path, data=record)


_tmp_counter = itertools.count()


def _sweep_stale_tmp_files(path: Path) -> None:
    parent = path.parent
    if not parent.is_dir():
        return
    for sibling in parent.glob(path.name + ".tmp.*"):
        with contextlib.suppress(OSError):
            sibling.unlink()


def write_record_atomic(path: Path, data: JsonObject) -> None:
    """Replace the record atomically; a torn write never surfaces."""
    if path.is_symlink():
        raise HubRefusal(
            ReasonName.STATE_DIR_UNSAFE,
            f"Record path is a symlink: {path}",
            path=str(path),
        )
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    _sweep_stale_tmp_files(path)
    tmp_name = f"{path.name}.tmp.{os.getpid()}.{next(_tmp_counter)}"
    tmp_path = parent / tmp_name
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            _ = handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    with contextlib.suppress(OSError):
        dir_fd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


class _Hold:
    """The live hold of a :class:`StateLock`."""

    def __init__(self, lock_path: Path, timeout_s: float) -> None:
        self._lock_path = lock_path
        self._timeout_s = timeout_s
        self._fd: int | None = None

    def __enter__(self) -> None:
        fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + self._timeout_s
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise HubRefusal(
                            ReasonName.RECORD_LOCK_TIMEOUT,
                            f"Timed out waiting for the state lock: {self._lock_path}",
                            path=str(self._lock_path),
                        ) from None
                    time.sleep(0.01)
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        assert self._fd is not None
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None


class StateLock:
    """An exclusive flock on the shared lock file, serialising record writes."""

    def __init__(self, paths: HubPaths) -> None:
        self._paths = paths

    def hold(self, timeout_s: float = 10.0) -> _Hold:
        """Hold the lock, refusing with `record-lock-timeout` when it takes too long."""
        return _Hold(self._paths.lock_path, timeout_s)


class InstallRecord(TypedDict):
    prefix: str
    command: str
    socket: str
    release: str


class ProductRecord(TypedDict):
    owner: str
    supported_hub_versions: str | None
    otel_on: NotRequired[bool]


class RegistryRecord(TypedDict):
    format: int
    installs: dict[str, InstallRecord]
    products: dict[str, ProductRecord]


class IfServerDies(enum.StrEnum):
    INTERRUPTED = "interrupted"
    DISCARDED = "discarded"


class EntryScope(enum.StrEnum):
    WORKSPACE = "workspace"
    PRODUCT = "product"


class OperationEntryRecord(TypedDict):
    id: str
    operation: str
    scope: EntryScope
    product: str
    workspace: str | None
    install: str
    release: str
    server_pid: int
    server_started: float
    started_at: str
    excludes_workspaces: bool
    if_server_dies: IfServerDies
    status: OperationStatus
    interrupted_reason: str | None


class OutcomeRecord(TypedDict):
    operation_id: str
    operation: str
    target: Target
    status: OutcomeStatus
    reason: str | None
    concerns: Concerns
    result: JsonObject | None
    started_at: str
    ended_at: str


class OperationsRecord(TypedDict):
    format: int
    entries: list[OperationEntryRecord]
    outcomes: dict[str, OutcomeRecord]


class StartFailureRecord(TypedDict):
    format: int
    refusal: Refusal


class RecordDamaged(Exception):
    """A shared record holds a wrong-typed value where this release writes."""

    def __init__(self, format: JsonValue) -> None:
        super().__init__("Record field has the wrong type")
        self.format = format


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_float(value: object) -> bool:
    return (isinstance(value, float) or _is_int(value)) and not isinstance(value, bool)


@dataclasses.dataclass(frozen=True)
class InstallEntry:
    prefix: str
    command: str
    socket: str
    release: str
    extra: JsonObject


@dataclasses.dataclass(frozen=True)
class ProductEntry:
    owner: str
    supported_hub_versions: str | None
    otel_on: bool
    extra: JsonObject


@dataclasses.dataclass
class Registry:
    installs: dict[str, InstallEntry]
    products: dict[str, ProductEntry]
    extra: JsonObject


@dataclasses.dataclass(frozen=True)
class OperationEntry:
    id: str
    operation: str
    scope: EntryScope
    product: str
    workspace: str | None
    install: str
    release: str
    server_pid: int
    server_started: float
    started_at: str
    excludes_workspaces: bool
    if_server_dies: IfServerDies
    status: OperationStatus
    interrupted_reason: str | None
    extra: JsonObject


@dataclasses.dataclass(frozen=True)
class ForeignEntry:
    raw: JsonObject
    id: str | None
    operation: str | None
    scope: str | None
    product: str | None
    workspace: str | None
    install: str | None
    release: str | None
    server_pid: int | None
    server_started: float | None
    started_at: str | None
    excludes_workspaces: bool | None
    interrupted_reason: str | None


@dataclasses.dataclass(frozen=True)
class RecordedOutcome:
    operation_id: str
    operation: str
    target: model.Target
    status: OutcomeStatus
    reason: str | None
    concerns: Concerns
    result: JsonObject | None
    started_at: str
    ended_at: str
    extra: JsonObject


@dataclasses.dataclass(frozen=True)
class ForeignOutcome:
    raw: JsonObject
    operation_id: str | None


@dataclasses.dataclass
class Operations:
    entries: list[OperationEntry | ForeignEntry]
    outcomes: dict[str, RecordedOutcome | ForeignOutcome]
    extra: JsonObject


def _split_extra(
    data: dict[str, typing.Any], known: collections.abc.Set[str]
) -> JsonObject:
    return typing.cast(
        JsonObject, {key: value for key, value in data.items() if key not in known}
    )


_INSTALL_KEYS = frozenset({"prefix", "command", "socket", "release"})
_PRODUCT_KEYS = frozenset({"owner", "supported_hub_versions", "otel_on"})
_ENTRY_KEYS = frozenset(
    {
        "id",
        "operation",
        "scope",
        "product",
        "workspace",
        "install",
        "release",
        "server_pid",
        "server_started",
        "started_at",
        "excludes_workspaces",
        "if_server_dies",
        "status",
        "interrupted_reason",
    }
)
_OUTCOME_KEYS = frozenset(
    {
        "operation_id",
        "operation",
        "target",
        "status",
        "reason",
        "concerns",
        "result",
        "started_at",
        "ended_at",
    }
)


def _parse_install_entry(data: object) -> InstallEntry:
    if not isinstance(data, dict):
        raise RecordDamaged(None)
    for key in ("prefix", "command", "socket", "release"):
        if key not in data or not isinstance(data[key], str):
            raise RecordDamaged(None)
    return InstallEntry(
        prefix=typing.cast(str, data["prefix"]),
        command=typing.cast(str, data["command"]),
        socket=typing.cast(str, data["socket"]),
        release=typing.cast(str, data["release"]),
        extra=_split_extra(data, _INSTALL_KEYS),
    )


def _parse_product_entry(data: object) -> ProductEntry:
    if not isinstance(data, dict):
        raise RecordDamaged(None)
    if "owner" not in data or not isinstance(data["owner"], str):
        raise RecordDamaged(None)
    supported: str | None = None
    if "supported_hub_versions" in data:
        raw_supported = data["supported_hub_versions"]
        if raw_supported is not None and not isinstance(raw_supported, str):
            raise RecordDamaged(None)
        supported = raw_supported
    otel_on = False
    if "otel_on" in data:
        raw_otel_on = data["otel_on"]
        if not isinstance(raw_otel_on, bool):
            raise RecordDamaged(None)
        otel_on = raw_otel_on
    return ProductEntry(
        owner=data["owner"],
        supported_hub_versions=supported,
        otel_on=otel_on,
        extra=_split_extra(data, _PRODUCT_KEYS),
    )


def parse_registry(raw: JsonObject) -> Registry:
    """Parse a registry document, keeping every part this release ignores."""
    format_value = raw.get("format")
    installs_raw = raw.get("installs", {})
    products_raw = raw.get("products", {})
    if not isinstance(installs_raw, dict) or not isinstance(products_raw, dict):
        raise RecordDamaged(format_value)
    try:
        installs = {
            key: _parse_install_entry(value) for key, value in installs_raw.items()
        }
        products = {
            key: _parse_product_entry(value) for key, value in products_raw.items()
        }
    except RecordDamaged as exc:
        exc.format = format_value
        raise
    extra = _split_extra(
        typing.cast(dict[str, typing.Any], raw),
        frozenset({"format", "installs", "products"}),
    )
    return Registry(installs=installs, products=products, extra=extra)


def _foreign_views(raw: JsonObject) -> ForeignEntry:
    def _str_or_none(value: object) -> str | None:
        return value if isinstance(value, str) else None

    def _int_or_none(value: object) -> int | None:
        return typing.cast(int | None, value) if _is_int(value) else None

    def _float_or_none(value: object) -> float | None:
        return typing.cast(float | None, value) if _is_float(value) else None

    excludes = raw.get("excludes_workspaces")
    return ForeignEntry(
        raw=raw,
        id=_str_or_none(raw.get("id")),
        operation=_str_or_none(raw.get("operation")),
        scope=_str_or_none(raw.get("scope")),
        product=_str_or_none(raw.get("product")),
        workspace=_str_or_none(raw.get("workspace")),
        install=_str_or_none(raw.get("install")),
        release=_str_or_none(raw.get("release")),
        server_pid=_int_or_none(raw.get("server_pid")),
        server_started=_float_or_none(raw.get("server_started")),
        started_at=_str_or_none(raw.get("started_at")),
        excludes_workspaces=excludes if isinstance(excludes, bool) else None,
        interrupted_reason=_str_or_none(raw.get("interrupted_reason")),
    )


def _parse_operation_entry(data: JsonObject) -> OperationEntry:
    for key in _ENTRY_KEYS:
        if key not in data:
            raise RecordDamaged(None)
    id_value = data.get("id")
    operation = data.get("operation")
    scope_raw = data.get("scope")
    product = data.get("product")
    workspace = data.get("workspace")
    install = data.get("install")
    release = data.get("release")
    server_pid = data.get("server_pid")
    server_started = data.get("server_started")
    started_at = data.get("started_at")
    excludes = data.get("excludes_workspaces")
    dies_raw = data.get("if_server_dies")
    status_raw = data.get("status")
    interrupted = data.get("interrupted_reason")
    if not isinstance(id_value, str):
        raise RecordDamaged(None)
    if not isinstance(operation, str):
        raise RecordDamaged(None)
    try:
        scope = EntryScope(scope_raw) if isinstance(scope_raw, str) else None
    except ValueError:
        scope = None
    if scope is None:
        raise RecordDamaged(None)
    if not isinstance(product, str):
        raise RecordDamaged(None)
    if workspace is not None and not isinstance(workspace, str):
        raise RecordDamaged(None)
    if not isinstance(install, str):
        raise RecordDamaged(None)
    if not isinstance(release, str):
        raise RecordDamaged(None)
    if not _is_int(server_pid):
        raise RecordDamaged(None)
    if not _is_float(server_started):
        raise RecordDamaged(None)
    if not isinstance(started_at, str):
        raise RecordDamaged(None)
    if not isinstance(excludes, bool):
        raise RecordDamaged(None)
    try:
        dies = IfServerDies(dies_raw) if isinstance(dies_raw, str) else None
    except ValueError:
        dies = None
    if dies is None:
        raise RecordDamaged(None)
    try:
        status = OperationStatus(status_raw) if isinstance(status_raw, str) else None
    except ValueError:
        status = None
    if status is None:
        raise RecordDamaged(None)
    if interrupted is not None and not isinstance(interrupted, str):
        raise RecordDamaged(None)
    return OperationEntry(
        id=id_value,
        operation=operation,
        scope=scope,
        product=product,
        workspace=workspace,
        install=install,
        release=release,
        server_pid=typing.cast(int, server_pid),
        server_started=typing.cast(float, server_started),
        started_at=started_at,
        excludes_workspaces=excludes,
        if_server_dies=dies,
        status=status,
        interrupted_reason=interrupted,
        extra=_split_extra(typing.cast(dict[str, typing.Any], data), _ENTRY_KEYS),
    )


def _parse_concerns_value(data: object) -> Concerns:
    if not isinstance(data, dict):
        raise RecordDamaged(None)
    parsed = HubRefusal.from_wire(
        typing.cast(
            JsonValue,
            {
                "reason": "record-unreadable",
                "message": "m",
                "concerns": data,
            },
        )
    )
    if parsed is None:
        raise RecordDamaged(None)
    return parsed.concerns


def _parse_recorded_outcome(data: JsonObject) -> RecordedOutcome:
    for key in _OUTCOME_KEYS:
        if key not in data:
            raise RecordDamaged(None)
    operation_id = data.get("operation_id")
    operation = data.get("operation")
    target_raw = data.get("target")
    status_raw = data.get("status")
    reason = data.get("reason")
    concerns_raw = data.get("concerns")
    result = data.get("result")
    started_at = data.get("started_at")
    ended_at = data.get("ended_at")
    if not isinstance(operation_id, str) or not isinstance(operation, str):
        raise RecordDamaged(None)
    if not isinstance(target_raw, dict):
        raise RecordDamaged(None)
    target_dict = typing.cast(dict[str, typing.Any], target_raw)
    if "product" not in target_dict or "workspace" not in target_dict:
        raise RecordDamaged(None)
    product = target_dict.get("product")
    workspace = target_dict.get("workspace")
    if product is not None and not isinstance(product, str):
        raise RecordDamaged(None)
    if workspace is not None and not isinstance(workspace, str):
        raise RecordDamaged(None)
    try:
        status = OutcomeStatus(status_raw) if isinstance(status_raw, str) else None
    except ValueError:
        status = None
    if status is None:
        raise RecordDamaged(None)
    if reason is not None and not isinstance(reason, str):
        raise RecordDamaged(None)
    if not isinstance(concerns_raw, dict):
        raise RecordDamaged(None)
    if result is not None and not isinstance(result, dict):
        raise RecordDamaged(None)
    if not isinstance(started_at, str) or not isinstance(ended_at, str):
        raise RecordDamaged(None)
    return RecordedOutcome(
        operation_id=operation_id,
        operation=operation,
        target=model.Target(
            product=product,
            workspace=workspace,
        ),
        status=status,
        reason=reason,
        concerns=_parse_concerns_value(concerns_raw),
        result=result,
        started_at=started_at,
        ended_at=ended_at,
        extra=_split_extra(typing.cast(dict[str, typing.Any], data), _OUTCOME_KEYS),
    )


def parse_operations(raw: JsonObject) -> Operations:
    """Parse an operations document, keeping foreign elements verbatim."""
    format_value = raw.get("format")
    entries_raw = raw.get("entries", [])
    outcomes_raw = raw.get("outcomes", {})
    if not isinstance(entries_raw, list) or not isinstance(outcomes_raw, dict):
        raise RecordDamaged(format_value)
    for entry in entries_raw:
        if not isinstance(entry, dict):
            raise RecordDamaged(format_value)
    for outcome in outcomes_raw.values():
        if not isinstance(outcome, dict):
            raise RecordDamaged(format_value)
    entries: list[OperationEntry | ForeignEntry] = []
    for item in entries_raw:
        record = typing.cast(JsonObject, item)
        try:
            entries.append(_parse_operation_entry(record))
        except RecordDamaged:
            entries.append(_foreign_views(record))
    outcomes: dict[str, RecordedOutcome | ForeignOutcome] = {}
    for key, item in outcomes_raw.items():
        record = typing.cast(JsonObject, item)
        try:
            outcomes[key] = _parse_recorded_outcome(record)
        except RecordDamaged:
            operation_id = record.get("operation_id")
            outcomes[key] = ForeignOutcome(
                raw=record,
                operation_id=operation_id if isinstance(operation_id, str) else None,
            )
    extra = _split_extra(
        typing.cast(dict[str, typing.Any], raw),
        frozenset({"format", "entries", "outcomes"}),
    )
    return Operations(entries=entries, outcomes=outcomes, extra=extra)


def registry_to_json(registry: Registry) -> JsonObject:
    """Serialize a registry, writing back every part this release ignores."""
    installs: dict[str, JsonObject] = {}
    for key, entry in registry.installs.items():
        installs[key] = {
            "prefix": entry.prefix,
            "command": entry.command,
            "socket": entry.socket,
            "release": entry.release,
            **entry.extra,
        }
    products: dict[str, JsonObject] = {}
    for key, entry in registry.products.items():
        document: dict[str, typing.Any] = {
            "owner": entry.owner,
            **entry.extra,
        }
        if entry.supported_hub_versions is not None:
            document["supported_hub_versions"] = entry.supported_hub_versions
        if entry.otel_on:
            document["otel_on"] = True
        products[key] = typing.cast(JsonObject, document)
    return typing.cast(
        JsonObject,
        {
            "format": RECORD_FORMAT,
            "installs": installs,
            "products": products,
            **registry.extra,
        },
    )


def operations_to_json(operations: Operations) -> JsonObject:
    """Serialize operations, writing back foreign elements unchanged."""
    entries: list[JsonObject] = []
    for entry in operations.entries:
        if isinstance(entry, ForeignEntry):
            entries.append(entry.raw)
            continue
        entries.append(
            {
                "id": entry.id,
                "operation": entry.operation,
                "scope": entry.scope.value,
                "product": entry.product,
                "workspace": entry.workspace,
                "install": entry.install,
                "release": entry.release,
                "server_pid": entry.server_pid,
                "server_started": entry.server_started,
                "started_at": entry.started_at,
                "excludes_workspaces": entry.excludes_workspaces,
                "if_server_dies": entry.if_server_dies.value,
                "status": entry.status.value,
                "interrupted_reason": entry.interrupted_reason,
                **entry.extra,
            }
        )
    outcomes: dict[str, JsonObject] = {}
    for key, outcome in operations.outcomes.items():
        if isinstance(outcome, ForeignOutcome):
            outcomes[key] = outcome.raw
            continue
        outcomes[key] = typing.cast(
            JsonObject,
            {
                "operation_id": outcome.operation_id,
                "operation": outcome.operation,
                "target": {
                    "product": outcome.target.product,
                    "workspace": outcome.target.workspace,
                },
                "status": outcome.status.value,
                "reason": outcome.reason,
                "concerns": outcome.concerns,
                "result": outcome.result,
                "started_at": outcome.started_at,
                "ended_at": outcome.ended_at,
                **outcome.extra,
            },
        )
    return typing.cast(
        JsonObject,
        {
            "format": RECORD_FORMAT,
            "entries": entries,
            "outcomes": outcomes,
            **operations.extra,
        },
    )


def _refusal_for_path(path: Path, cause: str, format_value: JsonValue) -> HubRefusal:
    return HubRefusal(
        ReasonName.RECORD_UNREADABLE,
        f"Shared record is unreadable: {path}",
        path=str(path),
        cause=cause,
        format=format_value,
    )


def read_registry(path: Path) -> Registry:
    """Read the registry as parsed values; missing reads as empty."""
    result = read_record(path)
    if isinstance(result, RecordMissing):
        return Registry(installs={}, products={}, extra={})
    if isinstance(result, RecordUnreadable):
        raise _refusal_for_path(path, result.cause.value, result.format)
    try:
        return parse_registry(result.data)
    except RecordDamaged as exc:
        raise _refusal_for_path(
            path, UnreadableCause.DAMAGED.value, exc.format
        ) from exc


def read_operations(path: Path) -> Operations:
    """Read the operations record as parsed values; missing reads as empty."""
    result = read_record(path)
    if isinstance(result, RecordMissing):
        return Operations(entries=[], outcomes={}, extra={})
    if isinstance(result, RecordUnreadable):
        raise _refusal_for_path(path, result.cause.value, result.format)
    try:
        return parse_operations(result.data)
    except RecordDamaged as exc:
        raise _refusal_for_path(
            path, UnreadableCause.DAMAGED.value, exc.format
        ) from exc


def update_registry(
    path: Path, change: collections.abc.Callable[[Registry], typing.Any]
) -> typing.Any:
    """Read, change and rewrite the registry; the caller holds the state lock."""
    registry = read_registry(path)
    result = change(registry)
    write_record_atomic(path, registry_to_json(registry))
    return result


def update_operations(
    path: Path, change: collections.abc.Callable[[Operations], typing.Any]
) -> typing.Any:
    """Read, change and rewrite the operations record; the caller holds the lock."""
    operations = read_operations(path)
    result = change(operations)
    write_record_atomic(path, operations_to_json(operations))
    return result


def start_failure_to_json(refusal: HubRefusal) -> JsonObject:
    """The start-failure document for a refusal."""
    return typing.cast(
        JsonObject, {"format": RECORD_FORMAT, "refusal": refusal.to_wire()}
    )
