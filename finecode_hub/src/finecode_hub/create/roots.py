"""The host templates root: where it may lie and what it supplies."""

from __future__ import annotations

import enum
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.limits import Budget
from finecode_hub.products.definition import MAX_TEMPLATE_BYTES
from finecode_hub.products.reader import UnsuppliedCause


class HostDirCause(enum.StrEnum):
    MISSING = "missing"
    SYMLINK = "symlink"
    NOT_DIRECTORY = "not-directory"
    UNREADABLE = "unreadable"
    UNDER_LAYOUT_ROOT = "under-layout-root"
    CONTAINS_LAYOUT_ROOT = "contains-layout-root"
    UNDER_STATE_DIR = "under-state-dir"
    UNDER_ENDPOINTS = "under-endpoints-root"
    MOUNT_REACHES = "mount-reaches"


@dataclass(frozen=True)
class ProtectedPaths:
    """What a host directory may not reach."""

    layout_root: Path
    state_dir: Path
    endpoints_root: Path


@dataclass(frozen=True)
class HostEntry:
    kind: HostEntryKind
    data: bytes | None = None
    cause: UnsuppliedCause | None = None


class HostEntryKind(enum.Enum):
    ABSENT = enum.auto()
    FILE = enum.auto()
    UNSUPPLIED = enum.auto()


_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")


def _refusal(host_dir: Path, cause: HostDirCause, detail: str) -> HubRefusal:
    return HubRefusal(
        ReasonName.TEMPLATES_HOST_DIR_UNUSABLE,
        f"Templates host directory is unusable: {host_dir} ({detail})",
        path=str(host_dir),
        cause=cause.value,
    )


def _at_or_below(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _parse_mountinfo(mountinfo: str) -> list[tuple[str, PurePosixPath, PurePosixPath]]:
    mounts: list[tuple[str, PurePosixPath, PurePosixPath]] = []
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue

        def decode(text: str) -> str:
            return _OCTAL_ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), text)

        mounts.append(
            (
                fields[2],
                PurePosixPath(decode(fields[3])),
                PurePosixPath(decode(fields[4])),
            )
        )
    return mounts


def _mount_reaches(host_real: Path, protected: ProtectedPaths, mountinfo: str) -> bool:
    mounts = _parse_mountinfo(mountinfo)
    if not mounts:
        return False
    for raw in (protected.layout_root, protected.state_dir, protected.endpoints_root):
        target = Path(os.path.realpath(raw))
        containing = None
        for device, root, point in mounts:
            point_path = Path(point.as_posix())
            if _at_or_below(target, point_path) and (
                containing is None or len(point_path.parts) > len(containing[2].parts)
            ):
                containing = (device, root, point)
        if containing is None:
            continue
        device, mount_root, mount_point = containing
        relative = target.relative_to(Path(mount_point.as_posix()))
        fs_path = (
            mount_root / relative.as_posix() if str(relative) != "." else mount_root
        )
        for other_device, other_root, other_point in mounts:
            other_path = Path(other_point.as_posix())
            if not _at_or_below(other_path, host_real):
                continue
            if other_device != device:
                continue
            if (
                other_root == fs_path
                or other_root.parts == fs_path.parts[: len(other_root.parts)]
                or fs_path.parts == other_root.parts[: len(fs_path.parts)]
            ):
                return True
    return False


