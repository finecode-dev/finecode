"""Deciding whether clones can be removed without losing work.

Every worktree file is compared against the HEAD tree and the index by
content, never by stat data; untracked files, stashes, in-progress
states, unreachable commits, linked worktrees and unlisted nested
repositories each refuse with a named cause. A clone that cannot be read
becomes one cause and never stops the other clones; only cancellation
propagates.
"""

from __future__ import annotations

import enum
import errno
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .errors import GitSafetyError, ReadRefusalCause
from .fs import child_names, read_regular_file
from .index import IndexEntry, read_index
from .limits import Budget, Limits
from .objects import FileMode, ObjectId, ObjectKind, parse_commit, parse_tag, parse_tree
from .refs import Refs, read_refs
from .repository import Clone, PathMapping, open_clone

_LOCKFILES = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lockb",
)


@dataclass(frozen=True)
class CloneSpec:
    path: PurePosixPath
    store: Path


@dataclass(frozen=True)
class RemovalCheckRequest:
    source: Path
    clones: tuple[CloneSpec, ...]
    personal_files: Mapping[PurePosixPath, bytes]
    mappings: tuple[PathMapping, ...] = ()


class LossKind(enum.StrEnum):
    UNREADABLE = "unreadable-repository"
    UNSUPPORTED = "unsupported-format"
    LIMIT = "limit-exceeded"
    MODIFIED = "modified"
    STAGED = "staged"
    UNMERGED = "unmerged"
    UNTRACKED = "untracked"
    STASH = "stash"
    IN_PROGRESS = "in-progress"
    UNREACHABLE_COMMIT = "unreachable-commit"
    LINKED_WORKTREE = "linked-worktree"
    NESTED_REPOSITORY = "unregistered-nested-repository"


@dataclass(frozen=True)
class LossCause:
    repository: PurePosixPath
    kind: LossKind
    path: bytes | None
    detail: str


def _display(path: bytes) -> str:
    """Render a byte path printable, escaping non-UTF-8 bytes."""
    return path.decode("utf-8", errors="backslashreplace")


def _worktree_path(source: Path, rel: PurePosixPath) -> Path:
    return source.joinpath(*rel.parts)


def _is_regenerable(path: bytes, worktree: Path) -> bool:
    """Today's regenerable list, unchanged."""
    if path == b"issues" or path.startswith(b"issues/"):
        return True
    parts = path.split(b"/")
    if not parts or not parts[0]:
        return False
    if any(part == b"__pycache__" for part in parts):
        return True
    if path.endswith(b".pyc"):
        return True
    if any(
        part in (b".pytest_cache", b".ruff_cache", b".mypy_cache") for part in parts
    ):
        return True
    if parts[0] in (b".venvs", b"venvs"):
        return True
    if b"node_modules" in parts:
        index = parts.index(b"node_modules")
        prefix = parts[: index + 1]
        for base in (prefix, (), prefix[:-1]):
            for lock in _LOCKFILES:
                candidate = worktree.joinpath(
                    *[os.fsdecode(part) for part in base], lock
                )
                try:
                    if candidate.is_file():
                        return True
                except OSError:
                    continue
        return False
    if any(part.endswith(b".egg-info") for part in parts):
        return True
    return parts[0] == b"build"


def _failure_cause(repository: PurePosixPath, exc: BaseException) -> LossCause:
    """Map a clone read failure to its named cause."""
    if isinstance(exc, GitSafetyError):
        if exc.cause is ReadRefusalCause.LIMIT_EXCEEDED:
            kind = LossKind.LIMIT
        elif exc.cause is ReadRefusalCause.UNSUPPORTED_FORMAT:
            kind = LossKind.UNSUPPORTED
        else:
            kind = LossKind.UNREADABLE
        detail = f"{exc.cause.value}: {exc.detail}"
    else:
        kind = LossKind.UNREADABLE
        detail = f"unreadable-repository: {type(exc).__name__}: {exc}"
    return LossCause(repository, kind, None, detail)


