"""Opening bare repositories without following anything untrusted.

The repository's own config is parsed here, once, into a module-private
value; no other module reads config. Includes are not followed, and any
extension outside the accepted set refuses the repository.
"""

from __future__ import annotations

import enum
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Self

from .errors import GitSafetyError, ReadRefusalCause
from .fs import read_regular_file
from .limits import Budget, Limits
from .objects import ObjectDatabase


class _Extension(enum.Enum):
    """Every config extension the Hub accepts, and nothing else."""

    NOOP = "noop"
    OBJECTFORMAT = "objectformat"
    REFSTORAGE = "refstorage"
    WORKTREECONFIG = "worktreeconfig"
    PRECIOUSOBJECTS = "preciousobjects"
    RELATIVEWORKTREES = "relativeworktrees"


def _join_continued(data: bytes) -> list[bytes]:
    """Split into lines, joining backslash continuations."""
    lines: list[bytes] = []
    pending = b""
    for raw in data.split(b"\n"):
        stripped = raw.strip()
        trailing = len(stripped) - len(stripped.rstrip(b"\\"))
        if trailing % 2 == 1:
            pending += stripped[:-1]
            continue
        pending += stripped
        lines.append(pending)
        pending = b""
    if pending:
        lines.append(pending)
    return lines


def _unescape(value: bytes) -> bytes:
    escapes = {b"\\": b"\\", b'"': b'"', b"n": b"\n", b"t": b"\t", b"b": b"\b"}
    out = bytearray()
    iterator = iter(range(len(value)))
    for pos in iterator:
        char = value[pos : pos + 1]
        if char == b"\\" and pos + 1 < len(value):
            out += escapes.get(value[pos + 1 : pos + 2], value[pos + 1 : pos + 2])
            _ = next(iterator, None)
        else:
            out += char
    return bytes(out)


def _parse_config(
    data: bytes, path: Path
) -> dict[tuple[bytes, bytes | None], dict[bytes, bytes]]:
    """Parse git config syntax; anything unparsable is corrupt."""
    sections: dict[tuple[bytes, bytes | None], dict[bytes, bytes]] = {}
    current: tuple[bytes, bytes | None] | None = None
    try:
        for line in _join_continued(data):
            if not line or line[:1] in (b"#", b";"):
                continue
            if line[:1] == b"[":
                if not line.endswith(b"]"):
                    raise ValueError("malformed section header")
                inner = line[1:-1].strip()
                if b'"' in inner:
                    name, _, quoted = inner.partition(b'"')
                    name = name.strip().lower()
                    if not quoted.endswith(b'"'):
                        raise ValueError("malformed subsection")
                    _ = sections.setdefault((name, _unescape(quoted[:-1])), {})
                    current = (name, _unescape(quoted[:-1]))
                else:
                    name = inner.lower()
                    if not name or b" " in name or b"\t" in name:
                        raise ValueError("malformed section header")
                    _ = sections.setdefault((name, None), {})
                    current = (name, None)
                continue
            if current is None:
                raise ValueError("key outside any section")
            if b"=" in line:
                key, _, value = line.partition(b"=")
                key = key.strip().lower()
                value = value.strip()
                if value[:1] == b'"':
                    if len(value) < 2 or not value.endswith(b'"'):
                        raise ValueError("malformed quoted value")
                    value = _unescape(value[1:-1])
                else:
                    for marker in (b" ;", b"\t;", b" #", b"\t#"):
                        cut, found, _ = value.partition(marker)
                        if found:
                            value = cut.strip()
                            break
            else:
                key, value = line.strip().lower(), b"true"
            if not key or b" " in key or b"\t" in key:
                raise ValueError("malformed key")
            sections[current][key] = value
    except (ValueError, IndexError) as exc:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, path, f"malformed config: {exc}"
        ) from exc
    return sections


