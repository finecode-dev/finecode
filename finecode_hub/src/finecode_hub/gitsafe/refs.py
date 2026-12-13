"""Reading refs and HEAD without following anything untrusted.

Ref names stay bytes end to end, loose refs win over packed ones, and
symbolic refs resolve with a depth bound. Anything that cannot be read or
resolved fails with a named cause.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .errors import GitSafetyError, ReadRefusalCause
from .fs import child_names, read_regular_file, safe_lstat
from .limits import Budget, Limits
from .objects import ObjectId
from .repository import Repository

_MAX_SYMREF_DEPTH = 5


@dataclass(frozen=True)
class Refs:
    head_symref: bytes | None
    head: ObjectId | None
    refs: Mapping[bytes, ObjectId]


def _is_valid_ref_name(name: bytes) -> bool:
    """Whether a ref name satisfies git's ref-name rules."""
    if (
        not name
        or name[:1] == b"/"
        or name[-1:] == b"/"
        or b"//" in name
        or name == b"@"
        or b"@{" in name
        or b".." in name
        or name.endswith(b".lock")
    ):
        return False
    for part in name.split(b"/"):
        if not part or part[:1] == b".":
            return False
    return all(
        byte > 0x20 and byte != 0x7F and bytes((byte,)) not in b"~^:?*[\\"
        for byte in name
    )


def _looks_like_sha(value: bytes) -> bool:
    return len(value) == 40 and all(char in b"0123456789abcdefABCDEF" for char in value)


def _join_bytes(git_dir: Path, name: bytes) -> Path:
    """Join a byte ref name below the git directory."""
    path = git_dir
    for part in name.split(b"/"):
        path = path / os.fsdecode(part)
    return path


def _resolve_ref(
    git_dir: Path,
    name: bytes,
    packed: Mapping[bytes, ObjectId],
    *,
    limits: Limits,
    budget: Budget,
) -> ObjectId | None:
    """Resolve a ref through loose files, then packed refs; None when dangling."""
    current = name
    for _ in range(_MAX_SYMREF_DEPTH + 1):
        if not _is_valid_ref_name(current):
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, git_dir, f"invalid ref name {current!r}"
            )
        try:
            raw = read_regular_file(
                _join_bytes(git_dir, current),
                root=git_dir,
                max_bytes=limits.max_metadata_bytes,
                budget=budget,
            )
        except FileNotFoundError:
            return packed.get(current)
        text = raw.strip()
        if text.startswith(b"ref: "):
            current = text[5:].strip()
            continue
        if _looks_like_sha(text):
            return ObjectId(bytes.fromhex(text.decode("ascii")))
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, git_dir, f"malformed ref {current!r}"
        )
    raise GitSafetyError(ReadRefusalCause.CORRUPT, git_dir, f"ref cycle at {name!r}")


def _read_head(
    git_dir: Path,
    packed: Mapping[bytes, ObjectId],
    *,
    limits: Limits,
    budget: Budget,
) -> tuple[bytes | None, ObjectId | None]:
    """Read HEAD: a symref and its target, or a detached id, or unborn."""
    try:
        raw = read_regular_file(
            git_dir / "HEAD",
            root=git_dir,
            max_bytes=limits.max_metadata_bytes,
            budget=budget,
        )
    except FileNotFoundError:
        return None, None
    text = raw.strip()
    if text.startswith(b"ref: "):
        target = text[5:].strip()
        if not _is_valid_ref_name(target):
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, git_dir, f"invalid HEAD target {target!r}"
            )
        return target, _resolve_ref(
            git_dir, target, packed, limits=limits, budget=budget
        )
    if _looks_like_sha(text):
        return None, ObjectId(bytes.fromhex(text.decode("ascii")))
    raise GitSafetyError(ReadRefusalCause.CORRUPT, git_dir, "malformed HEAD")


def _read_packed_refs(
    git_dir: Path, *, limits: Limits, budget: Budget
) -> dict[bytes, ObjectId]:
    """Read packed refs; loose files read later win."""
    found: dict[bytes, ObjectId] = {}
    try:
        packed = read_regular_file(
            git_dir / "packed-refs",
            root=git_dir,
            max_bytes=limits.max_metadata_bytes,
            budget=budget,
        )
    except FileNotFoundError:
        return found
    for line in packed.split(b"\n"):
        budget.check()
        if not line or line.startswith(b"#"):
            continue
        if line.startswith(b"^"):
            if not _looks_like_sha(line[1:]):
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT, git_dir, "malformed packed-refs"
                )
            continue
        sha, separator, name = line.partition(b" ")
        if not separator or not _looks_like_sha(sha) or not _is_valid_ref_name(name):
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, git_dir, "malformed packed-refs"
            )
        found[name] = ObjectId(bytes.fromhex(sha.decode("ascii")))
    return found


def _read_loose_refs(
    git_dir: Path,
    packed: Mapping[bytes, ObjectId],
    into: dict[bytes, ObjectId],
    *,
    limits: Limits,
    budget: Budget,
) -> None:
    """Overlay loose refs over packed ones."""
    try:
        top = child_names(git_dir / "refs", root=git_dir, budget=budget)
    except FileNotFoundError:
        return
    stack = [b"refs/" + os.fsencode(name) for name in top]
    while stack:
        budget.check()
        rel = stack.pop()
        path = _join_bytes(git_dir, rel)
        try:
            entry = safe_lstat(git_dir, path, budget)
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(entry.st_mode):
            try:
                children = child_names(path, root=git_dir, budget=budget)
            except FileNotFoundError:
                continue
            stack.extend(rel + b"/" + os.fsencode(child) for child in children)
            continue
        if not _is_valid_ref_name(rel):
            raise GitSafetyError(ReadRefusalCause.CORRUPT, path, "invalid ref name")
        raw = read_regular_file(
            path,
            root=git_dir,
            max_bytes=limits.max_metadata_bytes,
            budget=budget,
        )
        text = raw.strip()
        if text.startswith(b"ref: "):
            resolved = _resolve_ref(
                git_dir, text[5:].strip(), packed, limits=limits, budget=budget
            )
            if resolved is None:
                continue
            into[rel] = resolved
        elif _looks_like_sha(text):
            into[rel] = ObjectId(bytes.fromhex(text.decode("ascii")))
        else:
            raise GitSafetyError(ReadRefusalCause.CORRUPT, path, "malformed ref")


def read_refs(repo: Repository) -> Refs:
    """Read HEAD and every ref of a repository."""
    budget: Budget = repo._budget
    limits: Limits = repo._limits
    budget.check()
    packed: dict[bytes, ObjectId]
    try:
        packed = _read_packed_refs(repo.git_dir, limits=limits, budget=budget)
    except FileNotFoundError:
        packed = {}
    head_symref, head = _read_head(repo.git_dir, packed, limits=limits, budget=budget)
    found: dict[bytes, ObjectId] = dict(packed)
    _read_loose_refs(repo.git_dir, packed, found, limits=limits, budget=budget)
    return Refs(head_symref, head, found)
