"""The remote-migration journal and the migration step (D13).

The journal is its own private record under the migrations directory,
never a key of the workspace record: a start rewrites its workspace
record from the copy it read earlier, and a journal carried in that
copy would be overwritten by a stale one.
"""

from __future__ import annotations

import asyncio
import datetime
import enum
import os
import typing
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final, TypedDict

from finecode_jsonrpc import JsonObject, JsonValue

from finecode_hub.engine import OperationContext
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.limits import Budget, Limits
from finecode_hub.gitsafe.remote_rename import (
    REFUSAL_CAUSES,
    RemoteRename,
    RemoteRenameCause,
    RemoteRenameError,
    RenamePhase,
    inspect_clone,
)
from finecode_hub.paths import HubPaths
from finecode_hub.products.records import ensure_owned_dir, read_product_data
from finecode_hub.records import (
    RecordLoaded,
    RecordMissing,
    UnreadableCause,
    read_record,
    write_record_atomic,
)

from .engine import ContainerEngine, ContainerInfo, EngineUnavailable
from .observe import BoundaryState, holder_states
from .records import WorkspaceRecord, check_lifecycle, list_workspace_records

JOURNAL_FORMAT: Final = 1


class CloneMigrationState(enum.StrEnum):
    """How far one clone's remote rename got."""

    MIGRATED = "migrated"
    NOTHING_TO_MIGRATE = "nothing-to-migrate"
    REFUSED = "refused"
    UNFINISHED = "unfinished"


TERMINAL: Final = frozenset(
    {CloneMigrationState.MIGRATED, CloneMigrationState.NOTHING_TO_MIGRATE}
)


@dataclass(frozen=True)
class CloneMigration:
    """One clone's journaled migration outcome."""

    repository: PurePosixPath
    state: CloneMigrationState
    reason: ReasonName | None
    cause: RemoteRenameCause | None
    boundary_state: BoundaryState | None
    container: str | None
    path: str | None
    at: str


class CloneMigrationJson(TypedDict):
    """One clone's migration outcome as stored in the journal."""

    repository: str
    state: CloneMigrationState
    reason: str | None
    cause: str | None
    boundaryState: str | None
    container: str | None
    path: str | None
    at: str


@dataclass(frozen=True)
class MigrationJournal:
    """Every inspected clone's migration outcome for one workspace."""

    product: str
    workspace: str
    clones: Mapping[PurePosixPath, CloneMigration]
    extra: Mapping[str, JsonValue]


class MigrationJournalJson(TypedDict):
    """The journal record as stored under the migrations directory."""

    format: int
    product: str
    workspace: str
    clones: list[CloneMigrationJson]


def journal_path(paths: HubPaths, product: str, workspace: str) -> Path:
    return paths.migrations_dir / product / f"{workspace}.json"


class _Damaged(Exception):
    """A structurally invalid journal value."""


def _unreadable(path: Path, cause: object, record_format: JsonValue) -> HubRefusal:
    return HubRefusal(
        ReasonName.RECORD_UNREADABLE,
        f"Migration journal is unreadable: {path}",
        path=str(path),
        cause=str(cause),
        format=record_format,
    )


def _require_str(value: object) -> str:
    if not isinstance(value, str):
        raise _Damaged("not a string")
    return value


def _optional_str(value: object) -> str | None:
    if value is not None and not isinstance(value, str):
        raise _Damaged("not a string or null")
    return value


def _clone_from_json(raw: object) -> CloneMigration:
    if not isinstance(raw, dict):
        raise _Damaged("clone is not a table")
    try:
        state = CloneMigrationState(str(raw.get("state")))
    except ValueError as exc:
        raise _Damaged("state is unknown") from exc
    reason_raw = _optional_str(raw.get("reason"))
    reason: ReasonName | None = None
    if reason_raw is not None:
        try:
            reason = ReasonName(reason_raw)
        except ValueError as exc:
            raise _Damaged("reason is unknown") from exc
    cause_raw = _optional_str(raw.get("cause"))
    cause: RemoteRenameCause | None = None
    if cause_raw is not None:
        try:
            cause = RemoteRenameCause(cause_raw)
        except ValueError as exc:
            raise _Damaged("cause is unknown") from exc
    boundary_raw = _optional_str(raw.get("boundaryState"))
    boundary_state: BoundaryState | None = None
    if boundary_raw is not None:
        try:
            boundary_state = BoundaryState(boundary_raw)
        except ValueError as exc:
            raise _Damaged("boundaryState is unknown") from exc
    repository = PurePosixPath(_require_str(raw.get("repository")))
    return CloneMigration(
        repository=repository,
        state=state,
        reason=reason,
        cause=cause,
        boundary_state=boundary_state,
        container=_optional_str(raw.get("container")),
        path=_optional_str(raw.get("path")),
        at=_require_str(raw.get("at")),
    )