class _CloneCheck:
    """All per-clone state for one removal assessment."""

    def __init__(
        self,
        clone: Clone,
        spec: CloneSpec,
        request: RemovalCheckRequest,
        limits: Limits,
    ) -> None:
        self.clone = clone
        self.spec = spec
        self.request = request
        self.limits = limits
        self.budget: Budget = clone._budget
        self.causes: list[LossCause] = []
        self.refs: Refs | None = None
        self.tree: dict[bytes, tuple[FileMode, ObjectId]] = {}
        self.index: dict[bytes, IndexEntry] = {}
        self.personal: dict[bytes, bytes] = {}
        for source_path, template in request.personal_files.items():
            try:
                relative = source_path.relative_to(spec.path)
            except ValueError:
                continue
            self.personal[os.fsencode(str(relative))] = template

    def fail(self, kind: LossKind, path: bytes | None, detail: str) -> None:
        self.causes.append(LossCause(self.spec.path, kind, path, detail))

    def read_text_capped(
        self, path: Path, root: Path, cap: int
    ) -> tuple[bool, bytes | None]:
        """File content up to cap+1 bytes; None when absent or longer."""
        try:
            data = read_regular_file(
                path, root=root, max_bytes=cap + 1, budget=self.budget
            )
        except FileNotFoundError:
            return False, None
        except GitSafetyError as exc:
            if exc.cause is ReadRefusalCause.CANCELLED:
                raise
            if exc.cause is ReadRefusalCause.LIMIT_EXCEEDED:
                return True, None
            raise
        return True, data

    def personal_suppressed(self, rel: bytes) -> bool:
        """Whether a personal template excuses this path."""
        template = self.personal.get(rel)
        if template is None:
            return False
        present, current = self.read_text_capped(
            self.clone.worktree / os.fsdecode(rel), self.clone.worktree, len(template)
        )
        if not present or current is None:
            return False
        if current != template:
            return False
        entry = self.index.get(rel)
        if entry is None:
            return True
        head = self.tree.get(rel)
        head_blob = head[1] if head is not None else None
        try:
            staged_blob = self.clone.objects.read(entry.oid).data
        except GitSafetyError as exc:
            if exc.cause is ReadRefusalCause.CANCELLED:
                raise
            return False
        except Exception:  # noqa: BLE001 -- unreadable blob never suppresses
            return False
        if bytes(entry.oid) != (bytes(head_blob) if head_blob is not None else None):
            return staged_blob == template
        return True

    def check_content(self) -> None:
        """Compare every HEAD path present in the worktree by content."""
        for rel, (mode, oid) in sorted(self.tree.items()):
            self.budget.check()
            if mode is FileMode.GITLINK:
                continue
            try:
                entry = os.lstat(self.clone.worktree / os.fsdecode(rel))
            except FileNotFoundError:
                continue
            except OSError as exc:
                if exc.errno == errno.ENOTDIR:
                    if not self.personal_suppressed(rel):
                        self.fail(LossKind.MODIFIED, rel, f"modified {_display(rel)}")
                    continue
                raise GitSafetyError(
                    ReadRefusalCause.IO_ERROR,
                    self.clone.worktree,
                    f"cannot stat {_display(rel)}: {exc}",
                ) from exc
            if stat.S_ISLNK(entry.st_mode):
                if mode is not FileMode.SYMLINK:
                    if not self.personal_suppressed(rel):
                        self.fail(LossKind.MODIFIED, rel, f"modified {_display(rel)}")
                    continue
                try:
                    target = os.readlink(self.clone.worktree / os.fsdecode(rel))
                except OSError as exc:
                    raise GitSafetyError(
                        ReadRefusalCause.IO_ERROR,
                        self.clone.worktree,
                        f"cannot read {_display(rel)}: {exc}",
                    ) from exc
                blob = self.clone.objects.read(oid).data
                if os.fsencode(target) != blob and not self.personal_suppressed(rel):
                    self.fail(LossKind.MODIFIED, rel, f"modified {_display(rel)}")
                continue
            if stat.S_ISDIR(entry.st_mode):
                if not self.personal_suppressed(rel):
                    self.fail(LossKind.MODIFIED, rel, f"modified {_display(rel)}")
                continue
            if not stat.S_ISREG(entry.st_mode):
                if not self.personal_suppressed(rel):
                    self.fail(LossKind.MODIFIED, rel, f"modified {_display(rel)}")
                continue
            if mode is FileMode.SYMLINK:
                if not self.personal_suppressed(rel):
                    self.fail(LossKind.MODIFIED, rel, f"modified {_display(rel)}")
                continue
            if bool(entry.st_mode & stat.S_IXUSR) != (mode is FileMode.EXECUTABLE):
                if not self.personal_suppressed(rel):
                    self.fail(LossKind.MODIFIED, rel, f"modified {_display(rel)}")
                continue
            blob = self.clone.objects.read(oid).data
            present, current = self.read_text_capped(
                self.clone.worktree / os.fsdecode(rel), self.clone.worktree, len(blob)
            )
            if present and current is not None and current == blob:
                continue
            if present and not self.personal_suppressed(rel):
                self.fail(LossKind.MODIFIED, rel, f"modified {_display(rel)}")

    def check_staged(self) -> None:
        """Compare every index entry against the HEAD tree."""
        for rel in sorted(self.index):
            self.budget.check()
            entry = self.index[rel]
            if entry.stage != 0:
                continue
            head = self.tree.get(rel)
            if head is None:
                differ = True
            else:
                differ = (entry.mode, bytes(entry.oid)) != (head[0], bytes(head[1]))
            if differ and not self.personal_suppressed(rel):
                self.fail(LossKind.STAGED, rel, f"staged {_display(rel)}")

    def check_unmerged(self) -> None:
        """Report every path with conflict stages, once per path."""
        seen: set[bytes] = set()
        for rel in sorted(self.index):
            self.budget.check()
            if self.index[rel].stage != 0 and rel not in seen:
                seen.add(rel)
                self.fail(LossKind.UNMERGED, rel, f"unmerged {_display(rel)}")

    def _is_delegated(self, rel: bytes) -> bool:
        """Whether a path belongs to another listed clone."""
        try:
            source_rel = self.spec.path.joinpath(os.fsdecode(rel))
        except ValueError:
            return False
        for other in self.request.clones:
            if other.path == self.spec.path:
                continue
            if source_rel == other.path or source_rel.is_relative_to(other.path):
                return True
        return False

    def walk(self, linked_inside: set[bytes]) -> tuple[list[bytes], list[bytes]]:
        """Walk the worktree: untracked files and nested repositories."""
        untracked: list[bytes] = []
        nested: list[bytes] = []
        parents: set[bytes] = set()
        for tracked in list(self.tree) + list(self.index):
            parts = tracked.split(b"/")
            for at in range(1, len(parts)):
                parents.add(b"/".join(parts[:at]))
        stack = [b""]
        while stack:
            self.budget.check()
            rel = stack.pop()
            directory = (
                self.clone.worktree
                if not rel
                else self.clone.worktree / os.fsdecode(rel)
            )
            try:
                names = child_names(
                    directory, root=self.clone.worktree, budget=self.budget
                )
            except FileNotFoundError:
                continue
            for name in names:
                child = os.fsencode(name) if not rel else rel + b"/" + os.fsencode(name)
                if child == b".git":
                    continue
                if self._is_delegated(child) or child in linked_inside:
                    continue
                if self.clone.worktree == self.request.source and child == b"issues":
                    continue
                try:
                    entry = os.lstat(directory / name)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise GitSafetyError(
                        ReadRefusalCause.IO_ERROR,
                        directory,
                        f"cannot stat: {exc}",
                    ) from exc
                if stat.S_ISDIR(entry.st_mode) and not stat.S_ISLNK(entry.st_mode):
                    if child in self.tree or child in self.index:
                        continue
                    if os.path.lexists(directory / name / ".git"):
                        nested.append(child)
                        continue
                    stack.append(child)
                    continue
                if stat.S_ISLNK(entry.st_mode):
                    if (
                        child in self.tree
                        or child in self.index
                        or child in parents
                        or _is_regenerable(child, self.clone.worktree)
                        or self.personal_suppressed(child)
                    ):
                        continue
                    untracked.append(child)
                    continue
                if not stat.S_ISREG(entry.st_mode):
                    continue
                if (
                    child in self.tree
                    or child in self.index
                    or child in parents
                    or _is_regenerable(child, self.clone.worktree)
                    or self.personal_suppressed(child)
                ):
                    continue
                untracked.append(child)
        return sorted(untracked), sorted(nested)

    def check_stash(self) -> None:
        """Report a stash entry."""
        assert self.refs is not None
        if b"refs/stash" in self.refs.refs:
            self.fail(LossKind.STASH, None, "refs/stash exists")

    def check_in_progress(self) -> None:
        """Report merge, cherry-pick, revert, bisect, sequencer, rebase state."""
        git_dir = self.clone.git_dir
        for name in (
            b"MERGE_HEAD",
            b"CHERRY_PICK_HEAD",
            b"REVERT_HEAD",
            b"BISECT_LOG",
        ):
            self.budget.check()
            if os.path.lexists(git_dir / os.fsdecode(name)):
                self.fail(
                    LossKind.IN_PROGRESS,
                    None,
                    f"{os.fsdecode(name)} present",
                )
        for name in (b"sequencer", b"rebase-merge", b"rebase-apply"):
            self.budget.check()
            if os.path.lexists(git_dir / os.fsdecode(name)):
                self.fail(
                    LossKind.IN_PROGRESS,
                    None,
                    f"{os.fsdecode(name)} present",
                )

    def _peel(self, oid: bytes) -> bytes | None:
        """Follow a ref to its commit, if it leads to one."""
        current = oid
        seen: set[bytes] = set()
        for _ in range(8):
            if current in seen:
                return None
            seen.add(current)
            try:
                found = self.clone.objects.read(ObjectId(current))
            except GitSafetyError as exc:
                if exc.cause is ReadRefusalCause.MISSING_OBJECT:
                    return None
                raise
            if found.kind is ObjectKind.COMMIT:
                return current
            if found.kind is not ObjectKind.TAG:
                return None
            target = parse_tag(found.data)
            if target.kind not in (ObjectKind.COMMIT, ObjectKind.TAG):
                return None
            current = bytes(target.oid)
        return None

    def check_unreachable(self) -> None:
        """Report own commits no ref, HEAD or linked HEAD reaches."""
        assert self.refs is not None
        tips: set[bytes] = set()
        for oid in self.refs.refs.values():
            self.budget.check()
            peeled = self._peel(bytes(oid))
            if peeled is not None:
                tips.add(peeled)
        if self.refs.head is not None:
            tips.add(bytes(self.refs.head))
        worktree_names: list[str]
        try:
            worktree_names = child_names(
                self.clone.git_dir / "worktrees",
                root=self.clone.git_dir,
                budget=self.budget,
            )
        except FileNotFoundError:
            worktree_names = []
        for name in worktree_names:
            self.budget.check()
            try:
                raw = read_regular_file(
                    self.clone.git_dir / "worktrees" / name / "HEAD",
                    root=self.clone.git_dir,
                    max_bytes=self.limits.max_metadata_bytes,
                    budget=self.budget,
                )
            except (FileNotFoundError, GitSafetyError):
                continue
            text = raw.strip()
            if text.startswith(b"ref: "):
                resolved = self.refs.refs.get(text[5:].strip())
                if resolved is not None:
                    tips.add(bytes(resolved))
            elif len(text) == 40:
                try:
                    tips.add(bytes.fromhex(text.decode("ascii")))
                except ValueError:
                    continue
        reachable: set[bytes] = set()
        stack = sorted(tips)
        while stack:
            self.budget.check()
            current = stack.pop()
            if current in reachable:
                continue
            try:
                found = self.clone.objects.read(ObjectId(current))
            except GitSafetyError as exc:
                if exc.cause is ReadRefusalCause.MISSING_OBJECT:
                    continue
                raise
            if found.kind is not ObjectKind.COMMIT:
                continue
            reachable.add(current)
            links = parse_commit(found.data)
            stack.extend(bytes(parent) for parent in links.parents)
        unreachable: list[bytes] = []
        for oid in self.clone.objects.own_object_ids():
            self.budget.check()
            raw = bytes(oid)
            if self.clone.objects.kind(oid) is not ObjectKind.COMMIT:
                continue
            if raw not in reachable:
                unreachable.append(raw)
        for raw in sorted(unreachable):
            self.fail(
                LossKind.UNREACHABLE_COMMIT,
                None,
                f"unreachable commit {raw.hex()}",
            )

    def check_linked_worktrees(self) -> set[bytes]:
        """Report linked worktrees; return inside ones to skip in the walk."""
        inside: set[bytes] = set()
        try:
            names = child_names(
                self.clone.git_dir / "worktrees",
                root=self.clone.git_dir,
                budget=self.budget,
            )
        except FileNotFoundError:
            return inside
        try:
            worktree_real = os.path.realpath(self.clone.worktree)
        except OSError:
            worktree_real = str(self.clone.worktree)
        for name in sorted(names):
            self.budget.check()
            admin = self.clone.git_dir / "worktrees" / name
            try:
                entry = os.lstat(admin)
            except FileNotFoundError:
                continue
            except OSError:
                continue
            if not stat.S_ISDIR(entry.st_mode):
                continue
            try:
                raw = read_regular_file(
                    admin / "gitdir",
                    root=self.clone.git_dir,
                    max_bytes=self.limits.max_metadata_bytes,
                    budget=self.budget,
                )
            except (FileNotFoundError, GitSafetyError):
                self.fail(
                    LossKind.LINKED_WORKTREE,
                    None,
                    f"linked worktree {name} is unreadable",
                )
                continue
            text = os.fsdecode(raw).strip()
            if not os.path.isabs(text):
                self.fail(
                    LossKind.LINKED_WORKTREE,
                    None,
                    f"linked worktree {name} is outside the clone",
                )
                continue
            resolved = text
            for mapping in self.request.mappings:
                try:
                    relative = PurePosixPath(text).relative_to(mapping.inside)
                except ValueError:
                    continue
                resolved = str(mapping.host.joinpath(*relative.parts))
                break
            if os.path.basename(resolved) == ".git":
                resolved = os.path.dirname(resolved)
            target = os.path.realpath(resolved)
            if target != worktree_real and not target.startswith(
                worktree_real + os.sep
            ):
                self.fail(
                    LossKind.LINKED_WORKTREE,
                    None,
                    f"linked worktree {name} is outside the clone",
                )
                continue
            if not os.path.lexists(target):
                continue
            try:
                rel = os.path.relpath(target, worktree_real)
            except ValueError:
                self.fail(
                    LossKind.LINKED_WORKTREE,
                    None,
                    f"linked worktree {name} is outside the clone",
                )
                continue
            inside.add(os.fsencode(rel))
            self.fail(
                LossKind.LINKED_WORKTREE,
                None,
                f"linked worktree {name} is inside the clone",
            )
        return inside