def _validate_config(
    sections: dict[tuple[bytes, bytes | None], dict[bytes, bytes]], path: Path
) -> None:
    """Refuse formats the reader cannot serve: sha256, reftable, partial."""
    for section, _subsection in sections:
        if section in (b"include", b"includeif"):
            raise GitSafetyError(
                ReadRefusalCause.UNSUPPORTED_FORMAT,
                path,
                "config includes are not followed",
            )
    core = sections.get((b"core", None), {})
    try:
        version = int(core.get(b"repositoryformatversion", b"0"))
    except ValueError as exc:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, path, f"malformed repository version: {exc}"
        ) from exc
    if version < 0:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, path, "malformed repository version"
        )
    if version > 1:
        raise GitSafetyError(
            ReadRefusalCause.UNSUPPORTED_FORMAT,
            path,
            f"unsupported repository version {version}",
        )
    extensions = sections.get((b"extensions", None), {})
    for name, value in extensions.items():
        try:
            member = _Extension(name.decode("ascii").lower())
        except (ValueError, UnicodeDecodeError) as exc:
            raise GitSafetyError(
                ReadRefusalCause.UNSUPPORTED_FORMAT,
                path,
                f"unsupported extension {name!r}",
            ) from exc
        if member is _Extension.OBJECTFORMAT and value.lower() != b"sha1":
            raise GitSafetyError(
                ReadRefusalCause.UNSUPPORTED_FORMAT,
                path,
                f"unsupported object format {value!r}",
            )
        if member is _Extension.REFSTORAGE and value.lower() != b"files":
            raise GitSafetyError(
                ReadRefusalCause.UNSUPPORTED_FORMAT,
                path,
                f"unsupported ref storage {value!r}",
            )


class Repository:
    """One git directory with a verified object database."""

    def __init__(
        self,
        git_dir: Path,
        limits: Limits,
        budget: Budget,
        alternates: Sequence[ObjectDatabase] = (),
    ) -> None:
        self.git_dir = git_dir
        self.objects = ObjectDatabase(
            objects_dir=git_dir / "objects",
            limits=limits,
            budget=budget,
            alternates=alternates,
        )
        self._limits = limits
        self._budget = budget

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class BareRepository(Repository):
    """A bare git directory: objects and refs, no worktree."""


@dataclass(frozen=True)
class PathMapping:
    """How the workspace's boundary spells a host path."""

    inside: PurePosixPath
    host: Path


class Clone(Repository):
    """A worktree with its git directory, reading its stated store."""

    def __init__(
        self,
        git_dir: Path,
        worktree: Path,
        limits: Limits,
        budget: Budget,
        alternates: Sequence[ObjectDatabase] = (),
    ) -> None:
        super().__init__(git_dir, limits, budget, alternates)
        self.worktree = worktree


def _require_dir(path: Path, missing_cause: ReadRefusalCause) -> None:
    try:
        entry = os.lstat(path)
    except FileNotFoundError as exc:
        raise GitSafetyError(missing_cause, path, "not a repository") from exc
    except OSError as exc:
        raise GitSafetyError(
            ReadRefusalCause.IO_ERROR, path, f"cannot stat: {exc}"
        ) from exc
    if stat.S_ISLNK(entry.st_mode):
        raise GitSafetyError(
            ReadRefusalCause.UNSAFE_PATH, path, "symlink in repository path"
        )
    if not stat.S_ISDIR(entry.st_mode):
        raise GitSafetyError(
            ReadRefusalCause.UNSUPPORTED_FORMAT,
            path,
            "separate git directories are not supported",
        )


def _validate_git_dir(git_dir: Path, *, limits: Limits, budget: Budget) -> None:
    """Validate the objects, config and completeness of a git directory."""
    objects_dir = git_dir / "objects"
    _require_dir(objects_dir, ReadRefusalCause.NOT_A_REPOSITORY)
    config_path = git_dir / "config"
    try:
        config_bytes = read_regular_file(
            config_path,
            root=git_dir,
            max_bytes=limits.max_metadata_bytes,
            budget=budget,
        )
    except FileNotFoundError as exc:
        raise GitSafetyError(
            ReadRefusalCause.NOT_A_REPOSITORY, config_path, "not a repository"
        ) from exc
    _validate_config(_parse_config(config_bytes, config_path), config_path)
    if os.path.lexists(git_dir / "shallow"):
        raise GitSafetyError(
            ReadRefusalCause.UNSUPPORTED_FORMAT,
            git_dir,
            "shallow repositories are not supported",
        )


