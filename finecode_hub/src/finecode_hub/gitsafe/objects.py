"""Reading git objects, loose and packed, with verification and limits.

Every returned object is hashed against its name, so a forged copy never
masquerades as repository content: a damaged or over-limit copy fails only
the lookups that no other copy serves. Deltas resolve iteratively, bounded
by the depth limit, and each pack's own index is enough — bitmaps,
commit-graphs and multi-pack indexes are never read.
"""

from __future__ import annotations

import enum
import hashlib
import os
import stat
import struct
import zlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, NewType

from .errors import GitSafetyError, ReadRefusalCause
from .fs import child_names, read_regular_file, safe_lstat
from .limits import Budget, Limits

ObjectId = NewType("ObjectId", bytes)

_PACK_MAGIC = b"PACK"
_IDX_MAGIC = b"\xfftOc"
_IDX_VERSION = 2
_SUPPORTED_PACK_VERSIONS = (2, 3)
_CHUNK_BYTES = 65536


class ObjectKind(enum.StrEnum):
    COMMIT = "commit"
    TREE = "tree"
    BLOB = "blob"
    TAG = "tag"


class FileMode(enum.IntEnum):
    TREE = 0o040000
    REGULAR = 0o100644
    EXECUTABLE = 0o100755
    SYMLINK = 0o120000
    GITLINK = 0o160000


@dataclass(frozen=True)
class GitObject:
    kind: ObjectKind
    data: bytes


@dataclass(frozen=True)
class TreeEntry:
    name: bytes
    mode: FileMode
    oid: ObjectId


@dataclass(frozen=True)
class CommitLinks:
    tree: ObjectId
    parents: tuple[ObjectId, ...]


@dataclass(frozen=True)
class TagTarget:
    oid: ObjectId
    kind: ObjectKind


def _is_hex(value: bytes) -> bool:
    return len(value) == 40 and all(char in b"0123456789abcdefABCDEF" for char in value)


def parse_tree(data: bytes) -> tuple[TreeEntry, ...]:
    """Parse a tree body; the only parser of tree bodies."""
    entries: list[TreeEntry] = []
    try:
        pos = 0
        end = len(data)
        while pos < end:
            space = data.index(b" ", pos)
            nul = data.index(b"\0", space)
            mode_text = data[pos:space]
            name = data[space + 1 : nul]
            oid = data[nul + 1 : nul + 21]
            if len(oid) != 20 or not name or b"/" in name or name in (b".", b".."):
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT, None, "malformed tree entry"
                )
            mode_int = int(mode_text, 8)
            mode = FileMode.REGULAR if mode_int == 0o100664 else FileMode(mode_int)
            entries.append(TreeEntry(name, mode, ObjectId(oid)))
            pos = nul + 21
    except (ValueError, IndexError) as exc:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, None, f"malformed tree: {exc}"
        ) from exc
    return tuple(entries)


def parse_commit(data: bytes) -> CommitLinks:
    """Parse a commit body; the only parser of commit bodies."""
    try:
        head, separator, _message = data.partition(b"\n\n")
        if not separator:
            raise ValueError("missing message separator")
        headers = head.split(b"\n")
        first = headers[0]
        if not first.startswith(b"tree "):
            raise ValueError("missing tree header")
        tree_hex = first[5:]
        if not _is_hex(tree_hex):
            raise ValueError("malformed tree id")
        parents: list[ObjectId] = []
        for line in headers[1:]:
            if line.startswith(b"parent "):
                parent_hex = line[7:]
                if not _is_hex(parent_hex):
                    raise ValueError("malformed parent id")
                parents.append(ObjectId(bytes.fromhex(parent_hex.decode("ascii"))))
            elif b" " not in line:
                raise ValueError("malformed header")
        tree = ObjectId(bytes.fromhex(tree_hex.decode("ascii")))
    except (ValueError, IndexError) as exc:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, None, f"malformed commit: {exc}"
        ) from exc
    return CommitLinks(tree, tuple(parents))


