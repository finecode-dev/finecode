"""Read mutmut 3.8.1 verdicts from ``mutants/*.meta`` files.

The exit-code table mirrors ``mutmut.stats.status_by_exit_code`` (mutmut
3.8.1), including its ``suspicious`` default for unknown integers: an exit
code this table does not know is never reported as a finding, and a ``None``
("not checked") verdict fails the run instead of being silently skipped.
"""

from __future__ import annotations

import dataclasses
import enum
import json
import typing
from pathlib import Path


class MutmutResultError(Exception):
    """A mutmut result file is missing, unparseable, or holds no verdict."""


class MutmutMeta(typing.TypedDict):
    """Shape of a ``mutants/<file>.meta`` file (mutmut 3.8.1 ``data.py``)."""

    exit_code_by_key: dict[str, int | None]
    hash_by_function_name: dict[str, str]
    type_check_error_by_key: dict[str, str | None]
    durations_by_key: dict[str, float]
    estimated_durations_by_key: dict[str, float]


class MutantStatus(enum.StrEnum):
    """Mutmut's status vocabulary (``stats.status_by_exit_code`` values)."""

    KILLED = "killed"
    SURVIVED = "survived"
    NO_TESTS = "no tests"
    CHECK_INTERRUPTED = "check was interrupted by user"
    NOT_CHECKED = "not checked"
    SKIPPED = "skipped"
    SUSPICIOUS = "suspicious"
    TIMEOUT = "timeout"
    CAUGHT_BY_TYPE_CHECK = "caught by type check"
    SEGFAULT = "segfault"


class MutantOutcome(enum.StrEnum):
    """What the handler reports for a status."""

    SURVIVED = "survived"
    NO_TESTS = "no-tests"
    DETECTED = "detected"


_STATUS_BY_EXIT_CODE: dict[int, MutantStatus] = {
    1: MutantStatus.KILLED,
    3: MutantStatus.KILLED,  # internal error in pytest means a kill
    0: MutantStatus.SURVIVED,
    5: MutantStatus.NO_TESTS,
    2: MutantStatus.CHECK_INTERRUPTED,
    33: MutantStatus.NO_TESTS,
    34: MutantStatus.SKIPPED,
    35: MutantStatus.SUSPICIOUS,
    36: MutantStatus.TIMEOUT,
    37: MutantStatus.CAUGHT_BY_TYPE_CHECK,
    -24: MutantStatus.TIMEOUT,  # SIGXCPU
    24: MutantStatus.TIMEOUT,  # SIGXCPU
    152: MutantStatus.TIMEOUT,  # SIGXCPU
    255: MutantStatus.TIMEOUT,
    -11: MutantStatus.SEGFAULT,
    -9: MutantStatus.SEGFAULT,
}
"""Mirror of mutmut 3.8.1 ``status_by_exit_code``; unknown integers default to
``SUSPICIOUS`` the way mutmut's ``defaultdict`` does."""


@dataclasses.dataclass(frozen=True)
class MutantVerdict:
    """One mutant's verdict: its status and whether it is reported."""

    name: str
    """Mutant key as recorded in ``exit_code_by_key``."""

    source_file: Path
    """Source file relative to the project, as passed to :func:`read_verdicts`."""

    status: MutantStatus
    outcome: MutantOutcome


def _load_meta(meta_path: Path) -> MutmutMeta:
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise MutmutResultError(f"missing mutmut result file: {meta_path}") from exc
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
        raise MutmutResultError(f"unparseable mutmut result file: {meta_path}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("exit_code_by_key"), dict):
        raise MutmutResultError(
            f"mutmut result file has no exit_code_by_key mapping: {meta_path}"
        )
    return typing.cast(MutmutMeta, raw)


def _outcome_for(status: MutantStatus) -> MutantOutcome:
    if status is MutantStatus.SURVIVED:
        return MutantOutcome.SURVIVED
    if status is MutantStatus.NO_TESTS:
        return MutantOutcome.NO_TESTS
    return MutantOutcome.DETECTED


def read_verdicts(
    work_dir: Path, source_files: typing.Sequence[Path]
) -> list[MutantVerdict]:
    """Read one verdict per mutant for the in-scope source files.

    Raises :class:`MutmutResultError` when a file's ``.meta`` is missing or
    unparseable, when a value is neither ``int`` nor ``None``, or when a
    mutant was never checked (``None``): any of those means the run did not
    produce a complete, trustworthy result.
    """
    verdicts: list[MutantVerdict] = []
    for source_file in source_files:
        meta_path = work_dir / "mutants" / f"{source_file}.meta"
        meta = _load_meta(meta_path)
        for name, code in meta["exit_code_by_key"].items():
            if code is None:
                raise MutmutResultError(
                    f"mutant {name!r} in {meta_path} was not checked"
                )
            if isinstance(code, bool) or not isinstance(code, int):
                raise MutmutResultError(
                    f"mutant {name!r} in {meta_path} has a non-integer "
                    f"exit code: {code!r}"
                )
            status = _STATUS_BY_EXIT_CODE.get(code, MutantStatus.SUSPICIOUS)
            verdicts.append(
                MutantVerdict(
                    name=name,
                    source_file=source_file,
                    status=status,
                    outcome=_outcome_for(status),
                )
            )
    return verdicts
