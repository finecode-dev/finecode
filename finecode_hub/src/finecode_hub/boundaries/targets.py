"""Hidden-path windows: the made-paths record and its exclusion (Task 4.7b)."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime
import enum
import fcntl
import os
import stat
import typing
import uuid
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NotRequired, TypedDict

from finecode_jsonrpc import JsonObject, JsonValue

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.paths import HubPaths
from finecode_hub.records import (
    RecordLoaded,
    RecordMissing,
    UnreadableCause,
    read_record,
    write_record_atomic,
)

from .definition import (
    MOUNT_CHECK_ARGV,
    MOUNT_CHECK_BOUND_S,
    ContractCondition,
    check_mounts,
)
from .engine import (
    ContainerEngine,
    ContainerInfo,
    ContainerStatus,
    EngineCommandFailed,
    EngineUnavailable,
    ExecResult,
)

MADE_PATHS_FORMAT: Final = 1


class WindowPhase(enum.StrEnum):
    """How far a window got: paths recorded, or the engine start called."""

    MADE = "made"
    STARTING = "starting"


class MadePathJson(TypedDict):
    path: str
    device: NotRequired[int]
    inode: NotRequired[int]


class WindowEntryJson(TypedDict):
    id: str
    install: str
    operationId: str
    product: str
    workspace: str
    containerId: str
    phase: str
    paths: list[MadePathJson]
    recordedAt: str


class MadePathsJson(TypedDict):
    format: int
    windows: list[JsonObject]


@dataclass(frozen=True)
class MadePath:
    """One path a window made, with the directory's identity when known."""

    path: Path
    identity: tuple[int, int] | None


@dataclass(frozen=True)
class WindowEntry:
    """One window listed in the made-paths record."""

    id: str
    install: str
    operation_id: str
    product: str
    workspace: str
    container_id: str
    phase: WindowPhase
    paths: tuple[MadePath, ...]
    recorded_at: str
    extra: Mapping[str, JsonValue]


@dataclass(frozen=True)
class ForeignWindow:
    """An entry this release cannot parse; kept, never cleaned."""

    raw: JsonObject
    paths: tuple[Path, ...]


@dataclass(frozen=True)
class MadePaths:
    """The made-paths record: parsed windows, foreign windows, extra keys."""

    format: int
    windows: tuple[WindowEntry, ...]
    foreign: tuple[ForeignWindow, ...]
    extra: Mapping[str, JsonValue]


@dataclass(frozen=True)
class WindowRequest:
    """One engine start to run inside a window."""

    operation_id: str
    product: str
    workspace: str
    container_id: str
    user: str | None
    layout_root: Path
    wrapper: Path
    hidden: tuple[Path, ...]


@dataclass(frozen=True)
class WindowReport:
    """What a settled window made, removed, left and kept listed."""

    made: tuple[Path, ...]
    removed: tuple[Path, ...]
    left: tuple[Path, ...]
    kept_listed: tuple[Path, ...]
    cleaned: tuple[Path, ...]


@dataclass
class WindowHold:
    """What the dead-window cleanup removed when the exclusion was taken."""

    cleaned: tuple[Path, ...]


def _unreadable(paths: HubPaths, cause: object, record_format: JsonValue) -> HubRefusal:
    return HubRefusal(
        ReasonName.RECORD_UNREADABLE,
        f"Made-paths record is unreadable: {paths.made_paths_path}",
        path=str(paths.made_paths_path),
        cause=str(cause),
        format=record_format,
    )