def parse_tag(data: bytes) -> TagTarget:
    """Parse a tag body; the only parser of tag bodies."""
    try:
        head, separator, _message = data.partition(b"\n\n")
        if not separator:
            raise ValueError("missing message separator")
        headers = head.split(b"\n")
        first = headers[0]
        if not first.startswith(b"object "):
            raise ValueError("missing object header")
        object_hex = first[7:]
        if not _is_hex(object_hex):
            raise ValueError("malformed object id")
        kind: ObjectKind | None = None
        for line in headers[1:]:
            if line.startswith(b"type "):
                kind = ObjectKind(line[5:].decode("ascii"))
        if kind is None:
            raise ValueError("missing type header")
        oid = ObjectId(bytes.fromhex(object_hex.decode("ascii")))
    except (ValueError, IndexError, KeyError) as exc:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, None, f"malformed tag: {exc}"
        ) from exc
    return TagTarget(oid, kind)


def _pack_object_header(data: bytes) -> tuple[int, int, int]:
    """Decode a pack object header; returns (type, size, header length)."""
    kind = (data[0] >> 4) & 7
    size = data[0] & 15
    shift = 4
    pos = 1
    while data[pos - 1] & 0x80:
        if pos >= len(data) or pos > 16:
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, None, "malformed pack object header"
            )
        size |= (data[pos] & 0x7F) << shift
        shift += 7
        pos += 1
    return kind, size, pos


def _decode_ofs_distance(data: bytes) -> tuple[int, int]:
    """Decode an ofs-delta base distance; returns (distance, length)."""
    offset = data[0] & 127
    pos = 1
    while data[pos - 1] & 0x80:
        if pos >= len(data) or pos > 16:
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, None, "malformed delta base offset"
            )
        offset = ((offset + 1) << 7) | (data[pos] & 127)
        pos += 1
    return offset, pos


def _decode_varint(data: bytes, pos: int) -> tuple[int, int]:
    """Decode a delta size varint; returns (value, next position)."""
    result = 0
    shift = 0
    while True:
        if pos >= len(data) or shift > 70:
            raise GitSafetyError(ReadRefusalCause.CORRUPT, None, "malformed delta size")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return result, pos


def _apply_delta(base: bytes, delta: bytes, max_bytes: int) -> bytes:
    """Apply delta instructions to a base object."""
    try:
        base_size, pos = _decode_varint(delta, 0)
        result_size, pos = _decode_varint(delta, pos)
        if base_size != len(base):
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, None, "delta base size mismatch"
            )
        if result_size > max_bytes:
            raise GitSafetyError(
                ReadRefusalCause.LIMIT_EXCEEDED,
                None,
                f"delta result exceeds {max_bytes} bytes",
            )
        out = bytearray()
        while pos < len(delta):
            opcode = delta[pos]
            pos += 1
            if opcode & 0x80:
                offset = 0
                size = 0
                if opcode & 0x01:
                    offset |= delta[pos]
                    pos += 1
                if opcode & 0x02:
                    offset |= delta[pos] << 8
                    pos += 1
                if opcode & 0x04:
                    offset |= delta[pos] << 16
                    pos += 1
                if opcode & 0x08:
                    offset |= delta[pos] << 24
                    pos += 1
                if opcode & 0x10:
                    size |= delta[pos]
                    pos += 1
                if opcode & 0x20:
                    size |= delta[pos] << 8
                    pos += 1
                if opcode & 0x40:
                    size |= delta[pos] << 16
                    pos += 1
                if size == 0:
                    size = 0x10000
                if offset + size > len(base):
                    raise GitSafetyError(
                        ReadRefusalCause.CORRUPT, None, "delta copy out of range"
                    )
                out += base[offset : offset + size]
            else:
                length = opcode & 0x7F
                if length == 0 or pos + length > len(delta):
                    raise GitSafetyError(
                        ReadRefusalCause.CORRUPT, None, "malformed delta insert"
                    )
                out += delta[pos : pos + length]
                pos += length
            if len(out) > result_size:
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT, None, "delta result size mismatch"
                )
        if len(out) != result_size:
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, None, "delta result size mismatch"
            )
    except IndexError as exc:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, None, f"malformed delta: {exc}"
        ) from exc
    return bytes(out)


def _check_oid(kind: ObjectKind, data: bytes, want: bytes) -> None:
    header = kind.value.encode("ascii") + b" " + str(len(data)).encode("ascii") + b"\0"
    if hashlib.sha1(header + data).digest() != want:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, None, "object does not hash to its name"
        )