def open_bare(git_dir: Path, *, limits: Limits, budget: Budget) -> BareRepository:
    """Open a bare repository or git directory for verified reads."""
    budget.check()
    _require_dir(git_dir, ReadRefusalCause.NOT_A_REPOSITORY)
    _validate_git_dir(git_dir, limits=limits, budget=budget)
    return BareRepository(git_dir, limits, budget)


def _entry_points_at_store(
    entry: str,
    *,
    git_dir: Path,
    store_objects: Path,
    mappings: Sequence[PathMapping],
) -> bool:
    """Whether an alternates entry spells the store it was given."""
    want = os.path.realpath(store_objects)
    if entry.startswith("/"):
        for mapping in mappings:
            try:
                relative = PurePosixPath(entry).relative_to(mapping.inside)
            except ValueError:
                continue
            candidate = mapping.host.joinpath(*relative.parts)
            if os.path.realpath(candidate) == want:
                return True
        return os.path.realpath(entry) == want
    candidate = os.path.join(str(git_dir / "objects"), entry)
    return os.path.realpath(candidate) == want


def open_clone(
    worktree: Path,
    *,
    store: Path,
    mappings: Sequence[PathMapping] = (),
    limits: Limits,
    budget: Budget,
) -> Clone:
    """Open a worktree whose alternate is the stated store, or no alternate."""
    budget.check()
    try:
        worktree_entry = os.lstat(worktree)
    except FileNotFoundError as exc:
        raise GitSafetyError(
            ReadRefusalCause.NOT_A_REPOSITORY, worktree, "not a repository"
        ) from exc
    except OSError as exc:
        raise GitSafetyError(
            ReadRefusalCause.IO_ERROR, worktree, f"cannot stat: {exc}"
        ) from exc
    if stat.S_ISLNK(worktree_entry.st_mode):
        raise GitSafetyError(
            ReadRefusalCause.UNSAFE_PATH, worktree, "symlink in repository path"
        )
    if not stat.S_ISDIR(worktree_entry.st_mode):
        raise GitSafetyError(
            ReadRefusalCause.NOT_A_REPOSITORY, worktree, "not a repository"
        )
    git_dir = worktree / ".git"
    _require_dir(git_dir, ReadRefusalCause.NOT_A_REPOSITORY)
    _validate_git_dir(git_dir, limits=limits, budget=budget)
    store_objects = store / "objects"
    _require_dir(store_objects, ReadRefusalCause.NOT_A_REPOSITORY)
    alternates_path = git_dir / "objects" / "info" / "alternates"
    try:
        alternates_bytes = read_regular_file(
            alternates_path,
            root=git_dir,
            max_bytes=limits.max_metadata_bytes,
            budget=budget,
        )
    except FileNotFoundError:
        return Clone(git_dir, worktree, limits, budget)
    for raw_line in alternates_bytes.split(b"\n"):
        entry = os.fsdecode(raw_line).strip()
        if not entry:
            continue
        if not _entry_points_at_store(
            entry,
            git_dir=git_dir,
            store_objects=store_objects,
            mappings=mappings,
        ):
            raise GitSafetyError(
                ReadRefusalCause.FOREIGN_ALTERNATE,
                alternates_path,
                f"alternate is not the store: {entry}",
            )
    chain_path = store_objects / "info" / "alternates"
    try:
        chain_bytes = read_regular_file(
            chain_path,
            root=store,
            max_bytes=limits.max_metadata_bytes,
            budget=budget,
        )
    except FileNotFoundError:
        chain_bytes = None
    if chain_bytes is not None and chain_bytes.strip():
        raise GitSafetyError(
            ReadRefusalCause.FOREIGN_ALTERNATE,
            chain_path,
            "the store itself borrows objects",
        )
    store_database = ObjectDatabase(
        objects_dir=store_objects, limits=limits, budget=budget
    )
    return Clone(git_dir, worktree, limits, budget, (store_database,))