def _read_tree_map(
    clone: Clone, tree_oid: bytes, budget: Budget
) -> dict[bytes, tuple[FileMode, ObjectId]]:
    """List every file of a commit tree without following gitlinks."""
    found: dict[bytes, tuple[FileMode, ObjectId]] = {}
    seen: set[bytes] = set()
    stack = [(tree_oid, b"")]
    while stack:
        budget.check()
        oid, prefix = stack.pop()
        if oid in seen:
            raise GitSafetyError(ReadRefusalCause.CORRUPT, clone.git_dir, "tree cycle")
        seen.add(oid)
        current = clone.objects.read(ObjectId(oid))
        if current.kind is not ObjectKind.TREE:
            raise GitSafetyError(ReadRefusalCause.CORRUPT, clone.git_dir, "not a tree")
        for item in parse_tree(current.data):
            full = prefix + item.name
            if item.mode is FileMode.TREE:
                stack.append((bytes(item.oid), full + b"/"))
            else:
                found[full] = (item.mode, item.oid)
    return found


def _assess(checker: _CloneCheck) -> list[LossCause]:
    """Run every section of one clone's check in order."""
    refs = read_refs(checker.clone)
    checker.refs = refs
    if refs.head is not None:
        head_object = checker.clone.objects.read(refs.head)
        if head_object.kind is not ObjectKind.COMMIT:
            raise GitSafetyError(
                ReadRefusalCause.CORRUPT,
                checker.clone.git_dir,
                "HEAD is not a commit",
            )
        links = parse_commit(head_object.data)
        checker.tree = _read_tree_map(checker.clone, bytes(links.tree), checker.budget)
    checker.index = {entry.path: entry for entry in read_index(checker.clone)}
    checker.check_content()
    checker.check_staged()
    checker.check_unmerged()
    linked_inside = checker.check_linked_worktrees()
    untracked, nested = checker.walk(linked_inside)
    for path in untracked:
        checker.budget.check()
        checker.fail(LossKind.UNTRACKED, path, f"untracked {_display(path)}")
    for path in nested:
        checker.budget.check()
        checker.fail(
            LossKind.NESTED_REPOSITORY, path, f"nested repository {_display(path)}"
        )
    checker.check_stash()
    checker.check_in_progress()
    checker.check_unreachable()
    return checker.causes


