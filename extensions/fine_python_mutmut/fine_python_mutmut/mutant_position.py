"""Locate the line a mutant changed in the original source file.

mutmut 3.8.1 reports a mutant only as a mangled name and the diff that
``mutmut show`` prints, numbered from the start of the function it printed.
To map that back to a line of the original file:

1. The mutant name gives the function: ``x_<func>`` or
   ``xǁ<Class>ǁ<method>``.
2. The diff's first removed line gives a line number relative to the start of
   the printed function.
3. That start is recomputed from the original text, following libcst's two
   rules for which comment lines above a ``def`` belong to it.
4. The computed line counts as found only if its stripped text equals the
   removed line's. Failing that, a unique match of that text inside the
   function is used.

When no line can be found this way the position falls back to the ``def``
line, and when the name matches anything but exactly one definition, to file
line 1.
"""

from __future__ import annotations

import ast
import dataclasses
import enum
import re

#: Separator mutmut uses between class and method in mangled mutant names.
CLASS_NAME_SEPARATOR = "\u01c1"

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class PositionKind(enum.StrEnum):
    """How precisely the position is proved."""

    MUTATED_LINE = "mutated_line"
    DEF_LINE = "def_line"
    FILE_START = "file_start"


@dataclasses.dataclass(frozen=True)
class MutantPosition:
    """A mutant's position in the original source file."""

    line: int
    """0-based line number. Never any other line but the proved one."""

    kind: PositionKind

    function_qualname: str
    """``func`` or ``Class.method`` from the mangled mutant name."""


def _parse_name(name: str) -> tuple[str | None, str]:
    """Split a mangled mutant name into (class, function).

    ``module.x_func__mutmut_3`` -> ``(None, "func")``;
    ``module.x‖Class‖meth__mutmut_1`` -> ``("Class", "meth")``.
    """
    mangled = name.rpartition(".")[2].partition("__mutmut_")[0]
    if CLASS_NAME_SEPARATOR in mangled:
        cls = mangled[
            mangled.index(CLASS_NAME_SEPARATOR) + 1 : mangled.rindex(
                CLASS_NAME_SEPARATOR
            )
        ]
        return cls, mangled[mangled.rindex(CLASS_NAME_SEPARATOR) + 1 :]
    if not mangled.startswith("x_"):
        raise ValueError(f"not a mutmut mutant name: {name!r}")
    return None, mangled[2:]


def _find_definitions(
    tree: ast.Module, cls: str | None, func: str
) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Every definition the mutant name could mean.

    A bare name matches top-level functions; a class-qualified name matches
    same-named methods in *any* top-level class, because a repeated method
    name is ambiguous no matter which class mutmut recorded.
    """
    hits: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for node in tree.body:
        if cls is None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                node.name == func
            ):
                hits.append(node)
        elif isinstance(node, ast.ClassDef):
            hits.extend(
                member
                for member in node.body
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
                and member.name == func
            )
    return hits


def _lead_start(lines: list[str], first_line: int) -> int:
    """First 1-based line of the text ``mutmut show`` numbers from.

    libcst puts comment/blank lines above a def (or its decorators) into
    leading lines and ``.strip()`` drops only the leading blank ones. Two
    rules matter: a comment indented deeper than the def belongs to the
    previous block, and when only comments/blanks precede the def (first
    statement of the file) they are the module header, not part of the
    function.
    """
    index = first_line - 1
    indent = len(lines[index]) - len(lines[index].lstrip())
    start = index
    while start - 1 >= 0:
        prev = lines[start - 1]
        blank = prev.strip() == ""
        belonging_comment = prev.lstrip().startswith("#") and (
            len(prev) - len(prev.lstrip()) <= indent
        )
        if not (blank or belonging_comment):
            break
        start -= 1
    if start == 0:  # nothing but comments/blanks above: module header
        return first_line
    while start < index and lines[start].strip() == "":
        start += 1
    return start + 1


def _first_changed(diff_text: str) -> tuple[int | None, str | None, bool]:
    """Function-relative 1-based number of the first removed line.

    Returns ``(rel, stripped_text, is_insertion)``; ``rel`` comes from the
    ``+`` lines (anchored at the original line each precedes) for a
    pure-insertion diff, and ``None`` when the diff changes nothing.
    """
    minus: list[tuple[int, str]] = []
    plus: list[int] = []
    orig_ln = 0
    for raw in diff_text.splitlines():
        if raw.startswith(("---", "+++")):
            continue
        match = _HUNK.match(raw)
        if match:
            count = match.group(2)
            orig_ln = int(match.group(1)) + (1 if count == "0" else 0)
            continue
        if raw.startswith("-"):
            minus.append((orig_ln, raw[1:].strip()))
            orig_ln += 1
        elif raw.startswith("+"):
            plus.append(orig_ln)
        else:
            orig_ln += 1
    if minus:
        rel, want = min(minus, key=lambda item: item[0])
        return rel, want, False
    if plus:
        return min(plus), None, True
    return None, None, False


def locate_mutant(source_text: str, mutant_name: str, diff_text: str) -> MutantPosition:
    """Locate a mutant in the original source text.

    Returns the mutated line when exactly one definition exists and the
    stripped text at the computed line (or a unique in-function text match)
    proves it; the ``def`` line when the diff cannot be anchored; file line 1
    (0-based 0) when the name matches anything but one definition.
    """
    lines = source_text.splitlines()
    cls, func = _parse_name(mutant_name)
    qualname = f"{cls}.{func}" if cls is not None else func
    tree = ast.parse(source_text)
    hits = _find_definitions(tree, cls, func)
    if len(hits) != 1:
        return MutantPosition(
            line=0, kind=PositionKind.FILE_START, function_qualname=qualname
        )
    node = hits[0]
    def_line = node.lineno

    rel, want, _is_insertion = _first_changed(diff_text)
    if rel is None or want is None:
        # Empty diff or pure insertion: nothing to anchor against.
        return MutantPosition(
            line=def_line - 1, kind=PositionKind.DEF_LINE, function_qualname=qualname
        )

    deco_line = min([d.lineno for d in node.decorator_list] + [def_line])
    start = _lead_start(lines, deco_line)
    computed = start + rel - 1
    have = lines[computed - 1].strip() if 0 < computed <= len(lines) else None
    if have == want:
        return MutantPosition(
            line=computed - 1,
            kind=PositionKind.MUTATED_LINE,
            function_qualname=qualname,
        )
    end_line = node.end_lineno if node.end_lineno is not None else def_line
    candidates = [
        index
        for index in range(def_line, end_line + 1)
        if lines[index - 1].strip() == want
    ]
    if computed in candidates or len(candidates) == 1:
        resolved = computed if computed in candidates else candidates[0]
        return MutantPosition(
            line=resolved - 1,
            kind=PositionKind.MUTATED_LINE,
            function_qualname=qualname,
        )
    return MutantPosition(
        line=def_line - 1, kind=PositionKind.DEF_LINE, function_qualname=qualname
    )
