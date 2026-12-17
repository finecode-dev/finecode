"""The staging list: every path is listed before it is created.

The list file ``<staging_dir>/<product>.json`` names each path a
registration creates, with its role and identity. A rerun reuses what a
killed run created, completes what it listed, and refuses a planted entry
naming it; nothing outside the list is ever touched.
"""

from __future__ import annotations

import enum
import os
import shutil
import stat
import typing
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from finecode_jsonrpc import JsonObject, JsonValue

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.objects import ObjectId
from finecode_hub.paths import HubPaths
from finecode_hub.products.records import (
    check_product_name,
    ensure_owned_dir,
)
from finecode_hub.records import (
    RecordLoaded,
    RecordMissing,
    UnreadableCause,
    read_record,
    write_record_atomic,
)

STAGING_FORMAT = 1
STAGING_LIST_MAX_BYTES = 1024 * 1024


class StagedPathRole(enum.StrEnum):
    """What a listed path is: the layout root, its chain, or a staged store."""

    LAYOUT_ROOT = "layout-root"
    SHARED = "shared"
    GIT_DIR = "git-dir"
    STAGED_STORE = "staged-store"


class StagedPathState(enum.StrEnum):
    """How far a listed path got: listed, created, or a finished staged store."""

    LISTED = "listed"
    CREATED = "created"
    COMPLETE = "complete"


class StagedPathJson(TypedDict):
    path: str
    role: str
    state: str
    device: int | None
    inode: int | None
    repository: str | None
    url: str | None
    definitionDigest: str | None
    tips: dict[str, str] | None


class StagingListJson(TypedDict):
    format: int
    product: str
    registrationId: str
    paths: list[StagedPathJson]


@dataclass(frozen=True)
class StagedSpec:
    """One path ``ensure_chain`` must bring up, with its expected content."""

    path: Path
    role: StagedPathRole
    repository: str | None
    url: str | None
    definition_digest: str | None
    tips: dict[bytes, ObjectId] | None


@dataclass(frozen=True)
class StagedPath:
    """One listed path with its role, state, identity and expected content."""

    path: Path
    role: StagedPathRole
    state: StagedPathState
    device: int | None
    inode: int | None
    repository: str | None
    url: str | None
    definition_digest: str | None
    tips: dict[bytes, ObjectId] | None


@dataclass(frozen=True)
class StagingList:
    """The parsed staging list: one registration's listed paths."""

    format: int
    product: str
    registration_id: str
    paths: tuple[StagedPath, ...]


def staging_path(paths: HubPaths, product: str) -> Path:
    """The staging list file of one product."""
    check_product_name(product)
    return paths.staging_dir / f"{product}.json"


def _conflict(path: Path, message: str) -> HubRefusal:
    return HubRefusal(
        ReasonName.STAGING_CONFLICT,
        message,
        path=str(path),
    )


def _unreadable(
    path: Path, cause: UnreadableCause, record_format: JsonValue
) -> HubRefusal:
    return HubRefusal(
        ReasonName.RECORD_UNREADABLE,
        f"Staging list is unreadable: {path} ({cause.value})",
        path=str(path),
        cause=cause.value,
        format=record_format,
    )


class _Damaged(Exception):
    """A structurally invalid staging list; reported as damaged."""


def _tips_from_json(raw: object) -> dict[bytes, ObjectId] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _Damaged("staged tips is not a table")
    tips: dict[bytes, ObjectId] = {}
    for name, digest in raw.items():
        if not isinstance(name, str) or not isinstance(digest, str):
            raise _Damaged("staged tip is not a name and hex digest")
        try:
            encoded = name.encode("latin-1")
            raw_id = bytes.fromhex(digest)
        except (UnicodeEncodeError, ValueError) as exc:
            raise _Damaged("staged tip is not latin-1 and hex") from exc
        if len(raw_id) != 20:
            raise _Damaged("staged tip is not 20 bytes")
        tips[encoded] = ObjectId(raw_id)
    return tips


def _tips_to_json(tips: dict[bytes, ObjectId] | None) -> dict[str, str] | None:
    if tips is None:
        return None
    return {name.decode("latin-1"): bytes(oid).hex() for name, oid in tips.items()}


