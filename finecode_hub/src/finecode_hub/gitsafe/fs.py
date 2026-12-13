"""Safe file access under a repository root.

Every read below a repository uses ``lstat`` semantics: no symlink is
followed in any path component below the root, and only regular files are
opened, so a FIFO, socket or device can never block the Hub.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

from .errors import GitSafetyError, ReadRefusalCause
from .limits import Budget


def check_within(root: Path, path: Path) -> None:
    """Refuse a path that is not the root or below it."""
    try:
        _ = path.relative_to(root)
    except ValueError:
        raise GitSafetyError(
            ReadRefusalCause.UNSAFE_PATH, path, "path escapes the repository"
        ) from None


def safe_lstat(root: Path, path: Path, budget: Budget) -> os.stat_result:
    """``lstat`` a path after verifying every component below the root.

    A symlink in any component is refused; a missing path raises
    ``FileNotFoundError`` so callers can treat absence as absence.
    """
    budget.check()
    check_within(root, path)
    parts = path.relative_to(root).parts
    if not parts:
        try:
            return os.lstat(root)
        except OSError as exc:
            raise GitSafetyError(
                ReadRefusalCause.IO_ERROR, root, f"cannot stat: {exc}"
            ) from exc
    current = root
    entry = os.lstat(root)
    for part in parts:
        current = current / part
        try:
            entry = os.lstat(current)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise GitSafetyError(
                ReadRefusalCause.IO_ERROR, current, f"cannot stat: {exc}"
            ) from exc
        if stat.S_ISLNK(entry.st_mode):
            raise GitSafetyError(
                ReadRefusalCause.UNSAFE_PATH,
                current,
                "symlink in repository path",
            )
    return entry


def read_regular_file(
    path: Path, *, root: Path, max_bytes: int, budget: Budget
) -> bytes:
    """Read a regular file below the root, bounded by ``max_bytes``."""
    entry = safe_lstat(root, path, budget)
    if not stat.S_ISREG(entry.st_mode):
        raise GitSafetyError(ReadRefusalCause.UNSAFE_PATH, path, "not a regular file")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise GitSafetyError(
                ReadRefusalCause.UNSAFE_PATH, path, "symlink in repository path"
            ) from exc
        if exc.errno == errno.ENOENT:
            raise FileNotFoundError(exc.errno, exc.strerror, str(path)) from exc
        raise GitSafetyError(
            ReadRefusalCause.IO_ERROR, path, f"cannot open: {exc}"
        ) from exc
    chunks: list[bytes] = []
    total = 0
    with os.fdopen(fd, "rb") as handle:
        while True:
            budget.check()
            try:
                chunk = handle.read(65536)
            except OSError as exc:
                raise GitSafetyError(
                    ReadRefusalCause.IO_ERROR, path, f"cannot read: {exc}"
                ) from exc
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise GitSafetyError(
                    ReadRefusalCause.LIMIT_EXCEEDED,
                    path,
                    f"file exceeds {max_bytes} bytes",
                )
            chunks.append(chunk)
    return b"".join(chunks)


def child_names(directory: Path, *, root: Path, budget: Budget) -> list[str]:
    """Names directly inside a directory below the root, without following it."""
    entry = safe_lstat(root, directory, budget)
    if not stat.S_ISDIR(entry.st_mode):
        raise GitSafetyError(ReadRefusalCause.CORRUPT, directory, "not a directory")
    try:
        return sorted(os.listdir(directory))
    except OSError as exc:
        raise GitSafetyError(
            ReadRefusalCause.IO_ERROR, directory, f"cannot list: {exc}"
        ) from exc
