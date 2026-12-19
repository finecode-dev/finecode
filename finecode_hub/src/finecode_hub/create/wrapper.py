"""Making a workspace wrapper and writing a new workspace's files."""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import tomli_w

from finecode_hub.boundaries.engine import ContainerEngine
from finecode_hub.boundaries.targets import hold_window, listed_empty_paths
from finecode_hub.create.clones import CloneWritten, inside_path, write_clone
from finecode_hub.create.confine import (
    ConfinedTree,
    CreateWriteFailed,
    DirIdentity,
    WriteFailureCause,
)
from finecode_hub.create.home import claude_settings, codex_config
from finecode_hub.create.roots import HostEntryKind, host_entry
from finecode_hub.create.supply import FileList, SuppliedFile, SuppliedLayer
from finecode_hub.gitsafe.limits import Budget, Limits
from finecode_hub.gitsafe.repository import PathMapping
from finecode_hub.paths import HubPaths
from finecode_hub.products.definition import (
    CLAUDE_SETTINGS,
    CODEX_CONFIG,
    HUB_HOME_DIRS,
)
from finecode_hub.products.records import ProductData, StoreStatus


@dataclass(frozen=True)
class MadeWrapper:
    wrapper: Path
    identity: DirIdentity


@dataclass(frozen=True)
class WrittenWorkspace:
    clones: tuple[CloneWritten, ...]
    lacking: tuple[PurePosixPath, ...]
    personal: Mapping[PurePosixPath, bytes]
    skipped: tuple[PurePosixPath, ...]