def _parse_entry(raw: object) -> WindowEntry | ForeignWindow:
    readable_paths: list[Path] = []
    if isinstance(raw, dict):
        raw_paths = raw.get("paths")
        if isinstance(raw_paths, list):
            readable_paths.extend(
                Path(item["path"])
                for item in raw_paths
                if isinstance(item, dict) and isinstance(item.get("path"), str)
            )
    required = (
        "id",
        "install",
        "operationId",
        "product",
        "workspace",
        "containerId",
        "phase",
        "recordedAt",
    )
    if not isinstance(raw, dict) or any(
        not isinstance(raw.get(key), str) for key in required
    ):
        return ForeignWindow(
            raw=dict(raw)
            if isinstance(raw, dict)
            else typing.cast(JsonObject, {"entry": raw}),
            paths=tuple(readable_paths),
        )
    try:
        phase = WindowPhase(str(raw["phase"]))
    except ValueError:
        return ForeignWindow(raw=dict(raw), paths=tuple(readable_paths))
    raw_paths = raw.get("paths")
    if not isinstance(raw_paths, list):
        return ForeignWindow(raw=dict(raw), paths=tuple(readable_paths))
    made_paths: list[MadePath] = []
    for item in raw_paths:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            return ForeignWindow(raw=dict(raw), paths=tuple(readable_paths))
        device = item.get("device")
        inode = item.get("inode")
        identity: tuple[int, int] | None = None
        if (
            isinstance(device, int)
            and not isinstance(device, bool)
            and isinstance(inode, int)
            and not isinstance(inode, bool)
        ):
            identity = (device, inode)
        made_paths.append(MadePath(path=Path(item["path"]), identity=identity))
    extra = {
        key: value for key, value in raw.items() if key not in (*required, "paths")
    }
    return WindowEntry(
        id=str(raw["id"]),
        install=str(raw["install"]),
        operation_id=str(raw["operationId"]),
        product=str(raw["product"]),
        workspace=str(raw["workspace"]),
        container_id=str(raw["containerId"]),
        phase=phase,
        paths=tuple(made_paths),
        recorded_at=str(raw["recordedAt"]),
        extra=extra,
    )


def read_made_paths(paths: HubPaths) -> MadePaths:
    """Read the made-paths record; a missing file is the empty record."""
    match read_record(paths.made_paths_path):
        case RecordMissing():
            return MadePaths(format=MADE_PATHS_FORMAT, windows=(), foreign=(), extra={})
        case RecordLoaded(data=record):
            windows_raw = record.get("windows")
            if not isinstance(windows_raw, list):
                raise _unreadable(paths, UnreadableCause.DAMAGED, record.get("format"))
            windows: list[WindowEntry] = []
            foreign: list[ForeignWindow] = []
            for raw in windows_raw:
                parsed = _parse_entry(raw)
                if isinstance(parsed, WindowEntry):
                    windows.append(parsed)
                else:
                    foreign.append(parsed)
            extra = {
                key: value
                for key, value in record.items()
                if key not in ("format", "windows")
            }
            return MadePaths(
                format=MADE_PATHS_FORMAT,
                windows=tuple(windows),
                foreign=tuple(foreign),
                extra=extra,
            )
        case unreadable:
            raise _unreadable(paths, unreadable.cause, unreadable.format)


