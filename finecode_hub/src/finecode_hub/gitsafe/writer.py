"""Writing into Hub-owned stores without running git on them.

Packs land by rename, pack before index, so git never sees a partial
pack. Refs update under git's own lock files with compare-and-swap, and
the reflog records every update as git does for a store. No symlink in
the store is ever followed, and hooks and config are never read.
"""

from __future__ import annotations

import contextlib
import enum
import errno
import os
import stat
import time
from pathlib import Path

from .errors import GitSafetyError, ReadRefusalCause
from .limits import Budget, Limits
from .objects import ObjectDatabase, ObjectId
from .urls import RemoteUrl


class StoreWriteCause(enum.StrEnum):
    LOCKED = "locked"
    CHANGED = "changed"
    EXISTS = "exists"
    UNSAFE_PATH = "unsafe-path"
    INVALID_REF_NAME = "invalid-ref-name"
    MISSING_OBJECT = "missing-object"
    IO_ERROR = "io-error"


class StoreWriteError(Exception):
    """A store write refused with a named cause."""

    def __init__(
        self, cause: StoreWriteCause, path: Path | None = None, detail: str = ""
    ) -> None:
        super().__init__(f"{cause.value}: {detail}")
        self.cause = cause
        self.path = path
        self.detail = detail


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


def _makedirs_below(store: Path, directory: Path) -> None:
    """Create directories below the store, never following a symlink."""
    try:
        relative = directory.relative_to(store)
    except ValueError:
        raise StoreWriteError(
            StoreWriteCause.UNSAFE_PATH, directory, "path escapes the store"
        ) from None
    current = store
    for part in relative.parts:
        current = current / part
        try:
            entry = os.lstat(current)
        except FileNotFoundError:
            try:
                current.mkdir()
            except OSError as exc:
                raise StoreWriteError(
                    StoreWriteCause.IO_ERROR, current, f"cannot write: {exc}"
                ) from exc
            continue
        except OSError as exc:
            raise StoreWriteError(
                StoreWriteCause.IO_ERROR, current, f"cannot write: {exc}"
            ) from exc
        if stat.S_ISLNK(entry.st_mode):
            raise StoreWriteError(
                StoreWriteCause.UNSAFE_PATH, current, "symlink in store path"
            )
        if not stat.S_ISDIR(entry.st_mode):
            raise StoreWriteError(
                StoreWriteCause.INVALID_REF_NAME, current, "not a directory"
            )


def _take_lock(path: Path) -> int:
    """Create a git lock file; a held lock refuses without touching it."""
    try:
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY)
    except OSError as exc:
        if exc.errno == errno.EEXIST:
            raise StoreWriteError(
                StoreWriteCause.LOCKED, path, "ref is locked"
            ) from exc
        if exc.errno == errno.ELOOP:
            raise StoreWriteError(
                StoreWriteCause.UNSAFE_PATH, path, "symlink in store path"
            ) from exc
        raise StoreWriteError(
            StoreWriteCause.IO_ERROR, path, f"cannot write: {exc}"
        ) from exc