class _Pack:
    """One pack file with its parsed index; unusable when damaged."""

    def __init__(self, pack_path: Path, idx_path: Path) -> None:
        self.path = pack_path
        self.idx_path = idx_path
        self.offsets: dict[bytes, int] = {}
        self.oids: tuple[bytes, ...] = ()
        self._ready = False
        self._error: GitSafetyError | None = None

    def load(self, *, objects_dir: Path, limits: Limits, budget: Budget) -> None:
        """Parse the index and verify both trailers, once."""
        if self._ready:
            return
        if self._error is not None:
            raise self._error
        try:
            self._do_load(objects_dir=objects_dir, limits=limits, budget=budget)
        except GitSafetyError as exc:
            self._error = exc
            raise
        self._ready = True

    def _do_load(self, *, objects_dir: Path, limits: Limits, budget: Budget) -> None:
        budget.check()
        try:
            index = read_regular_file(
                self.idx_path,
                root=objects_dir,
                max_bytes=limits.max_metadata_bytes,
                budget=budget,
            )
        except FileNotFoundError as exc:
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, self.idx_path, "pack index is missing"
            ) from exc
        self.offsets, self.oids, want_sha = _parse_index(index, self.idx_path)
        pack_size, pack_sha = _verify_pack_trailer(self.path, objects_dir, budget)
        if pack_sha != want_sha:
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, self.path, "pack checksum mismatch"
            )
        _check_pack_header(self.path, budget, len(self.oids))
        for offset in self.offsets.values():
            if offset < 12 or offset >= pack_size:
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT, self.path, "pack offset out of range"
                )


def _parse_index(
    index: bytes, idx_path: Path
) -> tuple[dict[bytes, int], tuple[bytes, ...], bytes]:
    """Parse a version-2 pack index; returns offsets by id, the ids and the pack id."""
    path_hint: Path | None = idx_path
    if len(index) < 8 + 1024 or index[:4] != _IDX_MAGIC:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, path_hint, "malformed pack index"
        )
    (version,) = struct.unpack(">L", index[4:8])
    if version != _IDX_VERSION:
        raise GitSafetyError(
            ReadRefusalCause.UNSUPPORTED_FORMAT,
            path_hint,
            f"unsupported pack index version {version}",
        )
    try:
        fanout = struct.unpack(">256L", index[8:1032])
        count = fanout[255]
        pos = 1032
        oids = [index[pos + 20 * rank : pos + 20 * rank + 20] for rank in range(count)]
        pos += 20 * count
        pos += 4 * count
        raw_offsets = struct.unpack(f">{count}L", index[pos : pos + 4 * count])
        pos += 4 * count
        large_count = sum(1 for raw in raw_offsets if raw & 0x80000000)
        large: list[int] = []
        for _ in range(large_count):
            (value,) = struct.unpack(">Q", index[pos : pos + 8])
            large.append(value)
            pos += 8
        if pos + 40 != len(index):
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, path_hint, "malformed pack index"
            )
    except (struct.error, IndexError) as exc:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, path_hint, f"malformed pack index: {exc}"
        ) from exc
    if hashlib.sha1(index[:-20]).digest() != index[-20:]:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, path_hint, "pack index checksum mismatch"
        )
    pack_sha = index[-40:-20]
    offsets: dict[bytes, int] = {}
    for rank, oid in enumerate(oids):
        raw = raw_offsets[rank]
        if raw & 0x80000000:
            slot = raw & 0x7FFFFFFF
            if slot >= len(large):
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT, path_hint, "malformed pack index"
                )
            offsets[oid] = large[slot]
        else:
            offsets[oid] = raw
    return offsets, tuple(oids), pack_sha


def _open_nofollow(path: Path) -> int:
    try:
        return os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise GitSafetyError(
            ReadRefusalCause.IO_ERROR, path, f"cannot open: {exc}"
        ) from exc


