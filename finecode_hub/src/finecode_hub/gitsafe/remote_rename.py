"""Renaming a clone's `hub` remote to `store`, in the Hub's own code.

Three phases (P4b-D1): copy every hub ref and reflog under `store`,
switch the config in one atomic replace, then delete the hub names.
At every instant the config names exactly one remote, and that remote
holds every ref and reflog the clone had. No git process runs on a
clone; every read and edit is file work under git's lock files.
"""

from __future__ import annotations

import contextlib
import enum
import errno
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from .config import ConfigDocument, parse_config
from .errors import GitSafetyError, ReadRefusalCause
from .fs import read_regular_file
from .limits import Budget, Limits
from .writer import StoreWriteCause, StoreWriteError, _makedirs_below, _take_lock

OLD_REMOTE: Final = b"hub"
STORE_REMOTE: Final = b"store"

HUB_REFS: Final = b"refs/remotes/hub"
STORE_REFS: Final = b"refs/remotes/store"
HUB_LOGS: Final = b"logs/refs/remotes/hub"
STORE_LOGS: Final = b"logs/refs/remotes/store"


class RemoteRenameCause(enum.StrEnum):
    """Why a rename step refused or did not finish."""

    STORE_REMOTE_ELSEWHERE = "store-remote-elsewhere"
    REFTABLE = "reftable"
    WORKTREE_CONFIG = "worktree-config"
    CONFIG_INCLUDE = "config-include"
    STORE_REFS_EXIST = "store-refs-exist"
    UNSUPPORTED_LAYOUT = "unsupported-layout"
    LOCKED = "locked"
    HUB_REF_CHANGED = "hub-ref-changed"
    LIMIT_EXCEEDED = "limit-exceeded"
    IO_ERROR = "io-error"


REFUSAL_CAUSES: Final[frozenset[RemoteRenameCause]] = frozenset(
    {
        RemoteRenameCause.STORE_REMOTE_ELSEWHERE,
        RemoteRenameCause.REFTABLE,
        RemoteRenameCause.WORKTREE_CONFIG,
        RemoteRenameCause.CONFIG_INCLUDE,
        RemoteRenameCause.STORE_REFS_EXIST,
        RemoteRenameCause.UNSUPPORTED_LAYOUT,
    }
)

_ACCEPTED_EXTENSIONS: Final = frozenset(
    {
        b"noop",
        b"objectformat",
        b"refstorage",
        b"worktreeconfig",
        b"preciousobjects",
        b"relativeworktrees",
    }
)

_FALSE_VALUES: Final = frozenset({b"false", b"no", b"off", b"0", b""})


class RemoteRenameError(Exception):
    """A rename refused or unfinished, carrying its named cause."""

    def __init__(
        self,
        cause: RemoteRenameCause,
        path: Path | None = None,
        detail: str = "",
    ) -> None:
        super().__init__(f"{cause.value}: {detail}")
        self.cause = cause
        self.path = path
        self.detail = detail


class RenamePhase(enum.Enum):
    """Where a clone sits in the rename, by what its config names."""

    NOTHING = "nothing"
    COPY = "copy"
    CLEANUP = "cleanup"


def _unsupported(path: Path, detail: str) -> RemoteRenameError:
    return RemoteRenameError(RemoteRenameCause.UNSUPPORTED_LAYOUT, path, detail)


def _map_safety_error(exc: GitSafetyError, path: Path | None) -> RemoteRenameError:
    where = exc.path if exc.path is not None else path
    if exc.cause is ReadRefusalCause.LIMIT_EXCEEDED:
        return RemoteRenameError(RemoteRenameCause.LIMIT_EXCEEDED, where, exc.detail)
    if exc.cause is ReadRefusalCause.UNSAFE_PATH:
        return _unsupported(where or path or Path("."), exc.detail)
    return RemoteRenameError(RemoteRenameCause.IO_ERROR, where, exc.detail)


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _unsupported(path, f"cannot stat: {exc}") from exc