class StoreWriter:
    """Verified writes into one Hub-owned store."""

    def __init__(self, store: Path) -> None:
        self.store = store
        self._objects = ObjectDatabase(
            objects_dir=store / "objects",
            limits=Limits(),
            budget=Budget(120.0),
        )

    @classmethod
    def create(cls, store: Path, *, origin_url: RemoteUrl) -> StoreWriter:
        """Create the bare layout git accepts, with never-prune retention."""
        if os.path.lexists(store):
            raise StoreWriteError(StoreWriteCause.EXISTS, store, "store already exists")
        try:
            store.mkdir(parents=True)
            for directory in (
                "objects/info",
                "objects/pack",
                "refs/heads",
                "refs/tags",
                "info",
                "logs",
            ):
                (store / directory).mkdir(parents=True, exist_ok=True)
            _ = (store / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            _ = (store / "description").write_text(
                "Unnamed repository; edit this file to name it.\n", encoding="utf-8"
            )
            _ = (store / "info" / "exclude").write_text("", encoding="utf-8")
            _ = (store / "config").write_text(
                "[core]\n"
                "\trepositoryformatversion = 0\n"
                "\tfilemode = true\n"
                "\tbare = true\n"
                "\tlogAllRefUpdates = always\n"
                "[gc]\n"
                "\tauto = 0\n"
                "\tpruneExpire = never\n"
                "\tcruftPacks = true\n"
                "\treflogExpire = never\n"
                "\treflogExpireUnreachable = never\n"
                f'[remote "origin"]\n\turl = {origin_url.text}\n',
                encoding="utf-8",
            )
        except OSError as exc:
            raise StoreWriteError(
                StoreWriteCause.IO_ERROR, store, f"cannot write: {exc}"
            ) from exc
        return cls(store)

    def install_pack(self, pack: Path, index: Path) -> None:
        """Place a pack before its index, each by rename."""
        if pack.name.endswith(".pack") and index.name == pack.name[:-5] + ".idx":
            pass
        else:
            raise StoreWriteError(
                StoreWriteCause.IO_ERROR, pack, "pack and index names do not match"
            )
        pack_dir = self.store / "objects" / "pack"
        try:
            entry = os.lstat(pack_dir)
        except OSError as exc:
            raise StoreWriteError(
                StoreWriteCause.IO_ERROR, pack_dir, f"cannot write: {exc}"
            ) from exc
        if stat.S_ISLNK(entry.st_mode):
            raise StoreWriteError(
                StoreWriteCause.UNSAFE_PATH, pack_dir, "symlink in store path"
            )
        if not stat.S_ISDIR(entry.st_mode):
            raise StoreWriteError(StoreWriteCause.IO_ERROR, pack_dir, "not a directory")
        for source in (pack, index):
            try:
                entry = os.lstat(source)
            except OSError as exc:
                raise StoreWriteError(
                    StoreWriteCause.IO_ERROR, source, f"cannot read: {exc}"
                ) from exc
            if not stat.S_ISREG(entry.st_mode) or stat.S_ISLNK(entry.st_mode):
                raise StoreWriteError(
                    StoreWriteCause.IO_ERROR, source, "not a regular file"
                )
        try:
            os.replace(pack, pack_dir / pack.name)
        except OSError as exc:
            raise StoreWriteError(
                StoreWriteCause.IO_ERROR, pack, f"cannot write: {exc}"
            ) from exc
        try:
            os.replace(index, pack_dir / index.name)
        except OSError as exc:
            raise StoreWriteError(
                StoreWriteCause.IO_ERROR, index, f"cannot write: {exc}"
            ) from exc

    def _resolve_object(self, oid: ObjectId) -> None:
        """Refuse an update whose object the store lacks."""
        try:
            found = self._objects.kind(oid)
        except GitSafetyError as exc:
            if exc.cause is ReadRefusalCause.MISSING_OBJECT:
                found = None
            else:
                raise StoreWriteError(
                    StoreWriteCause.IO_ERROR,
                    self.store,
                    f"cannot read object: {exc.detail}",
                ) from exc
        if found is None:
            raise StoreWriteError(
                StoreWriteCause.MISSING_OBJECT,
                self.store,
                f"object {bytes(oid).hex()} is not in the store",
            )

    def _lock_ref(self, name: bytes) -> tuple[Path, int]:
        """Take a ref's lock file without following anything."""
        decoded = os.fsdecode(name)
        _makedirs_below(self.store, (self.store / decoded).parent)
        lock_path = self.store / (decoded + ".lock")
        return lock_path, _take_lock(lock_path)

    def _read_current(self, name: bytes) -> bytes | None:
        """The ref's current id; loose wins over packed."""
        try:
            with open(self.store / os.fsdecode(name), "rb") as handle:
                text = handle.read().strip()
        except FileNotFoundError:
            text = None
        except OSError as exc:
            raise StoreWriteError(
                StoreWriteCause.IO_ERROR, self.store, f"cannot read: {exc}"
            ) from exc
        if text is not None:
            if len(text) != 40:
                raise StoreWriteError(
                    StoreWriteCause.IO_ERROR, self.store, "malformed ref"
                )
            try:
                return bytes.fromhex(text.decode("ascii"))
            except ValueError as exc:
                raise StoreWriteError(
                    StoreWriteCause.IO_ERROR, self.store, "malformed ref"
                ) from exc
        try:
            with open(self.store / "packed-refs", "rb") as handle:
                for line in handle.read().split(b"\n"):
                    if line.startswith((b"#", b"^")) or not line:
                        continue
                    sha, separator, refname = line.partition(b" ")
                    if separator and refname == name:
                        return bytes.fromhex(sha.decode("ascii"))
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise StoreWriteError(
                StoreWriteCause.IO_ERROR, self.store, f"cannot read: {exc}"
            ) from exc
        return None

    def _append_reflog(self, name: bytes, old: bytes | None, new: bytes | None) -> None:
        """Append the reflog line as git does for a store."""
        decoded = os.fsdecode(name)
        head, separator, tail = decoded.rpartition("/")
        if separator:
            logs_dir = self.store / "logs" / head
            leaf = tail
        else:
            logs_dir = self.store / "logs"
            leaf = decoded
        _makedirs_below(self.store, logs_dir)
        stamp = int(time.time())
        line = (
            (old or bytes(20)).hex()
            + " "
            + ((new or bytes(20)).hex())
            + f" hub <hub@localhost> {stamp} +0000\thub: update\n"
        )
        try:
            with open(logs_dir / leaf, "ab") as handle:
                _ = handle.write(line.encode("ascii"))
        except OSError as exc:
            raise StoreWriteError(
                StoreWriteCause.IO_ERROR, self.store, f"cannot write: {exc}"
            ) from exc

    def update_ref(
        self, name: bytes, new: ObjectId, *, expected: ObjectId | None
    ) -> None:
        """Set a ref under its lock when the expected value matches."""
        if not _is_valid_ref_name(name):
            raise StoreWriteError(
                StoreWriteCause.INVALID_REF_NAME, self.store, f"invalid ref {name!r}"
            )
        self._resolve_object(new)
        lock_path, lock_fd = self._lock_ref(name)
        moved = False
        try:
            current = self._read_current(name)
            want = bytes(expected) if expected is not None else None
            if want != current:
                raise StoreWriteError(
                    StoreWriteCause.CHANGED, self.store, f"ref {name!r} changed"
                )
            try:
                _ = os.write(lock_fd, bytes(new).hex().encode("ascii") + b"\n")
            except OSError as exc:
                raise StoreWriteError(
                    StoreWriteCause.IO_ERROR, lock_path, f"cannot write: {exc}"
                ) from exc
            try:
                os.close(lock_fd)
                lock_fd = -1
            except OSError as exc:
                raise StoreWriteError(
                    StoreWriteCause.IO_ERROR, lock_path, f"cannot write: {exc}"
                ) from exc
            try:
                os.replace(lock_path, self.store / os.fsdecode(name))
                moved = True
            except OSError as exc:
                raise StoreWriteError(
                    StoreWriteCause.IO_ERROR, self.store, f"cannot write: {exc}"
                ) from exc
            self._append_reflog(name, current, bytes(new))
        finally:
            if lock_fd != -1:
                with contextlib.suppress(OSError):
                    os.close(lock_fd)
            if not moved and os.path.lexists(lock_path):
                with contextlib.suppress(OSError):
                    os.unlink(lock_path)

    def delete_ref(self, name: bytes, *, expected: ObjectId) -> None:
        """Delete a ref under both locks when the expected value matches."""
        if not _is_valid_ref_name(name):
            raise StoreWriteError(
                StoreWriteCause.INVALID_REF_NAME, self.store, f"invalid ref {name!r}"
            )
        _makedirs_below(self.store, (self.store / os.fsdecode(name)).parent)
        packed_lock = self.store / "packed-refs.lock"
        packed_fd = _take_lock(packed_lock)
        packed_moved = False
        lock_path: Path | None = None
        lock_fd = -1
        try:
            lock_path, lock_fd = self._lock_ref(name)
            current = self._read_current(name)
            if current != bytes(expected):
                raise StoreWriteError(
                    StoreWriteCause.CHANGED, self.store, f"ref {name!r} changed"
                )
            try:
                os.close(lock_fd)
                lock_fd = -1
            except OSError:
                pass
            try:
                os.unlink(lock_path)
                lock_path = None
            except FileNotFoundError:
                lock_path = None
            except OSError as exc:
                raise StoreWriteError(
                    StoreWriteCause.IO_ERROR, lock_path, f"cannot write: {exc}"
                ) from exc
            self._rewrite_packed_refs(name)
            try:
                os.close(packed_fd)
                packed_fd = -1
            except OSError:
                pass
            try:
                os.unlink(packed_lock)
                packed_moved = True
            except FileNotFoundError:
                packed_moved = True
            except OSError as exc:
                raise StoreWriteError(
                    StoreWriteCause.IO_ERROR, packed_lock, f"cannot write: {exc}"
                ) from exc
            self._append_reflog(name, current, None)
        finally:
            for handle in (lock_fd, packed_fd):
                if handle != -1:
                    with contextlib.suppress(OSError):
                        os.close(handle)
            for path in (lock_path, packed_lock if not packed_moved else None):
                if path is not None and os.path.lexists(path):
                    with contextlib.suppress(OSError):
                        os.unlink(path)

    def _rewrite_packed_refs(self, name: bytes) -> None:
        """Drop a ref and its peel line from packed-refs."""
        packed_path = self.store / "packed-refs"
        try:
            with open(packed_path, "rb") as handle:
                lines = handle.read().split(b"\n")
        except FileNotFoundError:
            return
        except OSError as exc:
            raise StoreWriteError(
                StoreWriteCause.IO_ERROR, packed_path, f"cannot read: {exc}"
            ) from exc
        kept: list[bytes] = []
        skipping_peel = False
        for line in lines:
            if skipping_peel and line.startswith(b"^"):
                skipping_peel = False
                continue
            skipping_peel = False
            if not line or line.startswith((b"#", b"^")):
                kept.append(line)
                continue
            _, separator, refname = line.partition(b" ")
            if separator and refname == name:
                skipping_peel = True
                continue
            kept.append(line)
        try:
            with open(packed_path, "wb") as handle:
                _ = handle.write(b"\n".join(kept))
        except OSError as exc:
            raise StoreWriteError(
                StoreWriteCause.IO_ERROR, packed_path, f"cannot write: {exc}"
            ) from exc
