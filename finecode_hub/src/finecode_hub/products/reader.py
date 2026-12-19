"""Reading the definition and templates at a commit, with Hub-owned code.

The Hub-owned repository is opened by Part 2's reader; the commit is
parsed and the tree walked with the verified object reader. A missing
path, a symlink or gitlink, a tree where a file is expected, or a file
over the bound is ``definition-invalid``. Nothing of the repository runs.
"""

from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.errors import GitSafetyError, ReadRefusalCause
from finecode_hub.gitsafe.fs import read_regular_file
from finecode_hub.gitsafe.limits import Budget, Limits
from finecode_hub.gitsafe.objects import (
    FileMode,
    ObjectId,
    ObjectKind,
    parse_commit,
    parse_tag,
    parse_tree,
)
from finecode_hub.gitsafe.repository import BareRepository, open_bare

MAX_DEFINITION_BYTES = 1024 * 1024


class UnsuppliedCause(enum.StrEnum):
    NO_ROOT = "no-root"
    SYMLINK = "symlink"
    NOT_REGULAR = "not-regular-file"
    UNREADABLE = "unreadable"
    TOO_LARGE = "too-large"
    NOT_MERGEABLE = "not-mergeable"


class PublishedEntryKind(enum.Enum):
    ABSENT = enum.auto()
    FILE = enum.auto()
    UNSUPPLIED = enum.auto()


@dataclass(frozen=True)
class PublishedEntry:
    kind: PublishedEntryKind
    data: bytes | None = None
    cause: UnsuppliedCause | None = None


def read_host_file(path: Path, budget: Budget) -> bytes:
    """Read a host-file definition with the safe file reader.

    A missing, symlinked, overlarge or unreadable file is
    ``definition-invalid`` naming the file; nothing of it runs.
    """
    try:
        return read_regular_file(
            path, root=path.parent, max_bytes=MAX_DEFINITION_BYTES, budget=budget
        )
    except FileNotFoundError as exc:
        raise HubRefusal(
            ReasonName.DEFINITION_INVALID,
            f"Definition file is missing: {path}",
            key=str(path),
            path=str(path),
        ) from exc
    except GitSafetyError as exc:
        if exc.cause is ReadRefusalCause.LIMIT_EXCEEDED:
            raise HubRefusal(
                ReasonName.DEFINITION_INVALID,
                f"Definition file is over {MAX_DEFINITION_BYTES} bytes: {path}",
                key=str(path),
                path=str(path),
            ) from exc
        raise HubRefusal(
            ReasonName.DEFINITION_INVALID,
            f"Definition file is unreadable: {path} ({exc})",
            key=str(path),
            path=str(path),
        ) from exc


class _Missing(Exception):
    """A tree entry that is not there."""