def _entry_from_json(raw: object) -> StagedPath:
    if not isinstance(raw, dict):
        raise _Damaged("staged path is not a table")
    path = raw.get("path")
    if not isinstance(path, str) or path == "":
        raise _Damaged("staged path is not a path")
    try:
        role = StagedPathRole(raw.get("role"))
        state = StagedPathState(raw.get("state"))
    except ValueError as exc:
        raise _Damaged("staged role or state is unknown") from exc
    device = raw.get("device")
    inode = raw.get("inode")
    for value in (device, inode):
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool)
        ):
            raise _Damaged("staged identity is not an integer")
    repository = raw.get("repository")
    url = raw.get("url")
    digest = raw.get("definitionDigest")
    for value in (repository, url, digest):
        if value is not None and not isinstance(value, str):
            raise _Damaged("staged expectation is not a string")
    return StagedPath(
        path=Path(path),
        role=role,
        state=state,
        device=device,
        inode=inode,
        repository=repository,
        url=url,
        definition_digest=digest,
        tips=_tips_from_json(raw.get("tips")),
    )


def _entry_to_json(entry: StagedPath) -> StagedPathJson:
    return {
        "path": os.fspath(entry.path),
        "role": entry.role.value,
        "state": entry.state.value,
        "device": entry.device,
        "inode": entry.inode,
        "repository": entry.repository,
        "url": entry.url,
        "definitionDigest": entry.definition_digest,
        "tips": _tips_to_json(entry.tips),
    }


def staging_list_from_json(path: Path, record: JsonObject) -> StagingList:
    """Parse a loaded staging list; anything malformed is damaged."""
    try:
        product = record.get("product")
        registration_id = record.get("registrationId")
        if not isinstance(product, str) or not isinstance(registration_id, str):
            raise _Damaged("staging list names no product or registration")
        entries = record.get("paths")
        if not isinstance(entries, list):
            raise _Damaged("staging list paths is not a list")
        return StagingList(
            format=STAGING_FORMAT,
            product=product,
            registration_id=registration_id,
            paths=tuple(_entry_from_json(entry) for entry in entries),
        )
    except _Damaged as exc:
        raise _unreadable(path, UnreadableCause.DAMAGED, record.get("format")) from exc


def staging_list_to_json(entry: StagingList) -> StagingListJson:
    """The JSON form of a staging list."""
    return {
        "format": STAGING_FORMAT,
        "product": entry.product,
        "registrationId": entry.registration_id,
        "paths": [_entry_to_json(item) for item in entry.paths],
    }


def read_staging_list(paths: HubPaths, product: str) -> StagingList | None:
    """Read one staging list; ``None`` when no registration has listed paths."""
    check_product_name(product)
    path = staging_path(paths, product)
    match read_record(path, max_bytes=STAGING_LIST_MAX_BYTES):
        case RecordMissing():
            return None
        case RecordLoaded(data=record):
            if record.get("format") != STAGING_FORMAT:
                raise _unreadable(
                    path, UnreadableCause.UNKNOWN_FORMAT, record.get("format")
                )
            return staging_list_from_json(path, record)
        case loaded:
            raise _unreadable(path, loaded.cause, loaded.format)


def write_staging_list(paths: HubPaths, entry: StagingList) -> None:
    """Replace one staging list atomically; the entry lands before any path."""
    check_product_name(entry.product)
    ensure_owned_dir(paths.staging_dir)
    write_record_atomic(
        staging_path(paths, entry.product),
        typing.cast(JsonObject, staging_list_to_json(entry)),
    )


def remove_staging_list(paths: HubPaths, product: str) -> None:
    """Delete one staging list; a missing list is not an error."""
    check_product_name(product)
    try:
        os.unlink(staging_path(paths, product))
    except FileNotFoundError:
        return
    except IsADirectoryError as exc:
        raise _unreadable(
            staging_path(paths, product), UnreadableCause.NOT_REGULAR_FILE, None
        ) from exc


def _mkdir_owned(path: Path, mode: int) -> os.stat_result:
    os.mkdir(path, mode)
    os.chmod(path, mode)
    return os.stat(path)


