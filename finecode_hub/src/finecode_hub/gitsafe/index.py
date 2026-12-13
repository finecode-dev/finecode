"""Reading the index without running git on the clone."""

from __future__ import annotations

import enum
import hashlib
import struct
from dataclasses import dataclass
from pathlib import Path

from .errors import GitSafetyError, ReadRefusalCause
from .fs import read_regular_file
from .limits import Budget, Limits
from .objects import FileMode, ObjectId
from .repository import Clone

_SUPPORTED_VERSIONS = (2, 3, 4)
_SKIPPED_EXTENSIONS = (b"TREE", b"REUC", b"UNTR", b"FSMN", b"EOIE", b"IEOT")


class Stage(enum.IntEnum):
    MERGED = 0
    BASE = 1
    OURS = 2
    THEIRS = 3


@dataclass(frozen=True)
class IndexEntry:
    path: bytes
    mode: FileMode
    oid: ObjectId
    stage: Stage
    intent_to_add: bool


def _decode_offset(data: bytes, pos: int) -> tuple[int, int]:
    """Decode a varint offset; returns (value, next position)."""
    value = data[pos] & 127
    while data[pos] & 0x80:
        value += 1
        pos += 1
        if pos >= len(data) or value > 1 << 60:
            raise GitSafetyError(ReadRefusalCause.CORRUPT, None, "malformed index name")
        value = (value << 7) | (data[pos] & 127)
    return value, pos + 1


def _read_varint(data: bytes, pos: int, path: Path) -> tuple[int, int]:
    try:
        return _decode_offset(data, pos)
    except IndexError as exc:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, path, "malformed index name"
        ) from exc


def _entry_mode(mode: int, path: Path) -> FileMode:
    """Map an index mode to its kind; trees and unknown modes refuse."""
    if mode == 0o100664:
        return FileMode.REGULAR
    try:
        parsed = FileMode(mode)
    except ValueError as exc:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, path, f"unknown index mode {mode:o}"
        ) from exc
    if parsed is FileMode.TREE:
        raise GitSafetyError(ReadRefusalCause.CORRUPT, path, "tree mode in index")
    return parsed


def _parse_entries(
    body: bytes, version: int, count: int, path: Path, budget: Budget
) -> tuple[list[IndexEntry], int]:
    """Parse every entry; returns the entries and the extensions offset."""
    entries: list[IndexEntry] = []
    pos = 0
    previous = b""
    for _ in range(count):
        budget.check()
        if pos + 62 > len(body):
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, path, "index entry is truncated"
            )
        mode = struct.unpack(">L", body[pos + 24 : pos + 28])[0]
        oid = body[pos + 40 : pos + 60]
        flags = struct.unpack(">H", body[pos + 60 : pos + 62])[0]
        end = pos + 62
        intent_to_add = False
        if flags & 0x4000:
            if end + 2 > len(body):
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT, path, "index entry is truncated"
                )
            extended = struct.unpack(">H", body[end : end + 2])[0]
            intent_to_add = bool(extended & 0x2000)
            end += 2
        if version == 4:
            strip, end = _read_varint(body, end, path)
            if strip > len(previous):
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT, path, "malformed index name"
                )
            stop = body.find(b"\0", end)
            if stop < 0:
                raise GitSafetyError(
                    ReadRefusalCause.CORRUPT, path, "index name is truncated"
                )
            name = previous[: len(previous) - strip] + body[end:stop]
            end = stop + 1
        else:
            name_length = flags & 0xFFF
            if name_length < 0xFFF:
                name = body[end : end + name_length]
                if len(name) != name_length or b"\0" in name:
                    raise GitSafetyError(
                        ReadRefusalCause.CORRUPT, path, "malformed index name"
                    )
                end += name_length
                if end >= len(body) or body[end : end + 1] != b"\0":
                    raise GitSafetyError(
                        ReadRefusalCause.CORRUPT, path, "malformed index name"
                    )
                end += 1
                end = pos + ((end - pos + 7) // 8) * 8
            else:
                stop = body.find(b"\0", end)
                if stop < 0:
                    raise GitSafetyError(
                        ReadRefusalCause.CORRUPT, path, "index name is truncated"
                    )
                name = body[end:stop]
                end = pos + ((stop - pos + 8) // 8) * 8
        if not name:
            raise GitSafetyError(ReadRefusalCause.CORRUPT, path, "malformed index name")
        entries.append(
            IndexEntry(
                path=name,
                mode=_entry_mode(mode, path),
                oid=ObjectId(oid),
                stage=Stage((flags >> 12) & 3),
                intent_to_add=intent_to_add,
            )
        )
        previous = name
        pos = end
    return entries, pos


def _parse_extensions(body: bytes, pos: int, path: Path, budget: Budget) -> None:
    """Skip known extensions; anything else refuses the index."""
    while pos < len(body):
        budget.check()
        if pos + 8 > len(body):
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, path, "index extension is truncated"
            )
        signature = body[pos : pos + 4]
        (size,) = struct.unpack(">L", body[pos + 4 : pos + 8])
        pos += 8
        if pos + size > len(body):
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT, path, "index extension is truncated"
            )
        if signature not in _SKIPPED_EXTENSIONS:
            raise GitSafetyError(
                ReadRefusalCause.UNSUPPORTED_FORMAT,
                path,
                f"unsupported index extension {signature!r}",
            )
        pos += size
    if pos != len(body):
        raise GitSafetyError(ReadRefusalCause.CORRUPT, path, "index has trailing data")


def read_index(repo: Clone) -> tuple[IndexEntry, ...]:
    """Read the staged entries of a clone, versions 2, 3 and 4."""
    budget: Budget = repo._budget
    limits: Limits = repo._limits
    budget.check()
    index_path = repo.git_dir / "index"
    try:
        data = read_regular_file(
            index_path,
            root=repo.git_dir,
            max_bytes=limits.max_metadata_bytes,
            budget=budget,
        )
    except FileNotFoundError:
        return ()
    if len(data) < 12 + 20 or data[:4] != b"DIRC":
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, index_path, "malformed index header"
        )
    (version, count) = struct.unpack(">LL", data[4:12])
    if version not in _SUPPORTED_VERSIONS:
        raise GitSafetyError(
            ReadRefusalCause.UNSUPPORTED_FORMAT,
            index_path,
            f"unsupported index version {version}",
        )
    trailer = data[-20:]
    if trailer != bytes(20) and hashlib.sha1(data[:-20]).digest() != trailer:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, index_path, "index checksum mismatch"
        )
    entries, end = _parse_entries(data[12:-20], version, count, index_path, budget)
    _parse_extensions(data[12:-20], end, index_path, budget)
    return tuple(entries)