class _NotUsable(Exception):
    """A tree entry of the wrong kind."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _invalid(key: str, message: str) -> HubRefusal:
    return HubRefusal(ReasonName.DEFINITION_INVALID, message, key=key)


def _peel_to_commit(repository: BareRepository, wanted: ObjectId) -> ObjectId:
    """Follow annotated tags to the commit they point at."""
    current = wanted
    for _ in range(16):
        kind = repository.objects.kind(current)
        if kind is None:
            raise _Missing()
        if kind == ObjectKind.COMMIT:
            return current
        if kind != ObjectKind.TAG:
            raise _NotUsable(f"object is a {kind.value}, not a commit")
        current = parse_tag(repository.objects.read(current).data).oid
    raise _NotUsable("object is not a commit")


def _entry_at(
    repository: BareRepository, tree: ObjectId, name: bytes
) -> tuple[FileMode, ObjectId] | None:
    for item in parse_tree(repository.objects.read(tree).data):
        if item.name == name:
            return item.mode, item.oid
    return None


def _walk(
    repository: BareRepository, commit: ObjectId, parts: Sequence[str]
) -> tuple[FileMode, ObjectId]:
    found = repository.objects.read(commit)
    if found.kind != ObjectKind.COMMIT:
        raise _NotUsable(f"object is a {found.kind.value}, not a commit")
    tree = parse_commit(found.data).tree
    for part in parts[:-1]:
        entry = _entry_at(repository, tree, part.encode("utf-8"))
        if entry is None:
            raise _Missing()
        mode, oid = entry
        if mode != FileMode.TREE:
            raise _NotUsable(f"{part} is a {mode.name.lower()}, not a directory")
        tree = oid
    entry = _entry_at(repository, tree, parts[-1].encode("utf-8"))
    if entry is None:
        raise _Missing()
    return entry


def _commit_at(repository: BareRepository, commit: str) -> ObjectId:
    try:
        wanted = ObjectId(bytes.fromhex(commit))
    except ValueError as exc:
        raise _Missing() from exc
    return _peel_to_commit(repository, wanted)


def _convert(key: str, subject: str, over_bytes: int, exc: BaseException) -> HubRefusal:
    """Map a read failure to ``definition-invalid``; cancellations propagate."""
    if isinstance(exc, GitSafetyError):
        if exc.cause is ReadRefusalCause.CANCELLED:
            raise exc
        if (
            exc.cause is ReadRefusalCause.LIMIT_EXCEEDED
            and exc.detail == "budget exhausted"
        ):
            raise exc
        if exc.cause is ReadRefusalCause.LIMIT_EXCEEDED and exc.detail.startswith(
            "object exceeds"
        ):
            return _invalid(
                key, f"Definition file is over {over_bytes} bytes: {subject}"
            )
        if exc.cause is ReadRefusalCause.MISSING_OBJECT:
            return _invalid(key, f"Definition file is missing: {subject}")
        return _invalid(key, f"Definition entry is unreadable: {subject} ({exc})")
    if isinstance(exc, _Missing):
        return _invalid(key, f"Definition file is missing: {subject}")
    return _invalid(key, f"Definition entry is unusable: {subject} ({exc})")


def _open(repository: Path, max_bytes: int, budget: Budget | None) -> BareRepository:
    query = budget if budget is not None else Budget(60.0)
    return open_bare(
        repository,
        limits=Limits(max_object_bytes=max_bytes),
        budget=query,
    )


def _check_path_text(path: str) -> tuple[str, ...]:
    if path == "":
        raise _invalid(path, "Definition path is empty")
    parsed = PurePosixPath(path)
    if parsed.is_absolute() or ".." in parsed.parts:
        raise _invalid(path, f"Definition path escapes the repository: {path!r}")
    return parsed.parts


def read_file_at_commit(
    repository: Path,
    commit: str,
    path: str,
    *,
    max_bytes: int,
    budget: Budget | None = None,
) -> bytes:
    """Read one file at a commit of a Hub-owned repository.

    Only a regular file reads; a missing path, a symlink or gitlink, a
    tree, or a file over ``max_bytes`` is ``definition-invalid`` naming
    the path in ``key``.
    """
    parts = _check_path_text(path)
    try:
        with _open(repository, max_bytes, budget) as opened:
            peeled = _commit_at(opened, commit)
            mode, oid = _walk(opened, peeled, parts)
            if mode not in (FileMode.REGULAR, FileMode.EXECUTABLE):
                if mode in (FileMode.SYMLINK, FileMode.GITLINK):
                    kind = "symlink" if mode == FileMode.SYMLINK else "gitlink"
                    raise _NotUsable(f"{path} is a {kind}, not a file")
                raise _NotUsable(f"{path} is a {mode.name.lower()}, not a file")
            data = opened.objects.read(oid).data
    except (_Missing, _NotUsable, GitSafetyError) as exc:
        raise _convert(path, path, max_bytes, exc) from exc
    return data


def check_template_dirs(
    repository: Path,
    commit: str,
    templates: Sequence[PurePosixPath],
    *,
    budget: Budget | None = None,
) -> None:
    """Check every template is a directory tree at the commit.

    A template the commit does not carry as a tree, or that is a file,
    symlink or gitlink, is ``definition-invalid`` with key ``templates``
    naming it. Nothing is listed beyond the check and nothing is copied.
    """
    try:
        opened = _open(repository, MAX_DEFINITION_BYTES, budget)
    except GitSafetyError as exc:
        raise _convert("templates", "templates", MAX_DEFINITION_BYTES, exc) from exc
    with opened:
        try:
            peeled = _commit_at(opened, commit)
        except (_Missing, _NotUsable, GitSafetyError) as exc:
            raise _convert("templates", "templates", MAX_DEFINITION_BYTES, exc) from exc
        for template in templates:
            parts = template.parts
            if (
                not parts
                or template.is_absolute()
                or ".." in parts
                or any(part == "" for part in parts)
            ):
                raise _invalid(
                    "templates", f"Template escapes the repository: {template}"
                )
            try:
                mode, _oid = _walk(opened, peeled, parts)
            except (_Missing, _NotUsable, GitSafetyError) as exc:
                raise _convert(
                    "templates", str(template), MAX_DEFINITION_BYTES, exc
                ) from exc
            if mode in (FileMode.SYMLINK, FileMode.GITLINK):
                kind = "symlink" if mode == FileMode.SYMLINK else "gitlink"
                raise _invalid(
                    "templates",
                    f"Template is a {kind}, not a directory: {template}",
                )
            if mode != FileMode.TREE:
                raise _invalid(
                    "templates",
                    f"Template is a {mode.name.lower()}, not a directory: {template}",
                )


def _propagates(exc: BaseException) -> bool:
    return isinstance(exc, GitSafetyError) and (
        exc.cause is ReadRefusalCause.CANCELLED
        or (
            exc.cause is ReadRefusalCause.LIMIT_EXCEEDED
            and exc.detail == "budget exhausted"
        )
    )


def published_entry(
    repository: Path,
    commit: str,
    template: PurePosixPath,
    relative: PurePosixPath,
    *,
    budget: Budget,
) -> PublishedEntry:
    """Read one entry below a published template root at a commit.

    A missing component, or a blob where a directory is expected, is
    ABSENT (the next root may supply it); a symlink or gitlink at any
    component, a tree at the path, or an over-bound blob is
    UNSUPPLIED; a regular or executable blob within the bound is FILE.
    A commit the repository does not have, or a repository it cannot
    open, is UNSUPPLIED with UNREADABLE. Cancellation and budget
    exhaustion propagate.
    """
    parts = template.parts + relative.parts
    if not parts:
        return PublishedEntry(PublishedEntryKind.ABSENT)
    try:
        opened = _open(repository, MAX_DEFINITION_BYTES, budget)
    except GitSafetyError as exc:
        if _propagates(exc):
            raise
        return PublishedEntry(
            PublishedEntryKind.UNSUPPLIED, cause=UnsuppliedCause.UNREADABLE
        )
    with opened:
        try:
            peeled = _commit_at(opened, commit)
            tree_obj = opened.objects.read(peeled)
            if tree_obj.kind != ObjectKind.COMMIT:
                return PublishedEntry(
                    PublishedEntryKind.UNSUPPLIED, cause=UnsuppliedCause.UNREADABLE
                )
            tree = parse_commit(tree_obj.data).tree
            for part in parts[:-1]:
                entry = _entry_at(opened, tree, part.encode("utf-8"))
                if entry is None:
                    return PublishedEntry(PublishedEntryKind.ABSENT)
                mode, oid = entry
                if mode in (FileMode.SYMLINK, FileMode.GITLINK):
                    return PublishedEntry(
                        PublishedEntryKind.UNSUPPLIED, cause=UnsuppliedCause.SYMLINK
                    )
                if mode != FileMode.TREE:
                    return PublishedEntry(PublishedEntryKind.ABSENT)
                tree = oid
            entry = _entry_at(opened, tree, parts[-1].encode("utf-8"))
            if entry is None:
                return PublishedEntry(PublishedEntryKind.ABSENT)
            mode, oid = entry
            if mode in (FileMode.SYMLINK, FileMode.GITLINK):
                return PublishedEntry(
                    PublishedEntryKind.UNSUPPLIED, cause=UnsuppliedCause.SYMLINK
                )
            if mode == FileMode.TREE:
                return PublishedEntry(
                    PublishedEntryKind.UNSUPPLIED, cause=UnsuppliedCause.NOT_REGULAR
                )
            if mode not in (FileMode.REGULAR, FileMode.EXECUTABLE):
                return PublishedEntry(
                    PublishedEntryKind.UNSUPPLIED, cause=UnsuppliedCause.NOT_REGULAR
                )
            try:
                data = opened.objects.read(oid).data
            except GitSafetyError as exc:
                if _propagates(exc):
                    raise
                if (
                    exc.cause is ReadRefusalCause.LIMIT_EXCEEDED
                    and exc.detail.startswith("object exceeds")
                ):
                    return PublishedEntry(
                        PublishedEntryKind.UNSUPPLIED, cause=UnsuppliedCause.TOO_LARGE
                    )
                return PublishedEntry(
                    PublishedEntryKind.UNSUPPLIED, cause=UnsuppliedCause.UNREADABLE
                )
            if len(data) > MAX_DEFINITION_BYTES:
                return PublishedEntry(
                    PublishedEntryKind.UNSUPPLIED, cause=UnsuppliedCause.TOO_LARGE
                )
            return PublishedEntry(PublishedEntryKind.FILE, data=data)
        except (_Missing, _NotUsable, GitSafetyError) as exc:
            if _propagates(exc):
                raise
            return PublishedEntry(
                PublishedEntryKind.UNSUPPLIED, cause=UnsuppliedCause.UNREADABLE
            )
    return PublishedEntry(
        PublishedEntryKind.UNSUPPLIED, cause=UnsuppliedCause.UNREADABLE
    )
