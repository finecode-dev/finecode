"""Copying reachable objects from a clone into a Hub-owned repository.

Only the commits, trees, blobs and annotated tags reachable from the
given tips are copied, each verified against its name; gitlinks are never
followed. Every object lands atomically and only after everything it
references is already there, so an interrupted copy is finished by a
rerun and temporaries never survive an exit.
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import zlib
from collections.abc import Iterable
from pathlib import Path

from .errors import GitSafetyError, ReadRefusalCause
from .limits import Budget
from .objects import FileMode, ObjectId, ObjectKind, parse_commit, parse_tag, parse_tree
from .repository import Repository


def _require_objects_dir(destination: Path, budget: Budget) -> Path:
    """The destination's object directory, never through a symlink."""
    budget.check()
    objects_dir = destination / "objects"
    try:
        entry = os.lstat(objects_dir)
    except FileNotFoundError as exc:
        raise GitSafetyError(
            ReadRefusalCause.NOT_A_REPOSITORY, objects_dir, "not a repository"
        ) from exc
    except OSError as exc:
        raise GitSafetyError(
            ReadRefusalCause.IO_ERROR, objects_dir, f"cannot stat: {exc}"
        ) from exc
    if stat.S_ISLNK(entry.st_mode):
        raise GitSafetyError(
            ReadRefusalCause.UNSAFE_PATH, objects_dir, "symlink in repository path"
        )
    if not stat.S_ISDIR(entry.st_mode):
        raise GitSafetyError(
            ReadRefusalCause.NOT_A_REPOSITORY, objects_dir, "not a repository"
        )
    return objects_dir


def _present(objects_dir: Path, oid: bytes) -> bool:
    """Whether the destination already holds a regular object file."""
    name = oid.hex()
    try:
        entry = os.lstat(objects_dir / name[:2] / name[2:])
    except OSError:
        return False
    return stat.S_ISREG(entry.st_mode) and not stat.S_ISLNK(entry.st_mode)


def _references(kind: ObjectKind, data: bytes) -> list[bytes]:
    """Every object id this object directly references, gitlinks excluded."""
    if kind is ObjectKind.COMMIT:
        links = parse_commit(data)
        return [bytes(links.tree), *(bytes(parent) for parent in links.parents)]
    if kind is ObjectKind.TREE:
        return [
            bytes(item.oid)
            for item in parse_tree(data)
            if item.mode is not FileMode.GITLINK
        ]
    if kind is ObjectKind.TAG:
        target = parse_tag(data)
        if target.kind in (
            ObjectKind.COMMIT,
            ObjectKind.TREE,
            ObjectKind.BLOB,
            ObjectKind.TAG,
        ):
            return [bytes(target.oid)]
        return []
    return []


def copy_reachable(
    source: Repository,
    destination: Path,
    tips: Iterable[ObjectId],
    *,
    budget: Budget,
) -> int:
    """Copy the tips' closure into a Hub-owned repository; returns new objects."""
    budget.check()
    objects_dir = _require_objects_dir(destination, budget)
    written = 0
    pending: list[tuple[bytes, bool]] = [(bytes(tip), False) for tip in tips]
    done: set[bytes] = set()
    staging = Path(tempfile.mkdtemp(prefix="copy-", dir=str(objects_dir)))
    try:
        while pending:
            budget.check()
            oid, ready = pending.pop()
            if oid in done or _present(objects_dir, oid):
                done.add(oid)
                continue
            found = source.objects.read(ObjectId(oid))
            if not ready:
                pending.append((oid, True))
                pending.extend(
                    (reference, False)
                    for reference in _references(found.kind, found.data)
                    if reference not in done and not _present(objects_dir, reference)
                )
                continue
            done.add(oid)
            raw = (
                found.kind.value.encode("ascii")
                + b" "
                + str(len(found.data)).encode("ascii")
                + b"\0"
                + found.data
            )
            name = oid.hex()
            fanout = objects_dir / name[:2]
            try:
                fanout.mkdir(exist_ok=True)
            except OSError as exc:
                raise GitSafetyError(
                    ReadRefusalCause.IO_ERROR, fanout, f"cannot write: {exc}"
                ) from exc
            staged = staging / name
            try:
                with open(staged, "wb") as handle:
                    _ = handle.write(zlib.compress(raw))
            except OSError as exc:
                raise GitSafetyError(
                    ReadRefusalCause.IO_ERROR, staged, f"cannot write: {exc}"
                ) from exc
            try:
                os.replace(staged, fanout / name[2:])
            except OSError as exc:
                raise GitSafetyError(
                    ReadRefusalCause.IO_ERROR, fanout, f"cannot write: {exc}"
                ) from exc
            written += 1
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return written