def _verify_pack_trailer(
    pack_path: Path, objects_dir: Path, budget: Budget
) -> tuple[int, bytes]:
    """Hash the pack and compare its trailer; returns size and pack id."""
    entry = safe_lstat(objects_dir, pack_path, budget)
    if not stat.S_ISREG(entry.st_mode):
        raise GitSafetyError(
            ReadRefusalCause.UNSAFE_PATH, pack_path, "not a regular file"
        )
    fd = _open_nofollow(pack_path)
    try:
        pack_size = os.fstat(fd).st_size
        if pack_size < 32:
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, pack_path, "pack is truncated"
            )
        hasher = hashlib.sha1()
        hashed = 0
        stop = pack_size - 20
        while hashed < stop:
            budget.check()
            try:
                chunk = os.pread(fd, min(_CHUNK_BYTES, stop - hashed), hashed)
            except OSError as exc:
                raise GitSafetyError(
                    ReadRefusalCause.IO_ERROR, pack_path, f"cannot read: {exc}"
                ) from exc
            if not chunk:
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT, pack_path, "pack is truncated"
                )
            hasher.update(chunk)
            hashed += len(chunk)
        try:
            trailer = os.pread(fd, 20, stop)
        except OSError as exc:
            raise GitSafetyError(
                ReadRefusalCause.IO_ERROR, pack_path, f"cannot read: {exc}"
            ) from exc
        if len(trailer) != 20 or hasher.digest() != trailer:
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, pack_path, "pack checksum mismatch"
            )
    finally:
        os.close(fd)
    return pack_size, trailer


def _check_pack_header(pack_path: Path, budget: Budget, count: int) -> None:
    """Check the pack magic, version and object count against the index."""
    fd = _open_nofollow(pack_path)
    try:
        try:
            header = os.pread(fd, 12, 0)
        except OSError as exc:
            raise GitSafetyError(
                ReadRefusalCause.IO_ERROR, pack_path, f"cannot read: {exc}"
            ) from exc
    finally:
        os.close(fd)
    if len(header) != 12 or header[:4] != _PACK_MAGIC:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, pack_path, "malformed pack header"
        )
    (version, found) = struct.unpack(">LL", header[4:12])
    if version not in _SUPPORTED_PACK_VERSIONS:
        raise GitSafetyError(
            ReadRefusalCause.UNSUPPORTED_FORMAT,
            pack_path,
            f"unsupported pack version {version}",
        )
    if found != count:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, pack_path, "pack count differs from its index"
        )
    budget.check()


