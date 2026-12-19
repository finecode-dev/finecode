"""Supplying the personal layer from the host root and the templates."""

from __future__ import annotations

import enum
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from finecode_hub.create.home import SettingsUnmergeable, check_mergeable
from finecode_hub.create.roots import (
    HostEntryKind,
    ProtectedPaths,
    check_host_root,
    host_entry,
)
from finecode_hub.errors import Concerns, HubRefusal, ReasonName
from finecode_hub.gitsafe.limits import Budget
from finecode_hub.products.definition import (
    CLAUDE_SETTINGS,
    CODEX_CONFIG,
    MAX_TEMPLATE_BYTES,
    ProductDefinition,
)
from finecode_hub.products.reader import (
    PublishedEntryKind,
    UnsuppliedCause,
    published_entry,
)


class FileList(enum.StrEnum):
    PERSONAL = "personal_files"
    HOME = "home_files"


@dataclass(frozen=True)
class SuppliedFile:
    file_list: FileList
    path: PurePosixPath
    root: str
    from_host: bool
    data: bytes


@dataclass(frozen=True)
class SuppliedLayer:
    host_dir: Path | None
    files: tuple[SuppliedFile, ...]


def _refused(
    file_list: FileList,
    path: PurePosixPath,
    cause: UnsuppliedCause,
    root: str | None = None,
) -> HubRefusal:
    concerns: Concerns = {
        "fileList": file_list.value,
        "path": path.as_posix(),
        "cause": cause.value,
    }
    if root is not None:
        concerns["root"] = root
    if cause is UnsuppliedCause.TOO_LARGE:
        concerns["limit"] = MAX_TEMPLATE_BYTES
    message = f"Listed file is not supplied: {path.as_posix()} ({cause.value})"
    if root is not None:
        message = (
            f"Listed file is not supplied: {path.as_posix()} at {root} ({cause.value})"
        )
    return HubRefusal(ReasonName.FILE_UNSUPPLIED, message, **concerns)


def supply_layer(
    definition: ProductDefinition,
    *,
    host_dir: Path | None,
    primary_repo: Path,
    commit: str,
    protected: ProtectedPaths,
    mountinfo: str,
    budget: Budget,
) -> SuppliedLayer:
    """Check and read every listed personal and home file.

    The host root comes first, then each template directory in
    order; the first root with an entry decides. The first
    unsupplied file in definition order is refused naming it.
    """
    if host_dir is not None:
        check_host_root(host_dir, protected, mountinfo)
    supplied: list[SuppliedFile] = []
    groups = (
        (FileList.PERSONAL, definition.personal_files, PurePosixPath("source")),
        (FileList.HOME, definition.home_files, PurePosixPath("home")),
    )
    for file_list, paths, prefix in groups:
        for path in paths:
            relative = prefix / path
            found: SuppliedFile | None = None
            if host_dir is not None:
                entry = host_entry(host_dir, relative, budget=budget)
                if entry.kind is HostEntryKind.FILE:
                    assert entry.data is not None
                    found = SuppliedFile(
                        file_list, path, str(host_dir), True, entry.data
                    )
                elif entry.kind is HostEntryKind.UNSUPPLIED:
                    assert entry.cause is not None
                    raise _refused(file_list, path, entry.cause, str(host_dir))
            if found is None:
                for template in definition.templates:
                    entry = published_entry(
                        primary_repo, commit, template, relative, budget=budget
                    )
                    if entry.kind is PublishedEntryKind.FILE:
                        assert entry.data is not None
                        found = SuppliedFile(
                            file_list, path, template.as_posix(), False, entry.data
                        )
                        break
                    if entry.kind is PublishedEntryKind.UNSUPPLIED:
                        assert entry.cause is not None
                        raise _refused(
                            file_list, path, entry.cause, template.as_posix()
                        )
            if found is None:
                raise _refused(file_list, path, UnsuppliedCause.NO_ROOT)
            if file_list is FileList.HOME and path in (CLAUDE_SETTINGS, CODEX_CONFIG):
                try:
                    check_mergeable(path, found.data)
                except SettingsUnmergeable as exc:
                    raise _refused(
                        file_list, path, UnsuppliedCause.NOT_MERGEABLE, found.root
                    ) from exc
            supplied.append(found)
    return SuppliedLayer(host_dir=host_dir, files=tuple(supplied))
