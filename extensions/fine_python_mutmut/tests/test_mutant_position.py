"""Mutated-line position: every mutant maps to one honest position.

The handler promises a diagnostic on the mutated line when the mechanism can
prove it, the `def` line when the diff cannot be anchored, and file line 1
when the name is ambiguous. These tests pin each outcome against `mutmut show`
output captured from mutmut 3.8.1 (verbatim) plus two hand-adapted diffs for
the paths no natural mutant exercises (pure insertion, ambiguous fallback).
"""

from __future__ import annotations

from pathlib import Path

from fine_python_mutmut.mutant_position import (
    MutantPosition,
    PositionKind,
    locate_mutant,
)

DATA = Path(__file__).resolve().parent / "data" / "mutant_position"


def _load(case: str) -> tuple[str, str]:
    source_text = (DATA / f"{case}.py").read_text(encoding="utf-8")
    diff_text = (DATA / f"{case}.diff").read_text(encoding="utf-8")
    return source_text, diff_text


def _locate(case: str, mutant_name: str) -> MutantPosition:
    source_text, diff_text = _load(case)
    return locate_mutant(source_text, mutant_name, diff_text)


def test_single_definition_selfcheck_passes_gives_mutated_line() -> None:
    """A provable line is reported exactly, across syntax shapes.

    The diagnostic lands on the mutated line itself whether the target is a
    plain function, a method, an async function, a multi-line statement, a
    function under leading comments, or a file with CRLF or non-ASCII text.
    """
    cases = [
        ("basic_add", "app.basic.x_add__mutmut_1", 4, "add"),
        (
            "method_bump",
            "app.methods.xǁCalculatorǁbump__mutmut_1",
            8,
            "Calculator.bump",
        ),
        (
            "method_abump",
            "app.methods.xǁCalculatorǁabump__mutmut_1",
            11,
            "Calculator.abump",
        ),
        ("comments_helper", "app.comments.x_helper__mutmut_1", 10, "helper"),
        (
            "comments_after_stray",
            "app.comments.x_after_stray__mutmut_1",
            16,
            "after_stray",
        ),
        ("crlf_add", "app.crlfmod.x_add__mutmut_1", 4, "add"),
        ("nonascii_gruesse", "app.nonascii.x_grüße__mutmut_1", 5, "grüße"),
        ("multiline_combine", "app.multiline.x_combine__mutmut_1", 4, "combine"),
    ]
    for case, mutant_name, line, qualname in cases:
        position = _locate(case, mutant_name)
        assert position.kind is PositionKind.MUTATED_LINE, case
        assert position.line == line, case
        assert position.function_qualname == qualname, case


def test_pure_insertion_gives_def_line() -> None:
    """An insertion-only diff cannot be anchored, so it reports the def line.

    With no removed line there is no text to verify against; the honest
    position is the function itself, and the message (not the line) carries
    that caveat.
    """
    position = _locate("insertion_add", "app.insertion.x_add__mutmut_1")
    assert position.kind is PositionKind.DEF_LINE
    assert position.line == 3
    assert position.function_qualname == "add"


def test_selfcheck_failure_gives_def_line() -> None:
    """A diff that matches nothing at its computed line reports the def line.

    The computed line holds unrelated text and nothing else in the function
    matches either, so anchoring there would point at the wrong code.
    """
    variant_text = (DATA / "selfcheck_fail_add.py").read_text(encoding="utf-8")
    diff_text = (DATA / "basic_add.diff").read_text(encoding="utf-8")
    position = locate_mutant(variant_text, "app.basic.x_add__mutmut_1", diff_text)
    assert position.kind is PositionKind.DEF_LINE
    assert position.line == 3
    assert position.function_qualname == "add"


def test_redefined_function_gives_file_start_even_when_text_matches() -> None:
    """A twice-defined function is ambiguous even when the text matches.

    Either definition could have produced the mutant at runtime, so the
    position refuses to choose and reports file line 1.
    """
    position = _locate("redefined_dup", "app.redefined.x_dup__mutmut_1")
    assert position.kind is PositionKind.FILE_START
    assert position.line == 0
    assert position.function_qualname == "dup"


def test_same_named_methods_in_unseparated_classes_give_file_start() -> None:
    """A method name shared by sibling classes is ambiguous.

    The mangled name says which class mutmut meant, but the position cannot
    prove which copy the runtime executed, so it reports file line 1.
    """
    position = _locate("twins_ping", "app.twins.xǁAlphaǁping__mutmut_1")
    assert position.kind is PositionKind.FILE_START
    assert position.line == 0
    assert position.function_qualname == "Alpha.ping"


def test_duplicate_identical_lines_resolve_to_computed_line() -> None:
    """Identical lines elsewhere do not veto a proved position.

    The removed text occurs twice in the function, but the diff's own
    relative number already disambiguates: the computed line holds the text,
    so it is reported.
    """
    position = _locate("duplicates_total", "app.duplicates.x_total__mutmut_3")
    assert position.kind is PositionKind.MUTATED_LINE
    assert position.line == 5
    assert position.function_qualname == "total"


def test_duplicate_identical_lines_fallback_is_not_ambiguous() -> None:
    """A failed self-check with several text matches reports the def line.

    The computed line holds unrelated text and the removed text occurs more
    than once, so the fallback refuses to guess between the candidates.
    """
    position = _locate(
        "duplicates_ambiguous", "app.duplicates_ambiguous.x_total__mutmut_1"
    )
    assert position.kind is PositionKind.DEF_LINE
    assert position.line == 3
    assert position.function_qualname == "total"