def _is_empty_real_dir(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    try:
        with os.scandir(path) as entries:
            return next(entries, None) is None
    except OSError:
        return False


def listed_empty_paths(paths: HubPaths) -> frozenset[Path]:
    """Every listed path that is now an empty real directory."""
    record = read_made_paths(paths)
    listed: list[Path] = []
    for entry in record.windows:
        listed.extend(made.path for made in entry.paths)
    for entry in record.foreign:
        listed.extend(entry.paths)
    return frozenset(path for path in listed if _is_empty_real_dir(path))


def may_still_be_starting(entry: WindowEntry, container: ContainerInfo | None) -> bool:
    """Decision P4-D12: kept exactly while created or exited after a start."""
    return (
        entry.phase is WindowPhase.STARTING
        and container is not None
        and container.status in (ContainerStatus.CREATED, ContainerStatus.EXITED)
    )


def _entry_to_json(entry: WindowEntry) -> JsonObject:
    result: dict[str, JsonValue] = {
        "id": entry.id,
        "install": entry.install,
        "operationId": entry.operation_id,
        "product": entry.product,
        "workspace": entry.workspace,
        "containerId": entry.container_id,
        "phase": entry.phase.value,
        "paths": [
            {
                "path": os.fspath(made.path),
                **(
                    {"device": made.identity[0], "inode": made.identity[1]}
                    if made.identity is not None
                    else {}
                ),
            }
            for made in entry.paths
        ],
        "recordedAt": entry.recorded_at,
    }
    for key, value in entry.extra.items():
        _ = result.setdefault(key, value)
    return result


def _write_made_paths(
    paths: HubPaths,
    *,
    windows: list[WindowEntry],
    foreign: tuple[ForeignWindow, ...],
    extra: Mapping[str, JsonValue],
) -> None:
    payload: dict[str, JsonValue] = {
        "format": MADE_PATHS_FORMAT,
        "windows": [_entry_to_json(entry) for entry in windows]
        + [dict(entry.raw) for entry in foreign],
    }
    for key, value in extra.items():
        _ = payload.setdefault(key, value)
    paths.shared_dir.mkdir(parents=True, exist_ok=True)
    write_record_atomic(paths.made_paths_path, payload)


# -- dir_fd filesystem steps (never follow a link) --------------------------


def _rel_parts(root: Path, path: Path) -> tuple[str, ...] | None:
    try:
        return path.relative_to(root).parts
    except ValueError:
        return None


def _open_dir(root: Path) -> int:
    return os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def _classify(root: Path, path: Path) -> str:
    """``exists``, ``missing`` or ``unsafe`` for ``path`` under ``root``."""
    parts = _rel_parts(root, path)
    if parts is None or not parts:
        return "unsafe"
    try:
        fd = _open_dir(root)
    except OSError:
        return "unsafe"
    try:
        for part in parts:
            try:
                info = os.lstat(part, dir_fd=fd)
            except FileNotFoundError:
                return "missing"
            except OSError:
                return "unsafe"
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                return "unsafe"
            next_fd = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = next_fd
        return "exists"
    finally:
        os.close(fd)


def _make_one(root: Path, path: Path) -> tuple[str, tuple[int, int] | None]:
    """Make one directory without following links.

    Returns ``("made", identity)``, ``("exists", identity)`` or
    ``("unsafe", None)``.
    """
    parts = _rel_parts(root, path)
    if parts is None or not parts:
        return ("unsafe", None)
    try:
        fd = _open_dir(root)
    except OSError:
        return ("unsafe", None)
    try:
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            made = False
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
                made = True
            except FileExistsError:
                pass
            except OSError:
                return ("unsafe", None)
            try:
                info = os.lstat(part, dir_fd=fd)
            except OSError:
                return ("unsafe", None)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                return ("unsafe", None)
            identity = (info.st_dev, info.st_ino)
            if last:
                return ("made", identity) if made else ("exists", identity)
            next_fd = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = next_fd
        return ("unsafe", None)
    finally:
        os.close(fd)


def _remove_one(root: Path, made: MadePath) -> bool:
    """Remove one Hub-made empty directory without following links."""
    path = made.path
    parts = _rel_parts(root, path)
    if parts is None or not parts:
        # Paths outside the layout root (tests may list them): fall back to a
        # direct check on the final component through its parent fd.
        parent = path.parent
        name = path.name
        try:
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return False
        try:
            return _rmdir_checked(fd, name, made.identity)
        finally:
            os.close(fd)
    try:
        fd = _open_dir(root)
    except OSError:
        return False
    try:
        for part in parts[:-1]:
            try:
                info = os.lstat(part, dir_fd=fd)
            except OSError:
                return False
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                return False
            next_fd = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = next_fd
        return _rmdir_checked(fd, parts[-1], made.identity)
    finally:
        os.close(fd)


def _rmdir_checked(fd: int, name: str, identity: tuple[int, int] | None) -> bool:
    try:
        info = os.lstat(name, dir_fd=fd)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return False
    if identity is not None and (info.st_dev, info.st_ino) != identity:
        return False
    try:
        dir_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
    except OSError:
        return False
    try:
        if os.listdir(dir_fd):
            return False
    except OSError:
        return False
    finally:
        os.close(dir_fd)
    try:
        os.rmdir(name, dir_fd=fd)
    except OSError:
        return False
    return True


def _removal_rule(root: Path, paths: list[MadePath]) -> tuple[list[Path], list[Path]]:
    """Deepest first; returns (removed, left)."""
    ordered = sorted(paths, key=lambda made: (-len(made.path.parts), str(made.path)))
    removed: list[Path] = []
    left: list[Path] = []
    for made in ordered:
        if _remove_one(root, made):
            removed.append(made.path)
        else:
            left.append(made.path)
    return removed, left


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


async def _cleanup_dead(
    paths: HubPaths,
    engine: ContainerEngine | None,
    record: MadePaths,
) -> tuple[MadePaths, tuple[Path, ...]]:
    """Remove dead windows' paths; returns (new record, cleaned paths)."""
    kept: list[WindowEntry] = []
    cleaned: list[Path] = []
    changed = False
    for entry in record.windows:
        if entry.phase is WindowPhase.MADE:
            changed = True
            removed, _left = _removal_rule(Path("/"), list(entry.paths))
            cleaned.extend(removed)
            continue
        if engine is None:
            kept.append(entry)
            continue
        try:
            container = await engine.inspect(entry.container_id)
        except EngineUnavailable:
            kept.append(entry)
            continue
        if may_still_be_starting(entry, container):
            kept.append(entry)
            continue
        changed = True
        removed, _left = _removal_rule(Path("/"), list(entry.paths))
        cleaned.extend(removed)
    if not changed:
        return record, ()
    new_record = MadePaths(
        format=record.format,
        windows=tuple(kept),
        foreign=record.foreign,
        extra=record.extra,
    )
    _write_made_paths(paths, windows=kept, foreign=record.foreign, extra=record.extra)
    return new_record, tuple(cleaned)


@contextlib.asynccontextmanager
async def hold_window(
    paths: HubPaths,
    engine: ContainerEngine | None,
    *,
    poll_s: float = 0.05,
) -> AsyncGenerator[WindowHold]:
    """Hold the window exclusion, cleaning dead windows on entry."""
    paths.shared_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(paths.window_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(poll_s)
        record = read_made_paths(paths)
        _new_record, cleaned = await _cleanup_dead(paths, engine, record)
        yield WindowHold(cleaned=cleaned)
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _unsafe_refusal(request: WindowRequest, path: Path, message: str) -> HubRefusal:
    return HubRefusal(
        ReasonName.HIDDEN_PATH_UNSAFE,
        message,
        path=str(path),
        product=request.product,
        workspace=request.workspace,
    )


async def start_in_window(
    paths: HubPaths, engine: ContainerEngine, request: WindowRequest
) -> WindowReport:
    """Run one engine start inside a hidden-path window."""
    layout_root = request.layout_root
    async with hold_window(paths, engine) as hold:
        cleaned = hold.cleaned
        # 1. Check every hidden path and each parent strictly below <L>.
        check_paths: list[Path] = []
        seen_paths: set[Path] = set()
        for hidden_path in request.hidden:
            candidates: list[Path] = []
            current = hidden_path
            while current != layout_root and layout_root in current.parents:
                candidates.append(current)
                current = current.parent
            for candidate in reversed(candidates):
                if candidate not in seen_paths:
                    seen_paths.add(candidate)
                    check_paths.append(candidate)
        missing: list[Path] = []
        for candidate in check_paths:
            verdict = _classify(layout_root, candidate)
            if verdict == "unsafe":
                raise _unsafe_refusal(
                    request,
                    candidate,
                    f"Hidden path is unsafe (symlink or not a directory): {candidate}",
                )
            if verdict == "missing":
                missing.append(candidate)

        record = read_made_paths(paths)
        windows: list[WindowEntry] = list(record.windows)
        entry: WindowEntry | None = None
        made_paths: list[MadePath] = []

        def persist() -> None:
            _write_made_paths(
                paths, windows=windows, foreign=record.foreign, extra=record.extra
            )

        def settle_entries(target_ids: set[str]) -> tuple[list[Path], list[Path]]:
            removed_all: list[Path] = []
            left_all: list[Path] = []
            remaining: list[WindowEntry] = []
            for win in windows:
                if win.id in target_ids:
                    removed, left = _removal_rule(layout_root, list(win.paths))
                    removed_all.extend(removed)
                    left_all.extend(left)
                else:
                    remaining.append(win)
            windows[:] = remaining
            return removed_all, left_all

        if missing:
            entry = WindowEntry(
                id=f"{request.operation_id}-{uuid.uuid4().hex[:12]}",
                install=paths.install.id,
                operation_id=request.operation_id,
                product=request.product,
                workspace=request.workspace,
                container_id=request.container_id,
                phase=WindowPhase.MADE,
                paths=tuple(MadePath(path=path, identity=None) for path in missing),
                recorded_at=_now(),
                extra={},
            )
            windows.append(entry)
            persist()
            for path in missing:
                outcome, identity = _make_one(layout_root, path)
                if outcome == "made":
                    made_paths.append(MadePath(path=path, identity=identity))
                elif outcome == "exists":
                    continue
                else:
                    # Settle what was made, drop the entry, refuse.
                    _removed, _left = _removal_rule(layout_root, made_paths)
                    windows[:] = [win for win in windows if win.id != entry.id]
                    persist()
                    raise _unsafe_refusal(
                        request, path, f"Hidden path could not be made safely: {path}"
                    )
            entry = dataclasses.replace(
                entry,
                phase=WindowPhase.STARTING,
                paths=tuple(made_paths),
            )
            windows[:] = [entry if win.id == entry.id else win for win in windows]
            persist()

        kept_same = [
            win
            for win in windows
            if win.container_id == request.container_id
            and (entry is None or win.id != entry.id)
        ]

        try:
            await engine.start(request.container_id)
        except EngineCommandFailed:
            targets_ids = {win.id for win in kept_same}
            if entry is not None:
                targets_ids.add(entry.id)
            _removed, _left = settle_entries(targets_ids)
            persist()
            raise
        except EngineUnavailable:
            # Read the container once; keep while it may still be starting.
            container: ContainerInfo | None = None
            inspect_failed = False
            try:
                container = await engine.inspect(request.container_id)
            except EngineUnavailable:
                inspect_failed = True
            if (
                entry is not None
                and not inspect_failed
                and not may_still_be_starting(entry, container)
            ):
                _removed, _left = settle_entries({entry.id})
                persist()
            raise
        # CancelledError propagates with the entry kept as written.

        # Mount check, inside the window, before removal.
        mount_refusal: HubRefusal | None = None
        exec_result: ExecResult | None = None
        try:
            exec_result = await engine.exec(
                request.container_id,
                MOUNT_CHECK_ARGV,
                user=request.user,
                workdir="/",
                env={},
                bound_s=MOUNT_CHECK_BOUND_S,
            )
        except (EngineUnavailable, EngineCommandFailed):
            mount_refusal = HubRefusal(
                ReasonName.BOUNDARY_CONTRACT_FAILED,
                "Container mount table is unreadable",
                condition=ContractCondition.MOUNTS_UNREADABLE.value,
                path=str(layout_root),
                product=request.product,
                workspace=request.workspace,
            )
        if mount_refusal is None and exec_result is not None:
            if exec_result.timed_out or exec_result.exit_status != 0:
                mount_refusal = HubRefusal(
                    ReasonName.BOUNDARY_CONTRACT_FAILED,
                    "Container mount table is unreadable",
                    condition=ContractCondition.MOUNTS_UNREADABLE.value,
                    path=str(layout_root),
                    product=request.product,
                    workspace=request.workspace,
                )
            else:
                try:
                    check_mounts(
                        exec_result.output_tail,
                        layout_root=layout_root,
                        wrapper=request.wrapper,
                        hidden=request.hidden,
                    )
                except HubRefusal as refusal:
                    mount_refusal = refusal

        settle_ids = {win.id for win in kept_same}
        if entry is not None:
            settle_ids.add(entry.id)
        removed, left = settle_entries(settle_ids)
        persist()
        if mount_refusal is not None:
            raise mount_refusal
        return WindowReport(
            made=tuple(made.path for made in made_paths),
            removed=tuple(removed),
            left=tuple(left),
            kept_listed=(),
            cleaned=cleaned,
        )