def check_host_root(host_dir: Path, protected: ProtectedPaths, mountinfo: str) -> None:
    """Refuse a host directory that is unsafe in the plan's order.

    Missing, unreadable, a symlink, not a directory, under or
    containing the layout root, under the state directory or the
    endpoints root, or holding a mount that reaches one of them.
    """
    try:
        entry = os.lstat(host_dir)
    except FileNotFoundError as exc:
        raise _refusal(host_dir, HostDirCause.MISSING, "missing") from exc
    except OSError as exc:
        raise _refusal(host_dir, HostDirCause.UNREADABLE, str(exc)) from exc
    if stat.S_ISLNK(entry.st_mode):
        raise _refusal(host_dir, HostDirCause.SYMLINK, "symlink")
    if not stat.S_ISDIR(entry.st_mode):
        raise _refusal(host_dir, HostDirCause.NOT_DIRECTORY, "not a directory")
    candidate = Path(os.path.realpath(host_dir))
    layout_root = Path(os.path.realpath(protected.layout_root))
    state_dir = Path(os.path.realpath(protected.state_dir))
    endpoints_root = Path(os.path.realpath(protected.endpoints_root))
    if _at_or_below(candidate, layout_root):
        raise _refusal(
            host_dir, HostDirCause.UNDER_LAYOUT_ROOT, "under the layout root"
        )
    if layout_root != candidate and _at_or_below(layout_root, candidate):
        raise _refusal(
            host_dir, HostDirCause.CONTAINS_LAYOUT_ROOT, "contains the layout root"
        )
    if _at_or_below(candidate, state_dir):
        raise _refusal(
            host_dir, HostDirCause.UNDER_STATE_DIR, "under the state directory"
        )
    if _at_or_below(candidate, endpoints_root):
        raise _refusal(
            host_dir, HostDirCause.UNDER_ENDPOINTS, "under the endpoints root"
        )
    if _mount_reaches(candidate, protected, mountinfo):
        raise _refusal(
            host_dir, HostDirCause.MOUNT_REACHES, "a mount reaches a protected path"
        )


def host_entry(host_dir: Path, relative: PurePosixPath, *, budget: Budget) -> HostEntry:
    """Read one entry below the host root, walking by ``lstat``.

    A missing component, or a regular file where a directory is
    expected, is ABSENT; a symlink component is UNSUPPLIED(SYMLINK);
    at the path, a non-regular or unreadable or over-bound file is
    UNSUPPLIED with its cause.
    """
    budget.check()
    parts = relative.parts
    if not parts:
        return HostEntry(HostEntryKind.ABSENT)
    current = host_dir
    for index, part in enumerate(parts):
        current = current / part
        try:
            entry = os.lstat(current)
        except (FileNotFoundError, NotADirectoryError):
            return HostEntry(HostEntryKind.ABSENT)
        except OSError:
            if index == len(parts) - 1:
                return HostEntry(
                    HostEntryKind.UNSUPPLIED, cause=UnsuppliedCause.UNREADABLE
                )
            return HostEntry(HostEntryKind.ABSENT)
        if stat.S_ISLNK(entry.st_mode):
            return HostEntry(HostEntryKind.UNSUPPLIED, cause=UnsuppliedCause.SYMLINK)
        if index < len(parts) - 1:
            if not stat.S_ISDIR(entry.st_mode):
                return HostEntry(HostEntryKind.ABSENT)
            continue
        if not stat.S_ISREG(entry.st_mode):
            return HostEntry(
                HostEntryKind.UNSUPPLIED, cause=UnsuppliedCause.NOT_REGULAR
            )
        if entry.st_size > MAX_TEMPLATE_BYTES:
            return HostEntry(HostEntryKind.UNSUPPLIED, cause=UnsuppliedCause.TOO_LARGE)
        try:
            descriptor = os.open(current, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return HostEntry(HostEntryKind.UNSUPPLIED, cause=UnsuppliedCause.UNREADABLE)
        try:
            chunks: list[bytes] = []
            total = 0
            while True:
                budget.check()
                chunk = os.read(descriptor, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > MAX_TEMPLATE_BYTES:
                    return HostEntry(
                        HostEntryKind.UNSUPPLIED, cause=UnsuppliedCause.TOO_LARGE
                    )
        except OSError:
            return HostEntry(HostEntryKind.UNSUPPLIED, cause=UnsuppliedCause.UNREADABLE)
        finally:
            os.close(descriptor)
        return HostEntry(HostEntryKind.FILE, data=b"".join(chunks))
    return HostEntry(HostEntryKind.ABSENT)
