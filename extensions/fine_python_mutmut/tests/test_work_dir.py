"""Mutation work directory: incremental mirror, fingerprint and exclusion.

The handler runs mutmut on a mirror under the cache dir, never in the
project: a concurrent `run_tests` must never see `mutants/tests`. The
fingerprint decides whether cached verdicts may be reused, and the lock keeps
two runs on one project from sharing a work dir. These tests pin each rule
without running mutmut.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from finecode_extension_api import code_action

from fine_python_mutmut.work_dir import (
    RunFingerprint,
    compute_fingerprint,
    for_project,
    hold_work_lock,
    mark_dirty,
    needs_full_rebuild,
    save_fingerprint,
    sync_mirror,
)


def _tree(root: Path) -> None:
    (root / "app").mkdir(parents=True, exist_ok=True)
    _ = (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    _ = (root / "app" / "mod.py").write_text(
        "def f():\n    return 1\n", encoding="utf-8"
    )
    (root / "tests").mkdir(parents=True, exist_ok=True)
    _ = (root / "tests" / "test_mod.py").write_text(
        "def test_f():\n    assert True\n", encoding="utf-8"
    )


def _fingerprint(
    mirror: Path,
    *,
    scope: list[str] | None = None,
    distributions: list[str] | None = None,
) -> RunFingerprint:
    return compute_fingerprint(
        mutmut_version="3.8.1",
        mutmut_config='[tool.mutmut]\nsource_paths = ["app"]',
        scope=[] if scope is None else scope,
        source_paths=["app"],
        mirror_dir=mirror,
        distributions=[] if distributions is None else distributions,
    )


def test_fingerprint_changes_when_test_file_changes(tmp_path: Path) -> None:
    """A changed test must refresh cached verdicts.

    mutmut's own change detection ignores test files, so the fingerprint must
    cover them: "add a test, rerun" has to rescore.
    """
    mirror = tmp_path / "mirror"
    _tree(mirror)
    before = _fingerprint(mirror)
    _ = (mirror / "tests" / "test_mod.py").write_text(
        "def test_f():\n    assert True\n\n\ndef test_g():\n    assert True\n",
        encoding="utf-8",
    )
    assert _fingerprint(mirror) != before


def test_fingerprint_changes_when_scope_changes(tmp_path: Path) -> None:
    """A different file selection must not reuse the old scope's verdicts."""
    mirror = tmp_path / "mirror"
    _tree(mirror)
    assert _fingerprint(mirror, scope=["app/mod.py"]) != _fingerprint(mirror, scope=[])


def test_fingerprint_changes_when_distribution_set_changes(tmp_path: Path) -> None:
    """A changed installed set must refresh verdicts.

    A dependency upgrade can change runtime behaviour without touching any
    mirrored file, so the environment itself is fingerprinted.
    """
    mirror = tmp_path / "mirror"
    _tree(mirror)
    assert _fingerprint(mirror, distributions=["a==1.0"]) != _fingerprint(
        mirror, distributions=["a==2.0"]
    )


def test_fingerprint_ignores_mutated_source_text(tmp_path: Path) -> None:
    """Editing a mutated source file must not force a full rebuild.

    mutmut's per-function hashes already decide which verdicts a source edit
    invalidates; the fingerprint only tracks that such files exist.
    """
    mirror = tmp_path / "mirror"
    _tree(mirror)
    before = _fingerprint(mirror)
    _ = (mirror / "app" / "mod.py").write_text(
        "def f():\n    return 2\n", encoding="utf-8"
    )
    assert _fingerprint(mirror) == before


def test_fingerprint_changes_when_source_file_added_or_removed(tmp_path: Path) -> None:
    """Adding or removing a mutated file changes the fingerprint."""
    mirror = tmp_path / "mirror"
    _tree(mirror)
    before = _fingerprint(mirror)
    _ = (mirror / "app" / "extra.py").write_text("x = 1\n", encoding="utf-8")
    assert _fingerprint(mirror) != before
    (mirror / "app" / "extra.py").unlink()
    assert _fingerprint(mirror) == before


def test_dirty_marker_forces_rebuild(tmp_path: Path) -> None:
    """An interrupted run leaves a dirty marker that forces a rebuild.

    A run killed mid-way may leave half-written results behind; the next run
    must not trust them.
    """
    work = for_project(tmp_path / "cache", tmp_path / "proj")
    mirror = tmp_path / "mirror"
    _tree(mirror)
    current = _fingerprint(mirror)
    assert needs_full_rebuild(work, current) is True
    save_fingerprint(work, current)
    assert needs_full_rebuild(work, current) is False
    mark_dirty(work)
    assert needs_full_rebuild(work, current) is True


def test_second_lock_holder_fails_naming_project(tmp_path: Path) -> None:
    """Two runs on one project never share a work dir.

    The second run fails at once naming the project instead of corrupting the
    first run's mirror or results.
    """
    work = for_project(tmp_path / "cache", tmp_path / "proj")
    with (
        hold_work_lock(work.lock_file, project_name="proj"),
        pytest.raises(code_action.ActionFailedException) as excinfo,
        hold_work_lock(work.lock_file, project_name="proj"),
    ):
        raise AssertionError("second holder must not enter")
    assert "proj" in str(excinfo.value)


def test_mirror_preserves_mtimes_and_drops_removed_files(tmp_path: Path) -> None:
    """The mirror is mutmut's inputs with original mtimes, nothing else.

    mutmut treats `source_mtime < mutant_mtime` as "unmodified" and skips
    regenerating mutants for an edited file, so the mirror must keep the
    project's mtimes. Files outside mutmut's inputs must not leak in, and
    files removed from the project must leave the mirror.
    """
    project = tmp_path / "proj"
    _tree(project)
    _ = (project / "notes.txt").write_text("do not mirror\n", encoding="utf-8")
    mirror = tmp_path / "mirror"
    sync_mirror(
        project_dir=project,
        mirror_dir=mirror,
        source_paths=["app"],
        also_copy=["tests"],
    )
    assert not (mirror / "notes.txt").exists()
    before = (mirror / "app" / "mod.py").stat().st_mtime_ns
    assert before == (project / "app" / "mod.py").stat().st_mtime_ns
    os.utime(project / "app" / "mod.py", (1_700_000_000, 1_700_000_123))
    sync_mirror(
        project_dir=project,
        mirror_dir=mirror,
        source_paths=["app"],
        also_copy=["tests"],
    )
    assert (mirror / "app" / "mod.py").stat().st_mtime_ns == 1_700_000_123_000_000_000
    (project / "tests" / "test_mod.py").unlink()
    sync_mirror(
        project_dir=project,
        mirror_dir=mirror,
        source_paths=["app"],
        also_copy=["tests"],
    )
    assert not (mirror / "tests" / "test_mod.py").exists()
    assert (mirror / "app" / "mod.py").exists()