def clone_to_json(clone: CloneMigration) -> CloneMigrationJson:
    return {
        "repository": clone.repository.as_posix(),
        "state": clone.state,
        "reason": clone.reason.value if clone.reason is not None else None,
        "cause": clone.cause.value if clone.cause is not None else None,
        "boundaryState": (
            clone.boundary_state.value if clone.boundary_state is not None else None
        ),
        "container": clone.container,
        "path": clone.path,
        "at": clone.at,
    }


def read_journal(
    paths: HubPaths, product: str, workspace: str
) -> MigrationJournal | None:
    """Read one workspace's migration journal; ``None`` when absent."""
    path = journal_path(paths, product, workspace)
    match read_record(path):
        case RecordMissing():
            return None
        case RecordLoaded(data=record):
            try:
                fmt = record.get("format")
                if fmt != JOURNAL_FORMAT:
                    raise _unreadable(path, UnreadableCause.UNKNOWN_FORMAT, fmt)
                if (
                    record.get("product") != product
                    or record.get("workspace") != workspace
                ):
                    raise _Damaged("journal names another workspace")
                clones_raw = record.get("clones")
                if not isinstance(clones_raw, list):
                    raise _Damaged("clones is not a list")
                clones: dict[PurePosixPath, CloneMigration] = {}
                for item in clones_raw:
                    clone = _clone_from_json(item)
                    clones[clone.repository] = clone
                extra = {
                    key: value
                    for key, value in record.items()
                    if key not in ("format", "product", "workspace", "clones")
                }
                return MigrationJournal(
                    product=product,
                    workspace=workspace,
                    clones=clones,
                    extra=extra,
                )
            except _Damaged as exc:
                raise _unreadable(
                    path, UnreadableCause.DAMAGED, record.get("format")
                ) from exc
        case unreadable:
            raise _unreadable(path, unreadable.cause, unreadable.format)


class MigrateRemoteResultJson(TypedDict):
    """The migrate_remote result: one entry per inspected clone."""

    clones: list[CloneMigrationJson]


def _has_git_entry(worktree: Path) -> bool:
    return os.path.lexists(worktree / ".git")


def _now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def _entry(
    repository: PurePosixPath,
    state: CloneMigrationState,
    *,
    reason: ReasonName | None = None,
    cause: RemoteRenameCause | None = None,
    boundary_state: BoundaryState | None = None,
    container: str | None = None,
    path: str | None = None,
) -> CloneMigration:
    return CloneMigration(
        repository=repository,
        state=state,
        reason=reason,
        cause=cause,
        boundary_state=boundary_state,
        container=container,
        path=path,
        at=_now_iso(),
    )


def _is_foreign(
    container: ContainerInfo, paths: HubPaths, record: WorkspaceRecord
) -> bool:
    """Whether a holder is a boundary the Hub did not start (D5.foreign)."""
    hub_started: set[str] = set()
    for item in list_workspace_records(paths):
        if isinstance(item, HubRefusal):
            continue
        if item.container is not None and item.container.container_id is not None:
            hub_started.add(item.container.container_id)
    own_id = record.container.container_id if record.container is not None else None
    return container.id not in hub_started and container.id != own_id