def _require_real_directory(path: Path) -> None:
    entry = _lstat(path)
    if entry is None:
        raise _unsupported(path, "missing directory")
    if stat.S_ISLNK(entry.st_mode):
        raise _unsupported(path, "symlink in repository path")
    if not stat.S_ISDIR(entry.st_mode):
        raise _unsupported(path, "not a directory")


def _check_components(root: Path, relative: Path) -> None:
    """Refuse a symlink in any component of `relative` below `root`."""
    current = root
    for part in relative.parts:
        current = current / part
        entry = _lstat(current)
        if entry is None:
            return
        if stat.S_ISLNK(entry.st_mode):
            raise _unsupported(current, "symlink in repository path")


def _read_bounded(path: Path, *, root: Path, limits: Limits, budget: Budget) -> bytes:
    budget.check()
    try:
        return read_regular_file(
            path, root=root, max_bytes=limits.max_metadata_bytes, budget=budget
        )
    except FileNotFoundError as exc:
        raise RemoteRenameError(
            RemoteRenameCause.IO_ERROR, path, "missing file"
        ) from exc
    except GitSafetyError as exc:
        raise _map_safety_error(exc, path) from exc


def _packed_ref_names(
    git_dir: Path, *, limits: Limits, budget: Budget
) -> dict[bytes, bytes]:
    """Packed ref name to object id bytes, peel lines dropped."""
    packed = git_dir / "packed-refs"
    if _lstat(packed) is None:
        return {}
    data = _read_bounded(packed, root=git_dir, limits=limits, budget=budget)
    names: dict[bytes, bytes] = {}
    for line in data.split(b"\n"):
        if not line or line.startswith((b"#", b"^")):
            continue
        sha, separator, refname = line.partition(b" ")
        if separator:
            names[refname] = sha
    return names


def _walk_files(directory: Path) -> list[Path]:
    """Every file below a directory (bytes-safe), refusing symlinks."""
    found: list[Path] = []
    stack = [directory]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: os.fsencode(e.name))
        except OSError as exc:
            raise RemoteRenameError(
                RemoteRenameCause.IO_ERROR, current, f"cannot list: {exc}"
            ) from exc
        for entry in entries:
            path = Path(entry.path)
            if entry.is_symlink():
                raise _unsupported(path, "symlink in repository path")
            if entry.is_dir(follow_symlinks=False):
                stack.append(path)
            elif entry.is_file(follow_symlinks=False):
                found.append(path)
    return found


def _files_below(git_dir: Path, relative: Path) -> list[Path]:
    """Files under `git_dir/relative`, or none when it does not exist."""
    _check_components(git_dir, relative)
    directory = git_dir / relative
    entry = _lstat(directory)
    if entry is None:
        return []
    if stat.S_ISLNK(entry.st_mode):
        raise _unsupported(directory, "symlink in repository path")
    if not stat.S_ISDIR(entry.st_mode):
        raise _unsupported(directory, "not a directory")
    return _walk_files(directory)


def _dirs_below(git_dir: Path, relative: Path) -> list[Path]:
    """Every directory at or below `git_dir/relative`, itself included."""
    _check_components(git_dir, relative)
    directory = git_dir / relative
    entry = _lstat(directory)
    if entry is None:
        return []
    if stat.S_ISLNK(entry.st_mode):
        raise _unsupported(directory, "symlink in repository path")
    if not stat.S_ISDIR(entry.st_mode):
        raise _unsupported(directory, "not a directory")
    found = [directory]
    stack = [directory]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: os.fsencode(e.name))
        except OSError as exc:
            raise RemoteRenameError(
                RemoteRenameCause.IO_ERROR, current, f"cannot list: {exc}"
            ) from exc
        for item in entries:
            path = Path(item.path)
            if item.is_symlink():
                raise _unsupported(path, "symlink in repository path")
            if item.is_dir(follow_symlinks=False):
                found.append(path)
                stack.append(path)
    return found


