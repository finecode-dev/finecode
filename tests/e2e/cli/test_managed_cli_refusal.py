"""CLI refuses managed-declaration breakage before doing anything (P3.5).

Every FineCode command exits 1 naming the refusal case when the checkout
it runs from declares a broken or foreign managed workspace, and leaves
the fixture untouched. Without this gate a stray command could write logs
or environments into a checkout whose layout it misunderstands.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests.managed_fixtures import (
    make_envs_out_of_bounds,
    make_flag_only,
    make_layout_only,
    make_malformed_layout,
    make_managed_tree,
    make_mismatch,
    make_seen_at_other_path,
    write_minimal_pyproject,
)

_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("version",),
    ("prepare-envs",),
    ("bootstrap",),
    ("start-mcp",),
    ("start-lsp",),
)


@pytest.fixture(
    params=[
        "flag-only",
        "layout-only",
        "mismatch",
        "malformed",
        "envs-out-of-bounds",
        "seen-at-other-path",
    ]
)
def broken_source(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[str, Path]:
    """One broken or foreign declaration per parameter, with its case name."""
    name: str = request.param
    if name == "flag-only":
        return ("flag-without-layout", make_flag_only(tmp_path))
    if name == "layout-only":
        _, source = make_layout_only(tmp_path)
        return ("layout-without-flag", source)
    if name == "mismatch":
        return ("declaration-mismatch", make_mismatch(tmp_path))
    if name == "malformed":
        return ("layout-malformed", make_malformed_layout(tmp_path))
    if name == "envs-out-of-bounds":
        return ("envs-root-out-of-bounds", make_envs_out_of_bounds(tmp_path))
    assert name == "seen-at-other-path"
    return ("seen-at-other-path", make_seen_at_other_path(tmp_path))


def _snapshot(path: Path) -> set[Path]:
    return {p for p in path.rglob("*")}


@pytest.mark.parametrize("command", _COMMANDS)
def test_managed_breakage_refuses_before_any_work(
    broken_source: tuple[str, Path], command: tuple[str, ...]
) -> None:
    """Broken declarations stop every command with the named case, writing nothing."""
    case, source = broken_source
    before = _snapshot(source.parent if case == "layout-without-flag" else source)

    completed = subprocess.run(
        [sys.executable, "-m", "finecode", *command],
        cwd=source,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert completed.returncode == 1, (
        f"{command} in {case} exited {completed.returncode}\n"
        f"STDOUT:\n{completed.stdout}\nSTDERR:\n{completed.stderr}"
    )
    assert case in completed.stderr
    assert "FineCode:" in completed.stderr
    root = source.parent if case == "layout-without-flag" else source
    assert _snapshot(root) == before


def test_valid_managed_version_runs(tmp_path: Path) -> None:
    """A valid declaration does not refuse: version still prints."""
    tree = make_managed_tree(tmp_path)
    write_minimal_pyproject(tree.source)
    completed = subprocess.run(
        [sys.executable, "-m", "finecode", "version"],
        cwd=tree.source,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