async def migration_step(
    paths: HubPaths,
    container_engine: ContainerEngine,
    *,
    product: str,
    workspace: str,
    wrapper: Path,
    repositories: tuple[PurePosixPath, ...],
    record: WorkspaceRecord,
    progress: Callable[[str, JsonObject | None], None] | None = None,
    for_start: bool = False,
    skip_terminal: bool = False,
) -> tuple[tuple[CloneMigration, ...], MigrationJournal | None]:
    """Inspect and migrate a workspace's clones; never refuses for a clone.

    Returns the inspected clones in definition order and the journal
    written, if any. An unreadable journal raises unless
    ``for_start``, where each inspected clone is refused
    ``record-unreadable`` and no journal is rewritten.
    """
    try:
        journal = read_journal(paths, product, workspace)
    except HubRefusal:
        if not for_start:
            raise
        refused: list[CloneMigration] = []
        for repository in repositories:
            worktree = wrapper / "source" / Path(repository.as_posix())
            if _has_git_entry(worktree):
                refused.append(
                    _entry(
                        repository,
                        CloneMigrationState.REFUSED,
                        reason=ReasonName.RECORD_UNREADABLE,
                        path=str(journal_path(paths, product, workspace)),
                    )
                )
        return tuple(refused), None
    previous: Mapping[PurePosixPath, CloneMigration] = (
        journal.clones if journal is not None else {}
    )
    extra: Mapping[str, JsonValue] = journal.extra if journal is not None else {}
    inspected: dict[PurePosixPath, CloneMigration] = {}
    pending: list[tuple[PurePosixPath, RemoteRename]] = []
    for repository in repositories:
        if skip_terminal:
            prior = previous.get(repository)
            if prior is not None and prior.state in TERMINAL:
                continue
        worktree = wrapper / "source" / Path(repository.as_posix())
        if not _has_git_entry(worktree):
            continue
        prior = previous.get(repository)
        resume = prior is not None and prior.state is CloneMigrationState.UNFINISHED
        try:
            rename = inspect_clone(
                worktree, resume=resume, limits=Limits(), budget=Budget(120.0)
            )
        except RemoteRenameError as exc:
            inspected[repository] = _entry(
                repository,
                CloneMigrationState.REFUSED,
                reason=ReasonName.REMOTE_MIGRATION_REFUSED,
                cause=exc.cause,
                path=str(exc.path) if exc.path is not None else None,
            )
            continue
        if rename.phase is RenamePhase.NOTHING:
            inspected[repository] = _entry(
                repository, CloneMigrationState.NOTHING_TO_MIGRATE
            )
            continue
        inspected[repository] = _entry(repository, CloneMigrationState.UNFINISHED)
        pending.append((repository, rename))

    def current_journal() -> MigrationJournal:
        return MigrationJournal(
            product=product,
            workspace=workspace,
            clones=dict(inspected),
            extra=extra,
        )

    def finish() -> tuple[tuple[CloneMigration, ...], MigrationJournal | None]:
        ordered = tuple(inspected[r] for r in repositories if r in inspected)
        if not ordered and for_start:
            return ordered, None
        written = current_journal()
        write_journal(paths, written)
        return ordered, written

    if pending:
        try:
            containers = await container_engine.list_containers()
        except EngineUnavailable:
            for repository, _rename in pending:
                inspected[repository] = _entry(
                    repository,
                    CloneMigrationState.REFUSED,
                    reason=ReasonName.ENGINE_UNOBSERVABLE,
                    boundary_state=BoundaryState.UNOBSERVABLE,
                )
            return finish()
        holders = [
            holder
            for holder in holder_states(containers, wrapper)
            if holder[1] in (BoundaryState.RUNNING, BoundaryState.PARTLY_STOPPED)
        ]
        chosen = next(
            (h for h in holders if h[1] is BoundaryState.RUNNING),
            holders[0] if holders else None,
        )
        if chosen is not None:
            holder_container, holder_state = chosen
            reason = (
                ReasonName.FOREIGN_BOUNDARY
                if holder_state is BoundaryState.RUNNING
                and _is_foreign(holder_container, paths, record)
                else ReasonName.BOUNDARY_NOT_STOPPED
            )
            for repository, _rename in pending:
                inspected[repository] = _entry(
                    repository,
                    CloneMigrationState.REFUSED,
                    reason=reason,
                    boundary_state=holder_state,
                    container=holder_container.id,
                )
            return finish()
    # Order invariant (P4b-D1) lives in RemoteRename.steps: every store
    # copy is written and the config switched before any hub deletion.
    for repository, rename in pending:
        inspected[repository] = _entry(repository, CloneMigrationState.UNFINISHED)
        write_journal(paths, current_journal())
        if progress is not None:
            progress(
                f"remote migration {repository.as_posix()}",
                {"repository": repository.as_posix()},
            )
        try:
            for _step in rename.steps():
                await asyncio.sleep(0)
        except RemoteRenameError as exc:
            path_text = str(exc.path) if exc.path is not None else None
            if exc.cause in REFUSAL_CAUSES:
                inspected[repository] = _entry(
                    repository,
                    CloneMigrationState.REFUSED,
                    reason=ReasonName.REMOTE_MIGRATION_REFUSED,
                    cause=exc.cause,
                    path=path_text,
                )
            else:
                inspected[repository] = _entry(
                    repository,
                    CloneMigrationState.UNFINISHED,
                    reason=ReasonName.REMOTE_MIGRATION_UNFINISHED,
                    cause=exc.cause,
                    path=path_text,
                )
            continue
        inspected[repository] = _entry(repository, CloneMigrationState.MIGRATED)
    return finish()