class ObjectDatabase:
    """Verified reads of one repository's objects, loose and packed."""

    def __init__(
        self,
        *,
        objects_dir: Path,
        limits: Limits,
        budget: Budget,
        alternates: Sequence[ObjectDatabase] = (),
    ) -> None:
        self._dir = objects_dir
        self._limits = limits
        self._budget = budget
        self._packs: dict[str, _Pack] = {}
        self._alternates = tuple(alternates)

    def _databases(self) -> tuple[ObjectDatabase, ...]:
        """This database followed by the validated alternates."""
        return (self, *self._alternates)

    def read(self, oid: ObjectId) -> GitObject:
        """Return the object that hashes to ``oid`` from any intact copy."""
        return self._read_any(oid)

    def kind(self, oid: ObjectId) -> ObjectKind | None:
        """The object's kind, or ``None`` when no copy of it exists."""
        try:
            return self._read_any(oid).kind
        except GitSafetyError as exc:
            if exc.cause is ReadRefusalCause.MISSING_OBJECT:
                return None
            raise

    def own_object_ids(self) -> Iterator[ObjectId]:
        """Every id reachable without following an alternate."""
        self._budget.check()
        try:
            fanouts = child_names(self._dir, root=self._dir, budget=self._budget)
        except FileNotFoundError:
            return
        for fanout in fanouts:
            if len(fanout) != 2:
                continue
            try:
                children = child_names(
                    self._dir / fanout, root=self._dir, budget=self._budget
                )
            except GitSafetyError:
                continue
            for child in children:
                if len(child) != 38:
                    continue
                try:
                    yield ObjectId(bytes.fromhex(fanout + child))
                except ValueError:
                    continue
        for pack in self._discover_packs():
            try:
                pack.load(
                    objects_dir=self._dir,
                    limits=self._limits,
                    budget=self._budget,
                )
            except GitSafetyError:
                continue
            yield from (ObjectId(oid) for oid in pack.oids)

    def _loose_path(self, oid: bytes) -> Path:
        name = oid.hex()
        return self._dir / name[:2] / name[2:]

    def _loose_present(self, oid: bytes) -> bool:
        try:
            _ = safe_lstat(self._dir, self._loose_path(oid), self._budget)
        except FileNotFoundError:
            return False
        return True

    def _discover_packs(self) -> list[_Pack]:
        try:
            names = child_names(self._dir / "pack", root=self._dir, budget=self._budget)
        except FileNotFoundError:
            return []
        packs: list[_Pack] = []
        for name in sorted(names):
            if not name.endswith(".pack"):
                continue
            if name in self._packs:
                packs.append(self._packs[name])
                continue
            pack_path = self._dir / "pack" / name
            try:
                entry = safe_lstat(self._dir, pack_path, self._budget)
            except (FileNotFoundError, GitSafetyError):
                continue
            if not stat.S_ISREG(entry.st_mode):
                continue
            pack = _Pack(pack_path, self._dir / "pack" / (name[:-5] + ".idx"))
            self._packs[name] = pack
            packs.append(pack)
        return packs

    def _read_any(self, oid: ObjectId) -> GitObject:
        self._budget.check()
        failure: GitSafetyError | None = None
        starts: list[tuple[str, object]] = []
        for db in self._databases():
            if db._loose_present(bytes(oid)):
                starts.append(("loose", (db, bytes(oid))))
            for pack in db._discover_packs():
                try:
                    pack.load(
                        objects_dir=db._dir,
                        limits=db._limits,
                        budget=db._budget,
                    )
                except GitSafetyError as exc:
                    if exc.cause in (
                        ReadRefusalCause.CANCELLED,
                        ReadRefusalCause.UNSAFE_PATH,
                    ):
                        raise
                    if failure is None:
                        failure = exc
                    continue
                if bytes(oid) in pack.offsets:
                    starts.append(("pack", (db, pack, pack.offsets[bytes(oid)])))
        for start in starts:
            try:
                return self._follow(start, bytes(oid))
            except FileNotFoundError:
                continue
            except GitSafetyError as exc:
                if exc.cause in (
                    ReadRefusalCause.CANCELLED,
                    ReadRefusalCause.UNSAFE_PATH,
                ):
                    raise
                if failure is None:
                    failure = exc
        if failure is not None:
            raise failure
        raise GitSafetyError(
            ReadRefusalCause.MISSING_OBJECT,
            self._loose_path(bytes(oid)),
            f"object {bytes(oid).hex()} is not in this repository",
        )

    def _find_copy(self, sha: bytes) -> tuple[str, object] | None:
        """Locate any copy of a delta base: own store first, then alternates."""
        for db in self._databases():
            if db._loose_present(sha):
                return ("loose", (db, sha))
            for pack in db._discover_packs():
                try:
                    pack.load(
                        objects_dir=db._dir,
                        limits=db._limits,
                        budget=db._budget,
                    )
                except GitSafetyError as exc:
                    if exc.cause in (
                        ReadRefusalCause.CANCELLED,
                        ReadRefusalCause.UNSAFE_PATH,
                    ):
                        raise
                    continue
                if sha in pack.offsets:
                    return ("pack", (db, pack, pack.offsets[sha]))
        return None

    def _follow(self, start: tuple[str, object], want: bytes) -> GitObject:
        steps: list[bytes] = []
        current = start
        seen: set[tuple[int, int]] = set()
        base_kind = ObjectKind.BLOB
        base_data = b""
        while True:
            self._budget.check()
            if len(steps) > self._limits.max_delta_depth:
                raise GitSafetyError(
                    ReadRefusalCause.LIMIT_EXCEEDED,
                    None,
                    "delta chain exceeds the depth limit",
                )
            tag = current[0]
            if tag == "loose":
                locator = current[1]
                assert isinstance(locator, tuple)
                db, sha = locator[0], locator[1]
                assert isinstance(db, ObjectDatabase) and isinstance(sha, bytes)
                found = db._read_loose_verified(ObjectId(sha))
                base_kind, base_data = found.kind, found.data
                break
            if tag == "pack":
                locator = current[1]
                assert isinstance(locator, tuple)
                db, pack, offset = locator[0], locator[1], locator[2]
                assert (
                    isinstance(db, ObjectDatabase)
                    and isinstance(pack, _Pack)
                    and isinstance(offset, int)
                )
                key = (id(pack), offset)
                if key in seen:
                    raise GitSafetyError(
                        ReadRefusalCause.CORRUPT, pack.path, "delta cycle"
                    )
                seen.add(key)
                kind, data, base = db._read_pack_object(pack, offset)
                if base is None:
                    assert kind is not None
                    base_kind, base_data = kind, data
                    break
                steps.append(data)
                base_tag, base_locator = base
                if base_tag == "pack":
                    assert isinstance(base_locator, tuple)
                    base_pack, base_offset = base_locator
                    current = ("pack", (db, base_pack, base_offset))
                else:
                    current = base
                continue
            _, sha = current
            assert isinstance(sha, bytes)
            resolved = self._find_copy(sha)
            if resolved is None:
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT,
                    None,
                    f"delta base {sha.hex()} is missing",
                )
            current = resolved
        for delta in reversed(steps):
            base_data = _apply_delta(base_data, delta, self._limits.max_object_bytes)
        _check_oid(base_kind, base_data, want)
        return GitObject(base_kind, base_data)

    def _read_loose_verified(self, oid: ObjectId) -> GitObject:
        path = self._loose_path(bytes(oid))
        entry = safe_lstat(self._dir, path, self._budget)
        if not stat.S_ISREG(entry.st_mode):
            raise GitSafetyError(
                ReadRefusalCause.UNSAFE_PATH, path, "not a regular file"
            )
        max_bytes = self._limits.max_object_bytes
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise GitSafetyError(
                ReadRefusalCause.IO_ERROR, path, f"cannot open: {exc}"
            ) from exc
        try:
            with os.fdopen(fd, "rb") as handle:
                return self._parse_loose_stream(handle, path, bytes(oid), max_bytes)
        except OSError as exc:
            raise GitSafetyError(
                ReadRefusalCause.IO_ERROR, path, f"cannot read: {exc}"
            ) from exc

    def _parse_loose_stream(
        self, handle: BinaryIO, path: Path, want: bytes, max_bytes: int
    ) -> GitObject:
        """Decompress a loose object, verifying its header and name."""
        decompressor = zlib.decompressobj()
        pending = b""
        kind: ObjectKind | None = None
        size = 0
        header_seen = False
        data = bytearray()
        hasher = hashlib.sha1()
        while True:
            self._budget.check()
            try:
                raw = handle.read(_CHUNK_BYTES)
            except OSError as exc:
                raise GitSafetyError(
                    ReadRefusalCause.IO_ERROR, path, f"cannot read: {exc}"
                ) from exc
            if raw:
                try:
                    pending += decompressor.decompress(raw)
                except zlib.error as exc:
                    raise GitSafetyError(
                        ReadRefusalCause.CORRUPT,
                        path,
                        f"malformed object: {exc}",
                    ) from exc
            if not header_seen:
                if b"\0" in pending:
                    head, pending = pending.split(b"\0", 1)
                    try:
                        kind_text, size_text = head.split(b" ")
                        kind = ObjectKind(kind_text.decode("ascii"))
                        size = int(size_text)
                    except (ValueError, KeyError) as exc:
                        raise GitSafetyError(
                            ReadRefusalCause.CORRUPT,
                            path,
                            f"malformed object header: {exc}",
                        ) from exc
                    if size > max_bytes:
                        raise GitSafetyError(
                            ReadRefusalCause.LIMIT_EXCEEDED,
                            path,
                            f"object exceeds {max_bytes} bytes",
                        )
                    hasher.update(head + b"\0")
                    header_seen = True
                elif len(pending) > 128 or (not raw and pending):
                    raise GitSafetyError(
                        ReadRefusalCause.CORRUPT, path, "malformed object header"
                    )
            if header_seen:
                assert kind is not None
                take = min(len(pending), size - len(data))
                hasher.update(pending[:take])
                data += pending[:take]
                pending = pending[take:]
                if len(data) > max_bytes:
                    raise GitSafetyError(
                        ReadRefusalCause.LIMIT_EXCEEDED,
                        path,
                        f"object exceeds {max_bytes} bytes",
                    )
                if len(data) == size:
                    leftover = decompressor.unused_data + handle.read()
                    if pending or leftover or not decompressor.eof:
                        raise GitSafetyError(
                            ReadRefusalCause.CORRUPT,
                            path,
                            "object has trailing data",
                        )
                    _check_oid(kind, bytes(data), want)
                    return GitObject(kind, bytes(data))
            if not raw:
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT, path, "object is truncated"
                )

    def _read_pack_object(
        self, pack: _Pack, offset: int
    ) -> tuple[ObjectKind | None, bytes, tuple[str, object] | None]:
        max_bytes = self._limits.max_object_bytes
        fd = _open_nofollow(pack.path)
        try:
            try:
                first = os.pread(fd, 32, offset)
            except OSError as exc:
                raise GitSafetyError(
                    ReadRefusalCause.IO_ERROR, pack.path, f"cannot read: {exc}"
                ) from exc
            if not first:
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT, pack.path, "pack offset out of range"
                )
            try:
                kind_num, size, header_len = _pack_object_header(first)
            except IndexError as exc:
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT,
                    pack.path,
                    f"malformed pack object header: {exc}",
                ) from exc
            if kind_num not in (1, 2, 3, 4, 6, 7):
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT, pack.path, "unknown pack object type"
                )
            if size > max_bytes:
                raise GitSafetyError(
                    ReadRefusalCause.LIMIT_EXCEEDED,
                    pack.path,
                    f"object exceeds {max_bytes} bytes",
                )
            data_start = offset + header_len
            if kind_num in (1, 2, 3, 4):
                data = _read_deflated(fd, pack.path, data_start, size, self._budget)
                kinds = {
                    1: ObjectKind.COMMIT,
                    2: ObjectKind.TREE,
                    3: ObjectKind.BLOB,
                    4: ObjectKind.TAG,
                }
                return kinds[kind_num], data, None
            if kind_num == 6:
                try:
                    raw = os.pread(fd, 32, data_start)
                except OSError as exc:
                    raise GitSafetyError(
                        ReadRefusalCause.IO_ERROR,
                        pack.path,
                        f"cannot read: {exc}",
                    ) from exc
                distance, used = _decode_ofs_distance(raw)
                base_offset = offset - distance
                if distance == 0 or base_offset < 12 or base_offset >= offset:
                    raise GitSafetyError(
                        ReadRefusalCause.CORRUPT,
                        pack.path,
                        "delta base offset out of range",
                    )
                delta = _read_deflated(
                    fd, pack.path, data_start + used, size, self._budget
                )
                return None, delta, ("pack", (pack, base_offset))
            try:
                base_sha = os.pread(fd, 20, data_start)
            except OSError as exc:
                raise GitSafetyError(
                    ReadRefusalCause.IO_ERROR,
                    pack.path,
                    f"cannot read: {exc}",
                ) from exc
            if len(base_sha) != 20:
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT, pack.path, "truncated delta base"
                )
            delta = _read_deflated(fd, pack.path, data_start + 20, size, self._budget)
            return None, delta, ("any", base_sha)
        finally:
            os.close(fd)


def _read_deflated(fd: int, path: Path, start: int, size: int, budget: Budget) -> bytes:
    """Read exactly ``size`` deflated bytes from a pack at ``start``."""
    out = bytearray()
    decompressor = zlib.decompressobj()
    position = start
    while len(out) < size:
        budget.check()
        try:
            chunk = os.pread(fd, _CHUNK_BYTES, position)
        except OSError as exc:
            raise GitSafetyError(
                ReadRefusalCause.IO_ERROR, path, f"cannot read: {exc}"
            ) from exc
        if not chunk:
            raise GitSafetyError(ReadRefusalCause.CORRUPT, path, "pack is truncated")
        position += len(chunk)
        try:
            out += decompressor.decompress(chunk)
        except zlib.error as exc:
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, path, f"malformed object: {exc}"
            ) from exc
        if len(out) > size:
            raise GitSafetyError(ReadRefusalCause.CORRUPT, path, "object size mismatch")
        if decompressor.eof and len(out) < size:
            raise GitSafetyError(ReadRefusalCause.CORRUPT, path, "pack is truncated")
    if len(out) != size:
        raise GitSafetyError(ReadRefusalCause.CORRUPT, path, "pack is truncated")
    return bytes(out)
