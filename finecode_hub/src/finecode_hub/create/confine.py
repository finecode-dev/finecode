"""Confined writes below a wrapper, through directory descriptors."""

from __future__ import annotations

import contextlib
import enum
import errno
import os
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Self


class WriteFailureCause(enum.StrEnum):
    ENTRY_EXISTS = "entry-exists"
    SYMLINK = "symlink"
    NOT_MADE_HERE = "not-made-here"
    IO_ERROR = "io-error"
    FILE_CHANGED = "file-changed"
    STORE_UNREADABLE = "store-unreadable"
    STORE_EMPTY = "store-empty"


class CreateWriteFailed(Exception):
    """A confined write was refused, naming the path and cause."""

    def __init__(self, path: Path, cause: WriteFailureCause, detail: str = "") -> None:
        super().__init__(f"{path}: {cause.value}" + (f" ({detail})" if detail else ""))
        self.path = path
        self.cause = cause
        self.detail = detail


@dataclass(frozen=True)
class DirIdentity:
    device: int
    inode: int


def _identity_of(entry: os.stat_result) -> DirIdentity:
    return DirIdentity(device=entry.st_dev, inode=entry.st_ino)


class ConfinedTree:
    """Writes through descriptors of directories this tree made."""

    def __init__(self, wrapper: Path, root_fd: int) -> None:
        self._wrapper = wrapper
        self._fds: dict[PurePosixPath, int] = {PurePosixPath("."): root_fd}
        self._made: set[PurePosixPath] = set()

    @classmethod
    def open(cls, wrapper: Path, identity: DirIdentity) -> ConfinedTree:
        try:
            entry = os.lstat(wrapper)
        except OSError as exc:
            raise CreateWriteFailed(
                wrapper, WriteFailureCause.IO_ERROR, str(exc)
            ) from exc
        if stat.S_ISLNK(entry.st_mode):
            raise CreateWriteFailed(
                wrapper, WriteFailureCause.SYMLINK, "wrapper is a symlink"
            )
        if _identity_of(entry) != identity:
            raise CreateWriteFailed(
                wrapper, WriteFailureCause.NOT_MADE_HERE, "wrapper identity differs"
            )
        try:
            fd = os.open(wrapper, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            cause = (
                WriteFailureCause.SYMLINK
                if exc.errno == errno.ELOOP
                else WriteFailureCause.IO_ERROR
            )
            raise CreateWriteFailed(wrapper, cause, str(exc)) from exc
        if _identity_of(os.fstat(fd)) != identity:
            os.close(fd)
            raise CreateWriteFailed(
                wrapper, WriteFailureCause.NOT_MADE_HERE, "wrapper identity differs"
            )
        return cls(wrapper, fd)

    @property
    def root(self) -> Path:
        """The wrapper directory this tree writes below."""
        return self._wrapper

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        for fd in self._fds.values():
            with contextlib.suppress(OSError):
                os.close(fd)
        self._fds.clear()

    def _fail(
        self, relative: PurePosixPath, cause: WriteFailureCause, detail: str = ""
    ) -> CreateWriteFailed:
        return CreateWriteFailed(self._wrapper / relative, cause, detail)

    def _parent_fd(self, relative: PurePosixPath) -> tuple[int, PurePosixPath]:
        parent = relative.parent
        if str(parent) == ".":
            return self._fds[PurePosixPath(".")], parent
        if parent not in self._made:
            raise self._fail(
                parent,
                WriteFailureCause.NOT_MADE_HERE,
                "parent directory was not made here",
            )
        return self._fds[parent], parent

    def make_dir(self, relative: PurePosixPath) -> None:
        """Make each missing component; accept only directories made here."""
        parts = relative.parts
        prefix = PurePosixPath(".")
        for part in parts:
            current = prefix / part if str(prefix) != "." else PurePosixPath(part)
            if current in self._made:
                prefix = current
                continue
            parent_fd = self._fds[prefix]
            try:
                os.mkdir(part, 0o755, dir_fd=parent_fd)
            except FileExistsError as exists_exc:
                try:
                    entry = os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
                except OSError as exc:
                    raise self._fail(
                        current, WriteFailureCause.IO_ERROR, str(exc)
                    ) from exc
                if stat.S_ISLNK(entry.st_mode):
                    raise self._fail(
                        current,
                        WriteFailureCause.SYMLINK,
                        "symlink in place of a directory",
                    ) from exists_exc
                if not stat.S_ISDIR(entry.st_mode):
                    raise self._fail(
                        current, WriteFailureCause.ENTRY_EXISTS, "entry exists"
                    ) from exists_exc
                raise self._fail(
                    current,
                    WriteFailureCause.NOT_MADE_HERE,
                    "directory was not made here",
                ) from exists_exc
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise self._fail(
                        current, WriteFailureCause.SYMLINK, str(exc)
                    ) from exc
                raise self._fail(current, WriteFailureCause.IO_ERROR, str(exc)) from exc
            try:
                fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
                )
            except OSError as exc:
                raise self._fail(current, WriteFailureCause.IO_ERROR, str(exc)) from exc
            try:
                os.fchmod(fd, 0o755)
            except OSError as exc:
                os.close(fd)
                raise self._fail(current, WriteFailureCause.IO_ERROR, str(exc)) from exc
            self._fds[current] = fd
            self._made.add(current)
            prefix = current

    def write_file(self, relative: PurePosixPath, data: bytes) -> None:
        """Create a file exclusively at mode 0o644 with every byte."""
        parent_fd, _parent = self._parent_fd(relative)
        name = relative.name
        try:
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o644,
                dir_fd=parent_fd,
            )
        except FileExistsError as exc:
            raise self._fail(
                relative, WriteFailureCause.ENTRY_EXISTS, "entry exists"
            ) from exc
        except OSError as exc:
            cause = (
                WriteFailureCause.SYMLINK
                if exc.errno == errno.ELOOP
                else WriteFailureCause.IO_ERROR
            )
            raise self._fail(relative, cause, str(exc)) from exc
        try:
            os.fchmod(fd, 0o644)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
        except OSError as exc:
            raise self._fail(relative, WriteFailureCause.IO_ERROR, str(exc)) from exc
        finally:
            os.close(fd)

    def make_symlink(self, relative: PurePosixPath, target: str) -> None:
        """Create a symlink exclusively; the target is never entered."""
        parent_fd, _parent = self._parent_fd(relative)
        try:
            os.symlink(target, relative.name, dir_fd=parent_fd)
        except FileExistsError as exc:
            raise self._fail(
                relative, WriteFailureCause.ENTRY_EXISTS, "entry exists"
            ) from exc
        except OSError as exc:
            raise self._fail(relative, WriteFailureCause.IO_ERROR, str(exc)) from exc


