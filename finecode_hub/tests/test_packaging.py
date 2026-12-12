"""Packaging guards for the Hub release line (Task 1.4)."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any, cast

from packaging.requirements import Requirement

PACKAGE_DIR = Path(__file__).resolve().parents[1]
CHECKOUT_ROOT = PACKAGE_DIR.parent
PYPROJECT = PACKAGE_DIR / "pyproject.toml"

EXPECTED_REACHABLE = {"finecode-jsonrpc"}


def _project_table(path: Path) -> Any:
    return cast(Any, tomllib.loads(path.read_text(encoding="utf-8")))["project"]


def _dist_name(requirement: str) -> str:
    return Requirement(requirement).name.lower().replace("_", "-")


def _workspace_pyproject(dist_name: str) -> Path | None:
    candidate = CHECKOUT_ROOT / dist_name.lower().replace("-", "_") / "pyproject.toml"
    if candidate.is_file():
        return candidate
    return None


def _reachable_workspace_dists(root_requirements: list[str]) -> set[str]:
    seen: set[str] = set()
    stack = [_dist_name(r) for r in root_requirements]
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        project_file = _workspace_pyproject(name)
        if project_file is None:
            continue
        project_deps = _project_table(project_file).get("dependencies", [])
        stack.extend(_dist_name(dep) for dep in project_deps)
    return {name for name in seen if _workspace_pyproject(name) is not None}


def test_declared_closure_has_no_finecode_runtime() -> None:
    project = _project_table(PYPROJECT)
    reachable = _reachable_workspace_dists(project.get("dependencies", []))
    assert reachable == EXPECTED_REACHABLE, reachable
    for name in reachable:
        project_file = _workspace_pyproject(name)
        assert project_file is not None
        for dep in _project_table(project_file).get("dependencies", []):
            dep_name = _dist_name(dep)
            assert dep_name not in {
                "finecode",
                "finecode-extension-runner",
                "finecode-extension-api",
            }, dep


def test_jsonrpc_requirement_excludes_releases_declaring_extension_api() -> None:
    project = _project_table(PYPROJECT)
    specifiers = [
        Requirement(dep).specifier
        for dep in project.get("dependencies", [])
        if _dist_name(dep) == "finecode-jsonrpc"
    ]
    assert len(specifiers) == 1
    specifier = specifiers[0]
    assert not specifier.contains("0.1.0")
    assert not specifier.contains("0.1.1")
    assert specifier.contains("0.1.2")
