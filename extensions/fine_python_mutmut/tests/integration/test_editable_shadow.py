"""The project installed editable in the env must not shadow the mutated copy.

Each test builds a throwaway venv with uv, installs the fixture editable and
runs the real handler inside that venv. A known survivor and a known killed
mutant must both be reported, so all-survived (the installed copy shadowing
the mirror) fails the test. A negative control re-imports a pristine copy and
must see every mutant survive, proving all-survived is an observable outcome.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fine_python_lang.run_python_mutation_tests_action import (
    RunPythonMutationTestsAction,
    RunPythonMutationTestsRunPayload,
    RunPythonMutationTestsRunResult,
)
from finecode_extension_api import code_action
from finecode_extension_runner.testing import handler_test_session

from fine_python_mutmut.work_dir import for_project

pytestmark = [
    pytest.mark.skipif(
        sys.platform == "win32",
        reason="mutation testing is Linux and macOS only",
    ),
    pytest.mark.skipif(
        shutil.which("uv") is None,
        reason="uv binary not available in this environment",
    ),
]

FIXTURE = Path(__file__).resolve().parent.parent / "data" / "handler_fixture"
ACTION = RunPythonMutationTestsAction.__name__
ACTION_SOURCE = (
    "fine_python_lang.run_python_mutation_tests_action.RunPythonMutationTestsAction"
)
HANDLER_SOURCE = "fine_python_mutmut.mutmut_handler.MutmutRunMutationTestsHandler"
SOURCE_ROOT = Path(__file__).resolve().parents[4]

LOCAL_PACKAGES = [
    "extensions/fine_python_mutmut",
    "extensions/fine_inspect_code",
    "extensions/fine_test",
    "extensions/fine_python_lang",
    "extensions/fine_check_imports",
    "extensions/fine_code_hierarchy",
    "extensions/fine_envs",
    "extensions/fine_format",
    "extensions/fine_inlay_hints",
    "extensions/fine_lint",
    "extensions/fine_semantic_tokens",
    "extensions/fine_src_artifacts",
    "extensions/fine_symbol_info",
    "extensions/fine_type_check",
    "extensions/fine_audit_code",
    "finecode_extension_api",
]

HATCHLING_TOML = """
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["app", "tests"]
"""

UV_BUILD_TOML = """
[build-system]
requires = ["uv_build>=0.9"]
build-backend = "uv_build"

[tool.uv.build-backend]
module-name = "app"
module-root = ""
"""


def _actions() -> dict[str, dict]:
    return {
        ACTION: {
            "source": ACTION_SOURCE,
            "handlers": [{"name": "mutmut", "source": HANDLER_SOURCE, "config": {}}],
        },
    }


def _mirror(project_dir: Path) -> Path:
    return for_project(project_dir / ".cache", project_dir).mirror


def _meta_counts(mirror: Path) -> dict[str, int]:
    counts = {"survived": 0, "no-tests": 0, "other": 0}
    for meta_path in sorted((mirror / "mutants").rglob("*.meta")):
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        for code in raw["exit_code_by_key"].values():
            if code == 0:
                counts["survived"] += 1
            elif code in (5, 33):
                counts["no-tests"] += 1
            else:
                counts["other"] += 1
    return counts


def _project_with_backend(tmp_path: Path, name: str, backend_toml: str) -> Path:
    project_dir = tmp_path / name
    shutil.copytree(FIXTURE, project_dir)
    with (project_dir / "pyproject.toml").open("a", encoding="utf-8") as stream:
        stream.write(backend_toml)
    return project_dir


def _make_venv(venv_dir: Path) -> Path:
    completed = subprocess.run(
        ["uv", "venv", str(venv_dir)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    venv_python = venv_dir / "bin" / "python"
    assert venv_python.exists()
    return venv_python


def _install(venv_python: Path, project_dir: Path) -> None:
    """Install the fixture plus the handler's local closure into the venv.

    A real `mutation` env holds `fine_python_mutmut` with its dependencies
    resolved from local source, so the throwaway venv mirrors that: every
    local package is installed editable and the rest comes from the cache.
    """
    args: list[str] = ["uv", "pip", "install", "--python", str(venv_python)]
    for package in LOCAL_PACKAGES:
        args += ["-e", str(SOURCE_ROOT / package)]
    args += [
        "-e",
        str(project_dir),
        "mutmut==3.8.1",
        "pytest>=8.0.0,<10.0.0",
        "pytest-asyncio>=0.24.0",
        # Stands in for the ER host: `finecode_extension_api.workspace_utils`
        # imports loguru at module level, and in a real env the host runner
        # (which declares `loguru==0.7.*`) provides it in the same interpreter.
        "loguru==0.7.*",
    ]
    completed = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert completed.returncode == 0, completed.stderr


async def _run_in_venv(
    monkeypatch: pytest.MonkeyPatch, venv_python: Path, project_dir: Path
) -> RunPythonMutationTestsRunResult:
    """Run the handler with the venv's interpreter driving mutmut.

    Patching `sys.executable` redirects the handler's mutmut binary and both
    helper subprocesses into the venv, which holds this extension editable.
    """
    monkeypatch.setattr(sys, "executable", str(venv_python))
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        result = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
    assert isinstance(result, RunPythonMutationTestsRunResult)
    return result


async def test_hatchling_editable_does_not_shadow_mutated_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hatchling editable install still reports the killed mutant as killed.

    The fixture's `add` mutants are killed by its tests; if the installed
    copy shadowed the mirror, every mutant would survive and the killed
    count below would be zero.
    """
    project_dir = _project_with_backend(tmp_path, "proj", HATCHLING_TOML)
    venv_python = _make_venv(tmp_path / "venv-hatch")
    _install(venv_python, project_dir)
    result = await _run_in_venv(monkeypatch, venv_python, project_dir)
    assert result.return_code is code_action.RunReturnCode.SUCCESS
    counts = _meta_counts(_mirror(project_dir))
    assert counts["survived"] >= 1
    assert counts["other"] >= 1
    diagnostics = [d for v in result.messages.values() for d in v]
    assert len(diagnostics) == counts["survived"] + counts["no-tests"]
    assert any(
        d.code == "survived" and "logger" in (d.message or "") for d in diagnostics
    )