def _check_source_gaps(request: RemovalCheckRequest, budget: Budget) -> list[LossCause]:
    """Find nested repositories outside every listed clone."""
    causes: list[LossCause] = []
    roots = sorted(
        {
            os.path.realpath(_worktree_path(request.source, spec.path))
            for spec in request.clones
        }
    )
    stack = [request.source]
    while stack:
        budget.check()
        current = stack.pop()
        try:
            names = child_names(current, root=request.source, budget=budget)
        except FileNotFoundError:
            continue
        for name in names:
            entry_path = current / name
            try:
                source_rel = entry_path.relative_to(request.source)
            except ValueError:
                continue
            if source_rel == PurePosixPath("issues"):
                continue
            try:
                real = os.path.realpath(entry_path)
            except OSError:
                continue
            if any(real == root or real.startswith(root + os.sep) for root in roots):
                continue
            try:
                entry = os.lstat(entry_path)
            except FileNotFoundError:
                continue
            except OSError:
                continue
            if not stat.S_ISDIR(entry.st_mode) or stat.S_ISLNK(entry.st_mode):
                continue
            if os.path.lexists(entry_path / ".git"):
                causes.append(
                    LossCause(
                        PurePosixPath("."),
                        LossKind.NESTED_REPOSITORY,
                        os.fsencode(str(source_rel)),
                        f"nested repository {_display(os.fsencode(str(source_rel)))}",
                    )
                )
                continue
            stack.append(entry_path)
    causes.sort(key=lambda cause: cause.path or b"")
    return causes