def _lstat_or_none(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CreateWriteFailed(path, WriteFailureCause.IO_ERROR, str(exc)) from exc


def _open(mode_path: Path, *, made: bool) -> DirIdentity:
    try:
        fd = os.open(mode_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        cause = (
            WriteFailureCause.SYMLINK
            if exc.errno == errno.ELOOP
            else WriteFailureCause.IO_ERROR
        )
        raise CreateWriteFailed(mode_path, cause, str(exc)) from exc
    try:
        if made:
            os.fchmod(fd, 0o755)
        entry = os.fstat(fd)
    except OSError as exc:
        raise CreateWriteFailed(
            mode_path, WriteFailureCause.IO_ERROR, str(exc)
        ) from exc
    finally:
        os.close(fd)
    return DirIdentity(device=entry.st_dev, inode=entry.st_ino)


async def make_wrapper(
    paths: HubPaths,
    engine: ContainerEngine | None,
    *,
    layout_root: Path,
    product: str,
    workspace: str,
) -> MadeWrapper:
    """Make (or adopt) ``<L>/<product>/<workspace>`` holding the window.

    The window is released before returning; nothing else is written
    under it. An empty directory a dead window listed at the wrapper
    path is adopted; any other entry there refuses naming it.
    """
    product_dir = layout_root / product
    wrapper = product_dir / workspace
    async with hold_window(paths, engine):
        listed = listed_empty_paths(paths)
        product_entry = _lstat_or_none(product_dir)
        if product_entry is not None:
            if stat.S_ISLNK(product_entry.st_mode):
                raise CreateWriteFailed(
                    product_dir, WriteFailureCause.SYMLINK, "symlink"
                )
            if not stat.S_ISDIR(product_entry.st_mode):
                raise CreateWriteFailed(
                    product_dir,
                    WriteFailureCause.ENTRY_EXISTS,
                    "not a directory",
                )
        wrapper_entry = _lstat_or_none(wrapper)
        made = wrapper_entry is None
        if wrapper_entry is not None:
            if stat.S_ISLNK(wrapper_entry.st_mode):
                raise CreateWriteFailed(wrapper, WriteFailureCause.SYMLINK, "symlink")
            if wrapper not in listed:
                raise CreateWriteFailed(
                    wrapper, WriteFailureCause.ENTRY_EXISTS, "entry exists at wrapper"
                )
        else:
            _ = wrapper.mkdir(mode=0o755, parents=True)
        if product_entry is None:
            _ = _open(product_dir, made=True)
        identity = _open(wrapper, made=made)
    return MadeWrapper(wrapper=wrapper, identity=identity)


def write_workspace(
    made: MadeWrapper,
    *,
    data: ProductData,
    workspace: str,
    layer: SuppliedLayer,
    view: PathMapping,
    budget: Budget,
) -> WrittenWorkspace:
    """Write a new workspace's files through its confined tree.

    Declaration first, then each clone, the managed flag, and the
    issues link. Nothing is written under ``<L>/.shared/`` and no
    process is started.
    """
    stores = {record.path: record for record in data.stores}

    def order(path: PurePosixPath) -> tuple[int, str]:
        return (0, "") if str(path) == "." else (1, path.as_posix())

    repositories = sorted(data.definition.repositories, key=lambda r: order(r.path))
    clones: list[CloneWritten] = []
    lacking: list[PurePosixPath] = []
    personal: dict[PurePosixPath, bytes] = {}
    skipped: list[PurePosixPath] = []

    def check_unchanged(supplied: SuppliedFile, relative: PurePosixPath) -> None:
        if not supplied.from_host or layer.host_dir is None:
            return
        entry = host_entry(layer.host_dir, relative, budget=budget)
        if entry.kind is not HostEntryKind.FILE or entry.data != supplied.data:
            raise CreateWriteFailed(
                layer.host_dir / relative,
                WriteFailureCause.FILE_CHANGED,
                "host file changed since it was checked",
            )

    def under_lacking(path: PurePosixPath) -> bool:
        for repo in lacking:
            if str(repo) == "." or path.parts[: len(repo.parts)] == repo.parts:
                return True
        return False

    with ConfinedTree.open(made.wrapper, made.identity) as tree:
        declaration = {
            "format_version": 1,
            "source_root": "source",
            "envs_root": "envs",
            "mounted_at": inside_path(made.wrapper, view).as_posix(),
        }
        tree.write_file(
            PurePosixPath("finecode-layout.toml"),
            tomli_w.dumps(declaration).encode(),
        )
        for repository in repositories:
            record = stores.get(repository.path)
            if (
                record is None
                or record.status is StoreStatus.MISSING
                or record.store is None
            ):
                lacking.append(repository.path)
                continue
            clones.append(
                write_clone(
                    tree,
                    path=repository.path,
                    store=record.store,
                    view=view,
                    workspace=workspace,
                    primary=str(repository.path) == ".",
                    limits=Limits(),
                    budget=budget,
                )
            )
        flag_dir = PurePosixPath("source/.git/finecode")
        tree.make_dir(flag_dir)
        tree.write_file(
            flag_dir / "managed-workspace.toml",
            b"format_version = 1\nlayout_file = '../finecode-layout.toml'\n",
        )
        tree.make_symlink(PurePosixPath("source/issues"), "../../../.shared/issues")
        for supplied in layer.files:
            if supplied.file_list is not FileList.PERSONAL:
                continue
            if under_lacking(supplied.path):
                skipped.append(supplied.path)
                continue
            relative = PurePosixPath("source") / supplied.path
            check_unchanged(supplied, relative)
            tree.make_dir(relative.parent)
            tree.write_file(relative, supplied.data)
            personal[supplied.path] = supplied.data
        for directory in (
            PurePosixPath("home"),
            PurePosixPath("home/.claude"),
            PurePosixPath("home/.codex"),
            *(PurePosixPath("home") / d for d in HUB_HOME_DIRS),
        ):
            tree.make_dir(directory)
        settings = {CLAUDE_SETTINGS, CODEX_CONFIG}
        for supplied in layer.files:
            if supplied.file_list is not FileList.HOME or supplied.path in settings:
                continue
            relative = PurePosixPath("home") / supplied.path
            check_unchanged(supplied, relative)
            tree.make_dir(relative.parent)
            tree.write_file(relative, supplied.data)
        supplied_by_path = {
            supplied.path: supplied
            for supplied in layer.files
            if supplied.file_list is FileList.HOME
        }
        claude_supplied = supplied_by_path.get(CLAUDE_SETTINGS)
        if claude_supplied is not None:
            check_unchanged(claude_supplied, PurePosixPath("home") / CLAUDE_SETTINGS)
        issues_dir = inside_path(view.host / ".shared" / "issues", view)
        tree.write_file(
            PurePosixPath("home") / CLAUDE_SETTINGS,
            claude_settings(
                claude_supplied.data if claude_supplied is not None else None,
                issues_dir=issues_dir,
            ),
        )
        codex_supplied = supplied_by_path.get(CODEX_CONFIG)
        if codex_supplied is not None:
            check_unchanged(codex_supplied, PurePosixPath("home") / CODEX_CONFIG)
        tree.write_file(
            PurePosixPath("home") / CODEX_CONFIG,
            codex_config(
                codex_supplied.data if codex_supplied is not None else None,
                source_dir=inside_path(made.wrapper / "source", view),
            ),
        )
    return WrittenWorkspace(
        clones=tuple(clones),
        lacking=tuple(lacking),
        personal=personal,
        skipped=tuple(skipped),
    )
