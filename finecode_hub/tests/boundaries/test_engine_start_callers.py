"""Only the window calls the engine's start (routed T7, Task 4.7b-3)."""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "finecode_hub"


def _is_engine_name(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id.endswith("engine")
    if isinstance(node, ast.Attribute):
        return node.attr.endswith("engine") or _is_engine_name(node.value)
    return False


def test_only_the_window_calls_engine_start() -> None:
    """No ``engine.start`` call exists outside the hidden-path window module."""
    offenders: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "start"
                and _is_engine_name(node.func.value)
            ):
                offenders.add(path.relative_to(SRC).as_posix())
    assert offenders == {"boundaries/targets.py", "boundaries/services.py"}