def _remove_contents(fd: int, path: Path) -> None:
    try:
        names = os.listdir(fd)
    except OSError as exc:
        raise CreateWriteFailed(path, WriteFailureCause.IO_ERROR, str(exc)) from exc
    for name in names:
        child = path / name
        try:
            entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError as exc:
            raise CreateWriteFailed(
                child, WriteFailureCause.IO_ERROR, str(exc)
            ) from exc
        if stat.S_ISDIR(entry.st_mode) and not stat.S_ISLNK(entry.st_mode):
            try:
                sub_fd = os.open(
                    name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
                )
            except OSError as exc:
                raise CreateWriteFailed(
                    child, WriteFailureCause.IO_ERROR, str(exc)
                ) from exc
            try:
                _remove_contents(sub_fd, child)
            finally:
                os.close(sub_fd)
            try:
                os.rmdir(name, dir_fd=fd)
            except OSError as exc:
                raise CreateWriteFailed(
                    child, WriteFailureCause.IO_ERROR, str(exc)
                ) from exc
        else:
            try:
                os.unlink(name, dir_fd=fd)
            except OSError as exc:
                raise CreateWriteFailed(
                    child, WriteFailureCause.IO_ERROR, str(exc)
                ) from exc


def remove_wrapper(wrapper: Path, identity: DirIdentity) -> None:
    """Delete the wrapper's tree through descriptors, following nothing.

    A symlink inside is unlinked, never entered. A wrapper that is a
    symlink, or whose identity differs, is refused deleting nothing.
    """
    try:
        entry = os.lstat(wrapper)
    except OSError as exc:
        raise CreateWriteFailed(wrapper, WriteFailureCause.IO_ERROR, str(exc)) from exc
    if stat.S_ISLNK(entry.st_mode):
        raise CreateWriteFailed(
            wrapper, WriteFailureCause.SYMLINK, "wrapper is a symlink"
        )
    if _identity_of(entry) != identity:
        raise CreateWriteFailed(
            wrapper, WriteFailureCause.NOT_MADE_HERE, "wrapper identity differs"
        )
    try:
        fd = os.open(wrapper, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        cause = (
            WriteFailureCause.SYMLINK
            if exc.errno == errno.ELOOP
            else WriteFailureCause.IO_ERROR
        )
        raise CreateWriteFailed(wrapper, cause, str(exc)) from exc
    try:
        if _identity_of(os.fstat(fd)) != identity:
            raise CreateWriteFailed(
                wrapper, WriteFailureCause.NOT_MADE_HERE, "wrapper identity differs"
            )
        _remove_contents(fd, wrapper)
    finally:
        os.close(fd)
    try:
        entry = os.lstat(wrapper)
    except OSError as exc:
        raise CreateWriteFailed(wrapper, WriteFailureCause.IO_ERROR, str(exc)) from exc
    if stat.S_ISLNK(entry.st_mode) or _identity_of(entry) != identity:
        raise CreateWriteFailed(
            wrapper, WriteFailureCause.NOT_MADE_HERE, "wrapper changed during removal"
        )
    try:
        os.rmdir(wrapper)
    except OSError as exc:
        raise CreateWriteFailed(wrapper, WriteFailureCause.IO_ERROR, str(exc)) from exc