def _checked_entry(path: Path) -> os.stat_result:
    """lstat a listed path: a symlink, non-directory or foreign owner refuses."""
    entry = os.lstat(path)
    if stat.S_ISLNK(entry.st_mode):
        raise _conflict(path, f"Staged path is a symlink: {path}")
    if not stat.S_ISDIR(entry.st_mode):
        raise _conflict(path, f"Staged path is not a directory: {path}")
    if entry.st_uid != os.geteuid():
        raise _conflict(path, f"Staged path is not owned by the current user: {path}")
    return entry


def _mode_for(role: StagedPathRole) -> int:
    if role == StagedPathRole.STAGED_STORE:
        return 0o700
    return 0o755


def _replace(
    entries: tuple[StagedPath, ...], path: Path, updated: StagedPath
) -> tuple[StagedPath, ...]:
    return tuple(updated if item.path == path else item for item in entries)


def _with_metadata(entry: StagedPath, spec: StagedSpec) -> StagedPath:
    if (
        entry.repository == spec.repository
        and entry.url == spec.url
        and entry.definition_digest == spec.definition_digest
        and entry.tips == spec.tips
        and entry.role == spec.role
    ):
        return entry
    return StagedPath(
        path=entry.path,
        role=spec.role,
        state=entry.state,
        device=entry.device,
        inode=entry.inode,
        repository=spec.repository,
        url=spec.url,
        definition_digest=spec.definition_digest,
        tips=dict(spec.tips) if spec.tips is not None else None,
    )


def _created(
    entry: StagedPath, spec: StagedSpec, identity: os.stat_result
) -> StagedPath:
    return StagedPath(
        path=entry.path,
        role=spec.role,
        state=StagedPathState.CREATED,
        device=identity.st_dev,
        inode=identity.st_ino,
        repository=spec.repository,
        url=spec.url,
        definition_digest=spec.definition_digest,
        tips=dict(spec.tips) if spec.tips is not None else None,
    )


def mark_rebuilt(
    paths: HubPaths,
    product: str,
    path: Path,
    tips: Mapping[bytes, ObjectId],
) -> StagingList:
    """Record a rebuilt staged store as complete with its fresh identity.

    The build removed and recreated the listed directory, so the recorded
    identity is refreshed; a symlink, a non-directory, a foreign owner
    or a missing directory refuses.
    """
    entry = read_staging_list(paths, product)
    if entry is None:
        raise _conflict(path, f"No staging list names the path: {path}")
    found = [item for item in entry.paths if item.path == path]
    if not found:
        raise _conflict(path, f"Staging list does not name the path: {path}")
    try:
        identity = _checked_entry(path)
    except FileNotFoundError as exc:
        raise _conflict(path, f"Staged path is missing: {path}") from exc
    updated = StagedPath(
        path=found[0].path,
        role=found[0].role,
        state=StagedPathState.COMPLETE,
        device=identity.st_dev,
        inode=identity.st_ino,
        repository=found[0].repository,
        url=found[0].url,
        definition_digest=found[0].definition_digest,
        tips=dict(tips),
    )
    result = StagingList(
        format=entry.format,
        product=entry.product,
        registration_id=entry.registration_id,
        paths=_replace(entry.paths, path, updated),
    )
    write_staging_list(paths, result)
    return result


def mark_complete(
    paths: HubPaths,
    product: str,
    path: Path,
    tips: Mapping[bytes, ObjectId],
) -> StagingList:
    """Record a staged store as built with its refs."""
    entry = read_staging_list(paths, product)
    if entry is None:
        raise _conflict(path, f"No staging list names the path: {path}")
    found = [item for item in entry.paths if item.path == path]
    if not found:
        raise _conflict(path, f"Staging list does not name the path: {path}")
    updated = StagedPath(
        path=found[0].path,
        role=found[0].role,
        state=StagedPathState.COMPLETE,
        device=found[0].device,
        inode=found[0].inode,
        repository=found[0].repository,
        url=found[0].url,
        definition_digest=found[0].definition_digest,
        tips=dict(tips),
    )
    result = StagingList(
        format=entry.format,
        product=entry.product,
        registration_id=entry.registration_id,
        paths=_replace(entry.paths, path, updated),
    )
    write_staging_list(paths, result)
    return result


