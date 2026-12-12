"""Work directory for a mutation run: mirror, fingerprint and exclusion.

mutmut runs in a mirror of its inputs under the ``mutation`` env's cache dir,
never in the project dir: a concurrent ``run_tests`` must not collect
``mutants/tests`` while the run is live, and no ``mutants/`` directory may be
left behind in the project afterwards. The fingerprint decides whether cached
verdicts may be reused; the lock keeps two runs on one project from sharing
a work dir.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import importlib.metadata
import json
import os
import shutil
import typing
from pathlib import Path

from finecode_extension_api import code_action

try:
    import fcntl
except ImportError:  # Windows: the handler refuses before reaching the lock.
    fcntl = None

MUTMUT_DIR_NAME = "mutmut"
FINGERPRINT_FILE_NAME = "fingerprint.json"
DIRTY_FILE_NAME = "dirty"
LOCK_FILE_NAME = "lock"


class RunFingerprint(typing.TypedDict):
    """Everything except mutated source text that verdicts depend on."""

    mutmut_version: str
    mutmut_config: str
    scope: list[str]
    source_py_paths: list[str]
    non_source_files: dict[str, str]
    distributions: list[str]


@dataclasses.dataclass(frozen=True)
class MutationWorkDir:
    """Layout of one project's mutation work dir under the cache dir."""

    root: Path
    """``<cache>/mutmut/<project-hash>``; holds the lock, marker and fingerprint."""

    mirror: Path
    """``<root>/<project-basename>``, kept at the project's name so mutmut's
    source-path guess sees the same name as in the project."""

    mutants: Path
    """``<mirror>/mutants``; removed for a full rebuild."""

    fingerprint_file: Path
    lock_file: Path
    dirty_file: Path


def for_project(cache_dir: Path, project_dir: Path) -> MutationWorkDir:
    """Work dir for a project: hashed by project path, named by basename.

    The hash keeps work dirs unique the way the mypy handler keys its status
    file; the basename keeps mutmut's source-path guess aligned with the
    project layout.
    """
    digest = hashlib.sha256(os.fspath(project_dir).encode("utf-8")).hexdigest()[:16]
    root = cache_dir / MUTMUT_DIR_NAME / digest
    mirror = root / (project_dir.name or "project")
    return MutationWorkDir(
        root=root,
        mirror=mirror,
        mutants=mirror / "mutants",
        fingerprint_file=root / FINGERPRINT_FILE_NAME,
        lock_file=root / LOCK_FILE_NAME,
        dirty_file=root / DIRTY_FILE_NAME,
    )


def _copy_preserving_mtime(source: Path, target: Path) -> None:
    # shutil.copy would stamp a new mtime; mutmut treats
    # "source_mtime < mutant_mtime" as unmodified and would skip regenerating
    # mutants for an edited file, so the mirror must keep the project's mtimes.
    target.parent.mkdir(parents=True, exist_ok=True)
    _ = shutil.copy2(source, target)


