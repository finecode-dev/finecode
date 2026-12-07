"""Extensions never reach the managed layout through finecode_common (D28.internal).

Shipped extension modules must not import ``finecode_common``, and extension
runtime requirements must not name ``finecode-common``: handlers reach the
layout and the cache proof through ``IManagedEnvLayout`` instead. Test files
and dependency groups are out of scope.
"""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_SKIP_DIRS = {"tests", ".venvs", "build", "dist", "finecode_config_dump"}

_NAME_RE = re.compile(r"^([A-Za-z0-9._-]+)")


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_name(requirement: str) -> str:
    match = _NAME_RE.match(requirement.strip())
    assert match is not None, f"unparseable requirement: {requirement!r}"
    return _normalize(match.group(1))


def _extension_packages() -> list[Path]:
    roots = [REPO_ROOT / "extensions"]
    agents = REPO_ROOT / ".agents" / "extensions"
    if agents.is_dir():
        roots.append(agents)
    return [
        child
        for root in roots
        for child in sorted(root.iterdir())
        if child.is_dir() and (child / "pyproject.toml").is_file()
    ]


def _is_shipped(package: Path, path: Path) -> bool:
    rel = path.relative_to(package)
    if rel.parts[0] in _SKIP_DIRS:
        return False
    return not any(part.endswith(".egg-info") for part in rel.parts)


def _shipped_modules(package: Path) -> list[Path]:
    return [
        path for path in sorted(package.rglob("*.py")) if _is_shipped(package, path)
    ]


def _is_finecode_common_module(name: str | None) -> bool:
    return name == "finecode_common" or (
        name is not None and name.startswith("finecode_common.")
    )


def _import_violations(module: Path) -> list[str]:
    tree = ast.parse(module.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(
                f"{module}:{node.lineno}: imports {alias.name}"
                for alias in node.names
                if alias.name == "finecode_common"
                or alias.name.startswith("finecode_common.")
            )
        elif isinstance(node, ast.ImportFrom) and _is_finecode_common_module(
            node.module
        ):
            found.append(f"{module}:{node.lineno}: imports from {node.module}")
    return found


def _collect_dependency_violations(
    requirements: list[str], source: Path, found: list[str]
) -> None:
    found.extend(
        f"{source}: requires {requirement}"
        for requirement in requirements
        if _requirement_name(requirement) == "finecode-common"
    )


def _visit_preset_node(node: object, preset: Path, found: list[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "dependencies" and isinstance(value, list):
                _collect_dependency_violations(
                    [
                        requirement
                        for requirement in value
                        if isinstance(requirement, str)
                    ],
                    preset,
                    found,
                )
            else:
                _visit_preset_node(value, preset, found)
    elif isinstance(node, list):
        for item in node:
            _visit_preset_node(item, preset, found)


def _requirement_violations(package: Path) -> list[str]:
    found: list[str] = []
    pyproject = tomllib.loads((package / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject.get("project", {})
    _collect_dependency_violations(
        project.get("dependencies", []), package / "pyproject.toml", found
    )
    for group_reqs in project.get("optional-dependencies", {}).values():
        _collect_dependency_violations(group_reqs, package / "pyproject.toml", found)
    for preset in sorted(package.glob("**/preset.toml")):
        data = tomllib.loads(preset.read_text(encoding="utf-8"))
        _visit_preset_node(data, preset, found)
    return found


def _scan(packages: list[Path]) -> list[str]:
    violations: list[str] = []
    for package in packages:
        for module in _shipped_modules(package):
            violations.extend(_import_violations(module))
        violations.extend(_requirement_violations(package))
    return violations


def test_extensions_avoid_finecode_common() -> None:
    """No shipped extension module or runtime requirement touches finecode_common."""
    packages = _extension_packages()
    print(f"scanned {len(packages)} extension packages")
    assert len(packages) >= 40, f"expected at least 40 packages, got {len(packages)}"
    names = {package.name for package in packages}
    assert "fine_python_uv" in names
    assert "fine_git_hooks" in names
    if (REPO_ROOT / ".agents").is_dir():
        assert "fine_aksem_swe_agent" in names
    violations = _scan(packages)
    assert violations == [], "\n".join(violations)


def test_scanner_flags_synthetic_violations(tmp_path: Path) -> None:
    """Negative control: the same scanner flags a bad import and requirement."""
    package = tmp_path / "fake_ext"
    module = package / "src" / "fake_ext" / "handler.py"
    module.parent.mkdir(parents=True)
    _ = module.write_text("from finecode_common import env_layout\n", encoding="utf-8")
    _ = (package / "pyproject.toml").write_text(
        '[project]\nname = "fake-ext"\ndependencies = ["finecode-common~=0.2.0"]\n',
        encoding="utf-8",
    )
    violations = _scan([package])
    assert any("handler.py" in violation for violation in violations)
    assert any("pyproject.toml" in violation for violation in violations)