async def run_migrate_remote(
    paths: HubPaths,
    container_engine: ContainerEngine,
    context: OperationContext,
) -> JsonObject:
    """The migrate_remote operation over one workspace's clones."""
    product = context.target.product
    workspace = context.target.workspace
    assert product is not None and workspace is not None
    data = read_product_data(paths, product)
    if data is None:
        raise HubRefusal(
            ReasonName.UNKNOWN_PRODUCT,
            f"Unknown product: {product}",
            product=product,
            workspace=workspace,
        )
    layout_root = data.layout_root
    record = check_lifecycle(paths, product, workspace, layout_root)
    wrapper = layout_root / product / workspace
    entries, _journal = await migration_step(
        paths,
        container_engine,
        product=product,
        workspace=workspace,
        wrapper=wrapper,
        repositories=tuple(repo.path for repo in data.definition.repositories),
        record=record,
        progress=context.progress,
    )
    engine_blocked = next(
        (e for e in entries if e.reason is ReasonName.ENGINE_UNOBSERVABLE), None
    )
    if engine_blocked is not None:
        raise HubRefusal(
            ReasonName.ENGINE_UNOBSERVABLE,
            f"Boundary of {product}/{workspace} is unobservable",
            boundaryState=BoundaryState.UNOBSERVABLE.value,
            product=product,
            workspace=workspace,
        )
    holder_blocked = next(
        (
            e
            for e in entries
            if e.reason
            in (ReasonName.FOREIGN_BOUNDARY, ReasonName.BOUNDARY_NOT_STOPPED)
        ),
        None,
    )
    if holder_blocked is not None and holder_blocked.reason is not None:
        assert holder_blocked.boundary_state is not None
        assert holder_blocked.container is not None
        raise HubRefusal(
            holder_blocked.reason,
            f"Boundary of {product}/{workspace} is holding it",
            boundaryState=holder_blocked.boundary_state.value,
            container=holder_blocked.container,
            product=product,
            workspace=workspace,
        )
    first_bad = next(
        (
            e
            for e in entries
            if e.state in (CloneMigrationState.REFUSED, CloneMigrationState.UNFINISHED)
        ),
        None,
    )
    if first_bad is not None:
        raise HubRefusal(
            first_bad.reason or ReasonName.REMOTE_MIGRATION_UNFINISHED,
            f"Remote migration of {first_bad.repository.as_posix()} did not finish",
            product=product,
            workspace=workspace,
            repository=first_bad.repository.as_posix(),
            **({"cause": first_bad.cause.value} if first_bad.cause is not None else {}),
            **({"path": first_bad.path} if first_bad.path is not None else {}),
        )
    result: MigrateRemoteResultJson = {
        "clones": [clone_to_json(clone) for clone in entries]
    }
    return typing.cast(JsonObject, result)


def write_journal(paths: HubPaths, journal: MigrationJournal) -> None:
    """Replace one migration journal atomically, keeping unknown keys."""
    ensure_owned_dir(paths.migrations_dir / journal.product)
    payload: dict[str, JsonValue] = {
        "format": JOURNAL_FORMAT,
        "product": journal.product,
        "workspace": journal.workspace,
        "clones": typing.cast(
            JsonValue, [clone_to_json(clone) for clone in journal.clones.values()]
        ),
    }
    for key, value in journal.extra.items():
        _ = payload.setdefault(key, value)
    write_record_atomic(
        journal_path(paths, journal.product, journal.workspace), payload
    )
