"""mutmut verdict reading: every exit code maps to a reportable outcome.

The handler trusts mutmut's own exit-code table (``stats.status_by_exit_code``
in mutmut 3.8.1), including its ``suspicious`` default for unknown integers.
These tests pin each row against synthetic ``.meta`` files so a mutmut upgrade
that renumbers codes fails loudly here instead of silently misreporting.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fine_python_mutmut.mutmut_results import (
    MutantOutcome,
    MutantStatus,
    MutantVerdict,
    MutmutResultError,
    read_verdicts,
)


def _meta_path(work_dir: Path, source: str) -> Path:
    return work_dir / "mutants" / f"{source}.meta"


def _write_meta(
    work_dir: Path, source: str, exit_by_key: dict[str, int | None]
) -> None:
    meta_path = _meta_path(work_dir, source)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    _ = meta_path.write_text(
        json.dumps(
            {
                "exit_code_by_key": exit_by_key,
                "hash_by_function_name": {},
                "type_check_error_by_key": {},
                "durations_by_key": {},
                "estimated_durations_by_key": {},
            }
        ),
        encoding="utf-8",
    )


def _verdicts(
    work_dir: Path, source: str, exit_by_key: dict[str, int | None]
) -> dict[str, MutantVerdict]:
    _write_meta(work_dir, source, exit_by_key)
    return {
        verdict.name: verdict for verdict in read_verdicts(work_dir, [Path(source)])
    }


def test_exit_0_is_survived(tmp_path: Path) -> None:
    """A clean mutant run is the one finding operators must act on."""
    verdicts = _verdicts(tmp_path, "pkg/mod.py", {"x_add": 0})
    assert verdicts["x_add"].status is MutantStatus.SURVIVED
    assert verdicts["x_add"].outcome is MutantOutcome.SURVIVED
    assert verdicts["x_add"].source_file == Path("pkg/mod.py")


def test_exit_5_and_33_are_no_tests(tmp_path: Path) -> None:
    """No covering test is distinct from a surviving mutant.

    The follow-up differs (write a test vs fix the code), so the two codes
    must not collapse into one outcome.
    """
    verdicts = _verdicts(tmp_path, "pkg/mod.py", {"x_a": 5, "x_b": 33})
    for name in ("x_a", "x_b"):
        assert verdicts[name].status is MutantStatus.NO_TESTS
        assert verdicts[name].outcome is MutantOutcome.NO_TESTS


def test_exit_1_and_3_are_detected(tmp_path: Path) -> None:
    """Killed mutants (including pytest internal errors) are detected."""
    verdicts = _verdicts(tmp_path, "pkg/mod.py", {"x_a": 1, "x_b": 3})
    for name in ("x_a", "x_b"):
        assert verdicts[name].status is MutantStatus.KILLED
        assert verdicts[name].outcome is MutantOutcome.DETECTED


def test_timeout_exit_codes_are_detected(tmp_path: Path) -> None:
    """Timeouts (plain and SIGXCPU spellings) are detected, never reported."""
    verdicts = _verdicts(
        tmp_path,
        "pkg/mod.py",
        {"x_a": 36, "x_b": 24, "x_c": -24, "x_d": 152, "x_e": 255},
    )
    for verdict in verdicts.values():
        assert verdict.status is MutantStatus.TIMEOUT
        assert verdict.outcome is MutantOutcome.DETECTED


def test_segfault_exit_codes_are_detected(tmp_path: Path) -> None:
    """Crashing mutants are detected, not mistaken for survivors."""
    verdicts = _verdicts(tmp_path, "pkg/mod.py", {"x_a": -11, "x_b": -9})
    for verdict in verdicts.values():
        assert verdict.status is MutantStatus.SEGFAULT
        assert verdict.outcome is MutantOutcome.DETECTED


def test_unmapped_exit_code_is_suspicious_and_detected(tmp_path: Path) -> None:
    """Unknown integers inherit mutmut's ``suspicious`` default and stay silent.

    An exit code a newer mutmut introduces must never surface as a finding
    until the table here learns it.
    """
    verdicts = _verdicts(tmp_path, "pkg/mod.py", {"x_a": 35, "x_b": 4})
    for verdict in verdicts.values():
        assert verdict.status is MutantStatus.SUSPICIOUS
        assert verdict.outcome is MutantOutcome.DETECTED


def test_type_check_and_skipped_are_detected(tmp_path: Path) -> None:
    """Type-check catches and skips are detected, never reported."""
    verdicts = _verdicts(tmp_path, "pkg/mod.py", {"x_a": 37, "x_b": 34})
    assert verdicts["x_a"].status is MutantStatus.CAUGHT_BY_TYPE_CHECK
    assert verdicts["x_b"].status is MutantStatus.SKIPPED
    for verdict in verdicts.values():
        assert verdict.outcome is MutantOutcome.DETECTED


def test_interrupted_without_cancellation_is_detected(tmp_path: Path) -> None:
    """An interrupted check with no live cancellation is a stale verdict.

    Cancellation takes a different path (the run never reads ``.meta``), so a
    recorded interrupt here means the tool stopped on its own and the verdict
    must not be presented as complete.
    """
    verdicts = _verdicts(tmp_path, "pkg/mod.py", {"x_a": 2})
    assert verdicts["x_a"].status is MutantStatus.CHECK_INTERRUPTED
    assert verdicts["x_a"].outcome is MutantOutcome.DETECTED


def test_not_checked_raises(tmp_path: Path) -> None:
    """A ``None`` verdict (mutmut's "not checked") fails the run.

    An unchecked mutant in scope means the run did not finish; presenting the
    rest as complete would hide the gap.
    """
    _write_meta(tmp_path, "pkg/mod.py", {"x_a": None})
    with pytest.raises(MutmutResultError):
        _ = read_verdicts(tmp_path, [Path("pkg/mod.py")])


def test_corrupted_meta_raises(tmp_path: Path) -> None:
    """An unparseable ``.meta`` fails the run instead of guessing verdicts."""
    _write_meta(tmp_path, "pkg/mod.py", {"x_a": 0})
    meta_path = _meta_path(tmp_path, "pkg/mod.py")
    _ = meta_path.write_text("{not json", encoding="utf-8")
    with pytest.raises(MutmutResultError):
        _ = read_verdicts(tmp_path, [Path("pkg/mod.py")])


def test_missing_meta_for_in_scope_file_raises(tmp_path: Path) -> None:
    """A missing ``.meta`` for an in-scope file fails the run.

    Without the file there is no evidence the file was mutated at all.
    """
    with pytest.raises(MutmutResultError):
        _ = read_verdicts(tmp_path, [Path("pkg/mod.py")])