def _rmdir_if_empty(directory: Path) -> bool:
    try:
        os.rmdir(directory)
    except OSError as exc:
        if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
            return False
        if isinstance(exc, FileNotFoundError):
            return False
        raise RemoteRenameError(
            RemoteRenameCause.IO_ERROR, directory, f"cannot remove: {exc}"
        ) from exc
    return True


def _has_hub_leftovers(git_dir: Path, *, limits: Limits, budget: Budget) -> bool:
    budget.check()
    if _files_below(git_dir, Path("refs/remotes/hub")):
        return True
    packed = _packed_ref_names(git_dir, limits=limits, budget=budget)
    if any(name.startswith(HUB_REFS + b"/") for name in packed):
        return True
    return bool(_files_below(git_dir, Path("logs/refs/remotes/hub")))


def _has_refs_under(
    git_dir: Path, relative: Path, prefix: bytes, *, limits: Limits, budget: Budget
) -> bool:
    budget.check()
    if _files_below(git_dir, relative):
        return True
    packed = _packed_ref_names(git_dir, limits=limits, budget=budget)
    return any(name.startswith(prefix + b"/") for name in packed)


class RemoteRename:
    """One clone's rename, inspected and ready to step (Task 4b.3)."""

    def __init__(
        self,
        worktree: Path,
        phase: RenamePhase,
        *,
        git_dir: Path,
        config_data: bytes,
        document: ConfigDocument,
        limits: Limits,
        budget: Budget,
        resume: bool,
    ) -> None:
        self.worktree = worktree
        self.phase = phase
        self._git_dir = git_dir
        self._config_data = config_data
        self._document = document
        self._limits = limits
        self._budget = budget
        self._resume = resume

    # Order invariant (P4b-D1): every store ref and reflog is written
    # before the config switch, and nothing under `hub` is deleted before
    # it. Restate this beside any change to the step order.
    def steps(self) -> Iterator[None]:
        """Yield once per clone change; ends when the rename is complete."""
        if self.phase is RenamePhase.COPY:
            yield from self._copy_steps()
            self._switch_step()
            yield None
            yield from self._cleanup_steps()
        elif self.phase is RenamePhase.CLEANUP:
            yield from self._cleanup_steps()
        elif self.phase is RenamePhase.NOTHING and self._has_store_remote():
            # A kill at the last rmdir leaves only empty hub dirs; a
            # rerun finishes those even though no ref or reflog remains.
            yield from self._remove_empty_hub_dirs()

    def _has_store_remote(self) -> bool:
        return any(
            h.section == b"remote" and h.subsection == STORE_REMOTE
            for h in self._document.headers
        )

    def _path(self, relative: bytes) -> Path:
        return Path(os.fsdecode(os.path.join(os.fsencode(self._git_dir), relative)))

    def _makedirs(self, directory: Path) -> None:
        try:
            _makedirs_below(self._git_dir, directory)
        except StoreWriteError as exc:
            raise _map_write_error(exc) from exc

    def _locked_write(self, destination: Path, lock: Path, content: bytes) -> None:
        """Write `content` by lock file and rename; a held lock refuses."""
        self._budget.check()
        self._makedirs(lock.parent)
        self._makedirs(destination.parent)
        try:
            fd = _take_lock(lock)
        except StoreWriteError as exc:
            raise _map_write_error(exc) from exc
        moved = False
        try:
            try:
                view = memoryview(content)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
            except OSError as exc:
                raise RemoteRenameError(
                    RemoteRenameCause.IO_ERROR, lock, f"cannot write: {exc}"
                ) from exc
            try:
                os.close(fd)
            except OSError as exc:
                raise RemoteRenameError(
                    RemoteRenameCause.IO_ERROR, lock, f"cannot write: {exc}"
                ) from exc
            fd = -1
            try:
                os.replace(lock, destination)
            except OSError as exc:
                raise RemoteRenameError(
                    RemoteRenameCause.IO_ERROR, destination, f"cannot write: {exc}"
                ) from exc
            moved = True
        finally:
            if fd != -1:
                with contextlib.suppress(OSError):
                    os.close(fd)
            if not moved and os.path.lexists(lock):
                with contextlib.suppress(OSError):
                    os.unlink(lock)

    def _hub_ref_contents(self) -> list[tuple[bytes, bytes]]:
        """(suffix, content) for every hub ref; loose wins over packed."""
        hub_dir = self._path(b"refs/remotes/hub")
        contents: dict[bytes, bytes] = {}
        for path in _files_below(self._git_dir, Path("refs/remotes/hub")):
            suffix = os.path.relpath(os.fsencode(path), os.fsencode(hub_dir))
            if suffix.endswith(b".lock"):
                continue
            contents[suffix] = _read_bounded(
                path, root=self._git_dir, limits=self._limits, budget=self._budget
            )
        packed = _packed_ref_names(
            self._git_dir, limits=self._limits, budget=self._budget
        )
        prefix = HUB_REFS + b"/"
        for name, sha in packed.items():
            if name.startswith(prefix):
                suffix = name[len(prefix) :]
                _ = contents.setdefault(suffix, sha + b"\n")
        return sorted(contents.items())

    def _switch_step(self) -> None:
        """One atomic config replace: hub becomes store, never both."""
        destination = self._git_dir / "config"
        lock = self._git_dir / "config.lock"
        self._locked_write(destination, lock, self._rewritten_config())

    def _rewritten_config(self) -> bytes:
        data = self._config_data
        document = self._document
        store_pairs = {
            (entry.key, entry.value)
            for entry in document.entries
            if entry.section == b"remote" and entry.subsection == STORE_REMOTE
        }
        has_store = any(
            h.section == b"remote" and h.subsection == STORE_REMOTE
            for h in document.headers
        )
        replacements: list[tuple[tuple[int, int], bytes]] = []

        def replacement(span: tuple[int, int], body: bytes) -> bytes:
            if body and data[span[1] - 1 : span[1]] == b"\n":
                return body + b"\n"
            return body

        replacements.extend(
            (
                header.span,
                replacement(header.span, b'[remote "store"]'),
            )
            for header in document.headers
            if header.section == b"remote" and header.subsection == OLD_REMOTE
        )
        for entry in document.entries:
            new_value: bytes | None = None
            drop = False
            if entry.section == b"remote" and entry.subsection == OLD_REMOTE:
                if entry.key == b"fetch":
                    new_value = _moved_refspec(entry.value)
                effective = new_value if new_value is not None else entry.value
                if has_store and (entry.key, effective) in store_pairs:
                    drop = True
                    new_value = None
            elif entry.section == b"branch":
                new_value = _moved_branch_value(entry.value)
            elif (
                entry.section == b"remote"
                and entry.subsection is None
                and entry.key == b"pushdefault"
                and entry.value == OLD_REMOTE
            ):
                new_value = STORE_REMOTE
            if drop:
                replacements.append((entry.span, b""))
            elif new_value is not None and new_value != entry.value:
                body = b"\t" + entry.key + b" = " + _quoted(new_value)
                replacements.append((entry.span, replacement(entry.span, body)))
        replacements.sort()
        out = bytearray()
        pos = 0
        for span, body in replacements:
            out += data[pos : span[0]]
            out += body
            pos = span[1]
        out += data[pos:]
        return bytes(out)

    def _check_store_copies(
        self, suffix: bytes, ref_path: Path, *, check_ref: bool = True
    ) -> None:
        """Refuse deleting a hub ref whose store copy is not complete."""
        if check_ref:
            store_ref = self._path(STORE_REFS + b"/" + suffix)
            packed = _packed_ref_names(
                self._git_dir, limits=self._limits, budget=self._budget
            )
            if _lstat(store_ref) is None and (STORE_REFS + b"/" + suffix) not in packed:
                raise RemoteRenameError(
                    RemoteRenameCause.HUB_REF_CHANGED,
                    ref_path,
                    "store ref is missing",
                )
        hub_log = self._path(HUB_LOGS + b"/" + suffix)
        if _lstat(hub_log) is not None:
            hub_data = _read_bounded(
                hub_log, root=self._git_dir, limits=self._limits, budget=self._budget
            )
            store_log = self._path(STORE_LOGS + b"/" + suffix)
            if _lstat(store_log) is None:
                raise RemoteRenameError(
                    RemoteRenameCause.HUB_REF_CHANGED,
                    ref_path,
                    "store reflog is missing",
                )
            store_data = _read_bounded(
                store_log, root=self._git_dir, limits=self._limits, budget=self._budget
            )
            if not store_data.startswith(hub_data):
                raise RemoteRenameError(
                    RemoteRenameCause.HUB_REF_CHANGED,
                    ref_path,
                    "hub reflog changed since the copy",
                )

    def _delete_hub_ref(self, suffix: bytes) -> None:
        ref_path = self._path(HUB_REFS + b"/" + suffix)
        lock = self._path(HUB_REFS + b"/" + suffix + b".lock")
        self._budget.check()
        self._makedirs(lock.parent)
        try:
            fd = _take_lock(lock)
        except StoreWriteError as exc:
            raise _map_write_error(exc) from exc
        try:
            self._check_store_copies(suffix, ref_path)
            try:
                os.unlink(ref_path)
            except OSError as exc:
                raise RemoteRenameError(
                    RemoteRenameCause.IO_ERROR, ref_path, f"cannot delete: {exc}"
                ) from exc
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)
            with contextlib.suppress(OSError):
                os.unlink(lock)

    def _cleanup_steps(self) -> Iterator[None]:
        hub_refs_dir = self._path(HUB_REFS)
        loose: list[bytes] = []
        for path in _files_below(self._git_dir, Path("refs/remotes/hub")):
            suffix = os.path.relpath(os.fsencode(path), os.fsencode(hub_refs_dir))
            if not suffix.endswith(b".lock"):
                loose.append(suffix)
        for suffix in sorted(loose):
            self._delete_hub_ref(suffix)
            yield None
        hub_logs_dir = self._path(HUB_LOGS)
        for source in _files_below(self._git_dir, Path("logs/refs/remotes/hub")):
            suffix = os.path.relpath(os.fsencode(source), os.fsencode(hub_logs_dir))
            if suffix.endswith(b".lock"):
                continue
            ref_path = self._path(HUB_REFS + b"/" + suffix)
            self._check_store_copies(suffix, ref_path, check_ref=False)
            try:
                os.unlink(source)
            except OSError as exc:
                raise RemoteRenameError(
                    RemoteRenameCause.IO_ERROR, source, f"cannot delete: {exc}"
                ) from exc
            yield None
        packed_step = self._packed_cleanup()
        if packed_step:
            yield None
        yield from self._remove_empty_hub_dirs()

    def _packed_cleanup(self) -> bool:
        """Rewrite packed-refs without hub entries; one locked step."""
        packed_path = self._git_dir / "packed-refs"
        if _lstat(packed_path) is None:
            return False
        data = _read_bounded(
            packed_path, root=self._git_dir, limits=self._limits, budget=self._budget
        )
        kept: list[bytes] = []
        dropping = False
        found = False
        for line in data.splitlines(keepends=True):
            stripped = line.rstrip(b"\r\n")
            if not stripped or stripped.startswith(b"#"):
                kept.append(line)
                dropping = False
                continue
            if stripped.startswith(b"^"):
                if not dropping:
                    kept.append(line)
                continue
            _sha, separator, refname = stripped.partition(b" ")
            dropping = bool(
                separator
                and (refname == HUB_REFS or refname.startswith(HUB_REFS + b"/"))
            )
            found = found or dropping
            if not dropping:
                kept.append(line)
        if not found:
            return False
        lock = self._git_dir / "packed-refs.lock"
        self._locked_write(packed_path, lock, b"".join(kept))
        return True

    def _remove_empty_hub_dirs(self) -> Iterator[None]:
        for base in (Path("refs/remotes/hub"), Path("logs/refs/remotes/hub")):
            for path in _files_below(self._git_dir, base):
                if os.fsencode(path).endswith(b".lock"):
                    raise RemoteRenameError(
                        RemoteRenameCause.LOCKED, path, "lock file remains"
                    )
        for base in (
            Path("refs/remotes/hub"),
            Path("logs/refs/remotes/hub"),
        ):
            directories = _dirs_below(self._git_dir, base)
            deepest = sorted(
                directories,
                key=lambda p: len(p.relative_to(self._git_dir).parts),
                reverse=True,
            )
            for directory in deepest:
                if _rmdir_if_empty(directory):
                    yield None

    def _copy_steps(self) -> Iterator[None]:
        for suffix, content in self._hub_ref_contents():
            destination = self._path(b"refs/remotes/store/" + suffix)
            lock = self._path(b"refs/remotes/store/" + suffix + b".lock")
            self._locked_write(destination, lock, _moved_content(content))
            yield None
        logs_dir = self._path(b"logs/refs/remotes/hub")
        for source in _files_below(self._git_dir, Path("logs/refs/remotes/hub")):
            suffix = os.path.relpath(os.fsencode(source), os.fsencode(logs_dir))
            if suffix.endswith(b".lock"):
                continue
            content = _read_bounded(
                source, root=self._git_dir, limits=self._limits, budget=self._budget
            )
            destination = self._path(b"logs/refs/remotes/store/" + suffix)
            lock = self._path(b"refs/remotes/store/" + suffix + b".lock")
            self._locked_write(destination, lock, content)
            yield None