def sync_mirror(
    *,
    project_dir: Path,
    mirror_dir: Path,
    source_paths: list[str],
    also_copy: list[str],
) -> None:
    """Mirror exactly mutmut's inputs, preserving mtimes.

    Copies the resolved source paths and ``also_copy`` entries (files or
    directories, project-relative) into the mirror and removes anything in
    the mirror that is no longer an input. Files outside the inputs are never
    copied.
    """
    wanted: set[Path] = set()
    for entry in [*source_paths, *also_copy]:
        source = project_dir / entry
        if source.is_dir():
            for child in sorted(source.rglob("*")):
                if child.is_file():
                    relative = child.relative_to(project_dir)
                    wanted.add(relative)
                    _copy_preserving_mtime(child, mirror_dir / relative)
        elif source.is_file():
            relative = source.relative_to(project_dir)
            wanted.add(relative)
            _copy_preserving_mtime(source, mirror_dir / relative)

    for child in sorted(mirror_dir.rglob("*")):
        relative = child.relative_to(mirror_dir)
        if relative.parts[:1] == ("mutants",):
            continue
        if child.is_file() and relative not in wanted:
            child.unlink()
    # Prune directories left empty, deepest first, keeping the mirror root.
    for child in sorted(
        (p for p in mirror_dir.rglob("*") if p.is_dir() and p != mirror_dir),
        key=lambda p: len(p.parts),
        reverse=True,
    ):
        with contextlib.suppress(OSError):
            child.rmdir()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compute_fingerprint(
    *,
    mutmut_version: str,
    mutmut_config: str,
    scope: list[str],
    source_paths: list[str],
    mirror_dir: Path,
    distributions: typing.Sequence[str],
) -> RunFingerprint:
    """Fingerprint everything except mutated source text.

    ``source_py_paths`` lists the ``.py`` files under the source paths (paths
    only: source edits are left to mutmut's per-function hashes).
    ``non_source_files`` hashes every other mirrored file, so tests, configs
    and data are covered.
    """
    source_py_paths: list[str] = []
    non_source_files: dict[str, str] = {}
    if mirror_dir.is_dir():
        for path in sorted(mirror_dir.rglob("*")):
            if not path.is_file():
                continue
            if path.relative_to(mirror_dir).parts[:1] == ("mutants",):
                continue
            relative = path.relative_to(mirror_dir).as_posix()
            parts = path.relative_to(mirror_dir).parts
            under_source = any(
                parts[: len(Path(source).parts)] == Path(source).parts
                for source in source_paths
            )
            if relative.endswith(".py") and under_source:
                source_py_paths.append(relative)
            else:
                non_source_files[relative] = _sha256(path)
    return RunFingerprint(
        mutmut_version=mutmut_version,
        mutmut_config=mutmut_config,
        scope=sorted(scope),
        source_py_paths=sorted(source_py_paths),
        non_source_files=dict(sorted(non_source_files.items())),
        distributions=sorted(distributions),
    )


def current_distributions() -> list[str]:
    """``name==version`` for the running env, sorted."""
    names: list[str] = []
    for distribution in importlib.metadata.distributions():
        name = distribution.metadata["Name"]
        if name:
            names.append(f"{name}=={distribution.version}")
    return sorted(names)


def installed_mutmut_version() -> str:
    """Version of the mutmut driving the run."""
    return importlib.metadata.version("mutmut")


def save_fingerprint(work: MutationWorkDir, fingerprint: RunFingerprint) -> None:
    work.fingerprint_file.parent.mkdir(parents=True, exist_ok=True)
    _ = work.fingerprint_file.write_text(
        json.dumps(fingerprint, indent=2), encoding="utf-8"
    )


def load_fingerprint(work: MutationWorkDir) -> RunFingerprint | None:
    try:
        raw = json.loads(work.fingerprint_file.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    return typing.cast(RunFingerprint, raw)


def mark_dirty(work: MutationWorkDir) -> None:
    """Record an interrupted run: the next run rebuilds unconditionally."""
    work.dirty_file.parent.mkdir(parents=True, exist_ok=True)
    work.dirty_file.touch()


def clear_dirty(work: MutationWorkDir) -> None:
    work.dirty_file.unlink(missing_ok=True)


def needs_full_rebuild(work: MutationWorkDir, current: RunFingerprint) -> bool:
    """Whether ``mutants/`` must be removed before mutmut starts.

    A dirty marker from an interrupted run, a missing fingerprint, or any
    fingerprinted input change all force a full rebuild; otherwise mutmut's
    per-function hashes decide which verdicts it reuses.
    """
    if work.dirty_file.exists():
        return True
    return load_fingerprint(work) != current


@contextlib.contextmanager
def hold_work_lock(lock_file: Path, *, project_name: str) -> typing.Generator[None]:
    """Hold a non-blocking exclusive lock, failing at once when held.

    The lock is keyed to the open file description, so it is correct under
    asyncio. A held lock names the project: another ``run_mutation_tests``
    run on it is already in progress.
    """
    if fcntl is None:
        raise code_action.ActionFailedException(
            "run_mutation_tests requires file locking, which is unavailable "
            f"on this platform (project {project_name!r})."
        )
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a+b") as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise code_action.ActionFailedException(
                f"another run_mutation_tests run is in progress "
                f"for project {project_name!r}."
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