async def test_uv_build_editable_does_not_shadow_mutated_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A uv_build editable install still reports the killed mutant as killed.

    Same shadowing guard as the hatchling test, through uv's own backend,
    which only installs the `app` package of the fixture.
    """
    project_dir = _project_with_backend(tmp_path, "proj", UV_BUILD_TOML)
    venv_python = _make_venv(tmp_path / "venv-uv-build")
    _install(venv_python, project_dir)
    result = await _run_in_venv(monkeypatch, venv_python, project_dir)
    assert result.return_code is code_action.RunReturnCode.SUCCESS
    counts = _meta_counts(_mirror(project_dir))
    assert counts["survived"] >= 1
    assert counts["other"] >= 1
    diagnostics = [d for v in result.messages.values() for d in v]
    assert len(diagnostics) == counts["survived"] + counts["no-tests"]
    assert any(
        d.code == "survived" and "logger" in (d.message or "") for d in diagnostics
    )


def _write_negative_control(project_dir: Path) -> None:
    """Tests call the mirror for coverage but assert on a pristine copy.

    Expected values come from a pristine copy loaded by path, while the
    mirror's functions are still called (so mutmut sees coverage) without
    asserting on their results. Every covered mutant therefore survives.
    """
    (project_dir / "tests" / "test_victim.py").write_text(
        '"""Negative control: expected values come from a pristine copy."""\n'
        "\n"
        "import importlib.util\n"
        "import os\n"
        "from pathlib import Path\n"
        "\n"
        "from app import victim as mirror\n"
        "\n"
        "\n"
        "def _load_pristine():\n"
        "    location = Path(os.environ['VICTIM_PRISTINE_SRC']) / 'app' / 'victim.py'\n"
        "    spec = importlib.util.spec_from_file_location('pristine_victim', location)\n"
        "    assert spec is not None and spec.loader is not None\n"
        "    module = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(module)\n"
        "    return module\n"
        "\n"
        "\n"
        "_pristine = _load_pristine()\n"
        "\n"
        "\n"
        "def test_add():\n"
        "    mirror.add(1, 2)\n"
        "    assert _pristine.add(1, 2) == 3\n"
        "\n"
        "\n"
        "def test_process():\n"
        "    mirror.process([1, 2])\n"
        "    assert _pristine.process([1, 2]) == [2, 4]\n"
        "\n"
        "\n"
        "def test_helper():\n"
        "    mirror.helper_unused(1)\n"
        "    assert _pristine.helper_unused(1) == 2\n",
        encoding="utf-8",
    )


async def test_pristine_reimport_makes_every_mutant_survive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control for the shadowing tests: all-survived is observable.

    If the harness could never report surviving mutants (or always did), one
    of the two sides would pass vacuously. Here every mutant is covered and
    every test passes, so every verdict must be survived.
    """
    project_dir = _project_with_backend(tmp_path, "proj", HATCHLING_TOML)
    pristine_dir = tmp_path / "pristine"
    shutil.copytree(FIXTURE, pristine_dir)
    _write_negative_control(project_dir)
    monkeypatch.setenv("VICTIM_PRISTINE_SRC", str(pristine_dir))
    venv_python = _make_venv(tmp_path / "venv-control")
    _install(venv_python, project_dir)
    result = await _run_in_venv(monkeypatch, venv_python, project_dir)
    assert result.return_code is code_action.RunReturnCode.SUCCESS
    counts = _meta_counts(_mirror(project_dir))
    total = counts["survived"] + counts["no-tests"] + counts["other"]
    assert total >= 1
    assert counts["other"] == 0
    assert counts["no-tests"] == 0
    diagnostics = [d for v in result.messages.values() for d in v]
    assert len(diagnostics) == total
    assert all(d.code == "survived" for d in diagnostics)