def _map_write_error(exc: StoreWriteError) -> RemoteRenameError:
    if exc.cause is StoreWriteCause.LOCKED:
        return RemoteRenameError(RemoteRenameCause.LOCKED, exc.path, exc.detail)
    if exc.cause is StoreWriteCause.UNSAFE_PATH:
        return RemoteRenameError(
            RemoteRenameCause.UNSUPPORTED_LAYOUT, exc.path, exc.detail
        )
    return RemoteRenameError(RemoteRenameCause.IO_ERROR, exc.path, exc.detail)


def _moved_refspec(value: bytes) -> bytes | None:
    """A fetch refspec's hub destination moves under store."""
    source, separator, destination = value.partition(b":")
    if not separator:
        return None
    if destination == HUB_REFS or destination.startswith(HUB_REFS + b"/"):
        moved = STORE_REFS + destination[len(HUB_REFS) :]
        return source + b":" + moved
    return None


def _moved_branch_value(value: bytes) -> bytes | None:
    """A branch-section value naming hub names store instead."""
    if value == OLD_REMOTE:
        return STORE_REMOTE
    if value.startswith(OLD_REMOTE + b"/"):
        return STORE_REMOTE + value[len(OLD_REMOTE) :]
    if value == HUB_REFS or value.startswith(HUB_REFS + b"/"):
        return STORE_REFS + value[len(HUB_REFS) :]
    return None