def ensure_chain(
    paths: HubPaths,
    product: str,
    registration_id: str,
    specs: Sequence[StagedSpec],
) -> StagingList:
    """List and create each path; a rerun reuses, completes or refuses.

    A path with no entry that exists is never listed. A listed path that
    is absent is created; an empty listed directory takes its identity; a
    created path with a matching identity is kept; a finished staged
    store with matching content is reused and otherwise removed and
    rebuilt. Anything else refuses with ``staging-conflict`` naming it.
    """
    check_product_name(product)
    ensure_owned_dir(paths.staging_dir)
    entry = read_staging_list(paths, product)
    if entry is None:
        entry = StagingList(
            format=STAGING_FORMAT,
            product=product,
            registration_id=registration_id,
            paths=(),
        )
        write_staging_list(paths, entry)
    if entry.registration_id != registration_id:
        entry = StagingList(
            format=entry.format,
            product=entry.product,
            registration_id=registration_id,
            paths=entry.paths,
        )
        write_staging_list(paths, entry)
    for spec in specs:
        entry = _ensure_one(paths, entry, spec)
    return entry


def _ensure_one(paths: HubPaths, entry: StagingList, spec: StagedSpec) -> StagingList:
    """Reconcile one spec against the list, writing every step to disk."""
    found = [item for item in entry.paths if item.path == spec.path]
    if not found:
        try:
            _ = os.lstat(spec.path)
        except FileNotFoundError:
            listed = StagedPath(
                path=spec.path,
                role=spec.role,
                state=StagedPathState.LISTED,
                device=None,
                inode=None,
                repository=spec.repository,
                url=spec.url,
                definition_digest=spec.definition_digest,
                tips=dict(spec.tips) if spec.tips is not None else None,
            )
            updated = StagingList(
                format=entry.format,
                product=entry.product,
                registration_id=entry.registration_id,
                paths=(*entry.paths, listed),
            )
            write_staging_list(paths, updated)
            identity = _mkdir_owned(spec.path, _mode_for(spec.role))
            created = _created(listed, spec, identity)
            done = StagingList(
                format=updated.format,
                product=updated.product,
                registration_id=updated.registration_id,
                paths=_replace(updated.paths, spec.path, created),
            )
            write_staging_list(paths, done)
            return done
        return entry
    current = found[0]
    try:
        identity = _checked_entry(current.path)
    except FileNotFoundError:
        identity = _mkdir_owned(current.path, _mode_for(current.role))
        created = _created(current, spec, identity)
        done = StagingList(
            format=entry.format,
            product=entry.product,
            registration_id=entry.registration_id,
            paths=_replace(entry.paths, current.path, created),
        )
        write_staging_list(paths, done)
        return done
    if current.state == StagedPathState.LISTED:
        if list(current.path.iterdir()):
            raise _conflict(current.path, f"Staged path is not empty: {current.path}")
        created = _created(current, spec, identity)
        done = StagingList(
            format=entry.format,
            product=entry.product,
            registration_id=entry.registration_id,
            paths=_replace(entry.paths, current.path, created),
        )
        write_staging_list(paths, done)
        return done
    if (identity.st_dev, identity.st_ino) != (current.device, current.inode):
        raise _conflict(current.path, f"Staged path identity changed: {current.path}")
    if current.state == StagedPathState.CREATED:
        synced = _with_metadata(current, spec)
        if synced is not current:
            done = StagingList(
                format=entry.format,
                product=entry.product,
                registration_id=entry.registration_id,
                paths=_replace(entry.paths, current.path, synced),
            )
            write_staging_list(paths, done)
            return done
        return entry
    if (
        current.repository == spec.repository
        and current.url == spec.url
        and current.definition_digest == spec.definition_digest
        and current.tips == spec.tips
    ):
        return entry
    _ = _checked_entry(current.path)
    shutil.rmtree(current.path)
    _ = _mkdir_owned(current.path, _mode_for(current.role))
    rebuilt = _created(current, spec, os.stat(current.path))
    done = StagingList(
        format=entry.format,
        product=entry.product,
        registration_id=entry.registration_id,
        paths=_replace(entry.paths, current.path, rebuilt),
    )
    write_staging_list(paths, done)
    return done