def check_removal(
    request: RemovalCheckRequest,
    *,
    limits: Limits = Limits(),  # noqa: B008 -- frozen value; signature per plan
    cancelled: Callable[[], bool] = lambda: False,
) -> tuple[LossCause, ...]:
    """Check every clone of a removal request without losing work."""
    causes: list[LossCause] = []
    for spec in request.clones:
        budget = Budget(limits.repository_time_s, cancelled)
        try:
            worktree = _worktree_path(request.source, spec.path)
            clone = open_clone(
                worktree,
                store=spec.store,
                mappings=request.mappings,
                limits=limits,
                budget=budget,
            )
            with clone:
                checker = _CloneCheck(clone, spec, request, limits)
                causes.extend(_assess(checker))
        except GitSafetyError as exc:
            if exc.cause is ReadRefusalCause.CANCELLED:
                raise
            causes.append(_failure_cause(spec.path, exc))
        except Exception as exc:  # noqa: BLE001 -- any failure becomes a cause
            causes.append(_failure_cause(spec.path, exc))
    gap_budget = Budget(limits.repository_time_s, cancelled)
    try:
        causes.extend(_check_source_gaps(request, gap_budget))
    except GitSafetyError as exc:
        if exc.cause is ReadRefusalCause.CANCELLED:
            raise
        causes.append(_failure_cause(PurePosixPath("."), exc))
    except Exception as exc:  # noqa: BLE001 -- any failure becomes a cause
        causes.append(_failure_cause(PurePosixPath("."), exc))
    return tuple(causes)
