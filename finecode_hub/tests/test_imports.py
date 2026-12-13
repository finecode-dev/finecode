"""The Hub imports only the standard library and its declared dependencies.

If a Hub module reached for the workspace runtime or an undeclared
third-party package, a Hub process could execute host configuration it must
never trust. This check scans every import under ``src/`` and allows only
the standard library, ``finecode_hub`` itself and the top-level names of
distributions declared in ``finecode_hub/pyproject.toml``.
"""

from __future__ import annotations

import ast
import importlib.metadata
import inspect
import json
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from packaging.requirements import Requirement

PACKAGE_DIR = Path(__file__).resolve().parents[1]
SRC_ROOT = PACKAGE_DIR / "src" / "finecode_hub"
PYPROJECT = PACKAGE_DIR / "pyproject.toml"


def _normalize_dist_name(name: str) -> str:
    """Normalize a distribution name per PEP 503 for comparison."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _declared_top_level_names(pyproject_path: Path) -> set[str]:
    """Top-level import names provided by the declared dependencies.

    Names enter only through ``[project].dependencies`` of the given
    ``pyproject.toml``, resolved through installed distribution metadata.
    """
    with pyproject_path.open("rb") as handle:
        project = tomllib.load(handle)["project"]
    wanted = {
        _normalize_dist_name(Requirement(dep).name)
        for dep in project.get("dependencies", [])
    }
    names: set[str] = set()
    for top_level, dists in importlib.metadata.packages_distributions().items():
        for dist in dists:
            if _normalize_dist_name(dist) in wanted:
                names.add(top_level)
                break
    return names


def _top_level_imports_of_file(path: Path) -> set[str]:
    """Top-level names imported by one file, including nested imports."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or node.module is None:
                continue
            names.add(node.module.split(".")[0])
    return names


@dataclass(frozen=True)
class DisallowedImport:
    file: Path
    name: str


def find_disallowed_imports(
    source_root: Path, allowed: set[str]
) -> list[DisallowedImport]:
    """Every import under ``source_root`` whose top-level name is not allowed."""
    violations: list[DisallowedImport] = []
    for path in sorted(source_root.rglob("*.py")):
        names = sorted(_top_level_imports_of_file(path))
        violations.extend(
            DisallowedImport(file=path, name=name)
            for name in names
            if name not in allowed
        )
    return violations


def check_package_imports(
    source_root: Path, pyproject_path: Path
) -> list[DisallowedImport]:
    """Scan ``source_root`` against the dependencies declared in ``pyproject``."""
    allowed = (
        set(sys.stdlib_module_names)
        | {"finecode_hub"}
        | _declared_top_level_names(pyproject_path)
    )
    return find_disallowed_imports(source_root, allowed)


def test_hub_imports_only_stdlib_and_declared_dependencies() -> None:
    """Hub modules cannot pull the workspace runtime into a Hub process.

    An undeclared import would load code the Hub must never execute, so any
    name outside the standard library and the declared dependencies fails
    the suite until the dependency is declared.
    """
    violations = check_package_imports(SRC_ROOT, PYPROJECT)
    rendered = [f"{item.file}:{item.name}" for item in violations]
    assert rendered == [], rendered


def test_import_check_flags_a_package_it_has_never_seen(
    tmp_path: Path,
) -> None:
    """The check needs no per-package list, so a new package cannot slip by.

    Because unknown names are refused by default, a planted dependency the
    check has never seen is reported without any list being edited.
    """
    package = tmp_path / "some_pkg"
    package.mkdir()
    _ = (package / "plain.py").write_text(
        "import fine_python_never_seen\n", encoding="utf-8"
    )
    _ = (package / "nested.py").write_text(
        "def load():\n    import finecode\n    return finecode\n",
        encoding="utf-8",
    )
    allowed = (
        set(sys.stdlib_module_names)
        | {"finecode_hub"}
        | _declared_top_level_names(PYPROJECT)
    )
    violations = find_disallowed_imports(package, allowed)
    by_file = {item.file.name: item.name for item in violations}
    assert by_file.get("plain.py") == "fine_python_never_seen"
    assert by_file.get("nested.py") == "finecode"

    helper_source = "\n".join(
        inspect.getsource(function)
        for function in (
            _declared_top_level_names,
            _top_level_imports_of_file,
            find_disallowed_imports,
            check_package_imports,
        )
    )
    for token in ("FORBIDDEN", "DENY", "DENYLIST", "BLOCKLIST"):
        assert token not in helper_source


def test_entry_modules_load_no_forbidden_module() -> None:
    """Starting the Hub never loads the workspace runtime or extensions.

    The Hub runs outside every workspace boundary, so importing its entry
    modules must not pull in workspace or extension code even when those
    distributions are installed next to it.
    """
    probe = (
        "import json, sys; "
        "import finecode_hub.cli, finecode_hub.server, finecode_hub.client; "
        "print(json.dumps(sorted({name.split('.')[0] for name in sys.modules})))"
    )
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    loaded = json.loads(completed.stdout)
    forbidden = {
        "finecode",
        "finecode_extension_runner",
        "finecode_extension_api",
        "finecode_agents_tooling",
    }
    assert not (forbidden & set(loaded)), sorted(forbidden & set(loaded))
    unexpected = [name for name in loaded if name.startswith("fine_")]
    assert unexpected == [], unexpected