def _quoted(value: bytes) -> bytes:
    """The value as git writes it, quoted only where git requires it."""
    needs_quote = (
        value[:1] in (b" ", b"\t")
        or value[-1:] in (b" ", b"\t")
        or any(byte in b'#;"\\\n\t\r\x08' for byte in value)
    )
    if not needs_quote:
        return value
    escaped = (
        value.replace(b"\\", b"\\\\")
        .replace(b'"', b'\\"')
        .replace(b"\n", b"\\n")
        .replace(b"\t", b"\\t")
        .replace(b"\x08", b"\\b")
    )
    return b'"' + escaped + b'"'


def _moved_content(content: bytes) -> bytes:
    """A hub symref points at the same name under store; else verbatim."""
    if content.startswith(b"ref:"):
        target = content[len(b"ref:") :].strip()
        if target == HUB_REFS or target.startswith(HUB_REFS + b"/"):
            moved = STORE_REFS + target[len(HUB_REFS) :]
            return b"ref: " + moved + b"\n"
    return content


def inspect_clone(
    worktree: Path, *, resume: bool, limits: Limits, budget: Budget
) -> RemoteRename:
    """Read a clone and name its phase, refusing unsupported layouts.

    Reads only. The order of refusals follows Task 4b.2's behaviour list.
    """
    budget.check()
    git_dir = worktree / ".git"
    _require_real_directory(git_dir)
    config_path = git_dir / "config"
    config_data = _read_bounded(config_path, root=git_dir, limits=limits, budget=budget)
    try:
        document = parse_config(config_data, config_path)
    except GitSafetyError as exc:
        raise _unsupported(config_path, exc.detail) from exc
    if document.has_include:
        raise RemoteRenameError(
            RemoteRenameCause.CONFIG_INCLUDE,
            config_path,
            "config includes are not followed",
        )
    extensions = {
        entry.key: entry.value
        for entry in document.entries
        if entry.section == b"extensions" and entry.subsection is None
    }
    refstorage = extensions.get(b"refstorage")
    if refstorage is not None and refstorage.lower() == b"reftable":
        raise RemoteRenameError(
            RemoteRenameCause.REFTABLE, config_path, "reftable ref storage"
        )
    worktree_config = extensions.get(b"worktreeconfig")
    if worktree_config is not None and worktree_config.lower() not in _FALSE_VALUES:
        raise RemoteRenameError(
            RemoteRenameCause.WORKTREE_CONFIG,
            config_path,
            "extensions.worktreeConfig is set",
        )
    for name, value in extensions.items():
        if name not in _ACCEPTED_EXTENSIONS:
            raise _unsupported(config_path, f"unsupported extension {name!r}")
        if name == b"objectformat" and value.lower() != b"sha1":
            raise _unsupported(config_path, f"unsupported object format {value!r}")
        if name == b"refstorage" and value.lower() != b"files":
            raise _unsupported(config_path, f"unsupported ref storage {value!r}")
    version_raw = document.last(b"core", None, b"repositoryformatversion")
    try:
        version = int(version_raw or b"0")
    except ValueError as exc:
        raise _unsupported(config_path, f"malformed repository version: {exc}") from exc
    if version < 0 or version > 1:
        raise _unsupported(config_path, f"unsupported repository version {version}")
    for header in document.headers:
        if header.dotted and header.section.split(b".")[0] in (
            b"remote",
            b"branch",
        ):
            raise _unsupported(config_path, "dotted section header")
    has_hub = any(
        h.section == b"remote" and h.subsection == OLD_REMOTE for h in document.headers
    )
    has_store = any(
        h.section == b"remote" and h.subsection == STORE_REMOTE
        for h in document.headers
    )
    if has_hub and has_store:
        hub_urls = document.values(b"remote", OLD_REMOTE, b"url")
        store_urls = document.values(b"remote", STORE_REMOTE, b"url")
        if store_urls != hub_urls:
            raise RemoteRenameError(
                RemoteRenameCause.STORE_REMOTE_ELSEWHERE,
                config_path,
                "remote.store has a different URL",
            )
    if has_hub:
        phase = RenamePhase.COPY
    elif (
        has_store
        and resume
        and _has_hub_leftovers(git_dir, limits=limits, budget=budget)
    ):
        phase = RenamePhase.CLEANUP
    else:
        phase = RenamePhase.NOTHING
    if (
        phase is RenamePhase.COPY
        and not resume
        and (
            _has_refs_under(
                git_dir,
                Path("refs/remotes/store"),
                STORE_REFS,
                limits=limits,
                budget=budget,
            )
            or _files_below(git_dir, Path("logs/refs/remotes/store"))
        )
    ):
        raise RemoteRenameError(
            RemoteRenameCause.STORE_REFS_EXIST,
            git_dir / "refs" / "remotes" / "store",
            "refs under store already exist",
        )
    return RemoteRename(
        worktree,
        phase,
        git_dir=git_dir,
        config_data=config_data,
        document=document,
        limits=limits,
        budget=budget,
        resume=resume,
    )
