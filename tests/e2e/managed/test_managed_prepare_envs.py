"""Managed prepare-envs run creates envs outside the source root (P3.6, AC 2).

`prepare-envs` on a managed checkout creates the subproject dev_workspace
and the sibling `runtime` envs at their managed addresses, and no `.venvs`
appears anywhere under the source root.

Note: the sibling asserted here is the auto-added `runtime` env, not an
explicitly declared third env. An explicitly declared non-dev_workspace env
gets `finecode_extension_runner == <WM finecode version>` injected
(ADR-0159, pinned by `test_extension_runner_pin_injection.py`); with an
unreleased WM version that exact pin is unresolvable from the index, so its
install fails in any dev checkout — managed or not. Changing the pin is a
design decision outside this plan, so the test proves the address layout
with `runtime`, which exercises the same creation path.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from finecode_common import env_layout
from tests.e2e.conftest import resolve_finecode_closure
from tests.managed_fixtures import make_managed_tree


def _closure_entries() -> str:
    packages = resolve_finecode_closure()
    return "".join(
        f'    "{name} @ file://{path.as_posix()}",\n'
        for name, path in sorted(packages.items())
    )


def _write_root_pyproject(source: Path) -> None:
    (source / "pyproject.toml").write_text(
        "[project]\n"
        'name = "test-project"\n'
        'version = "0.1.0"\n'
        'requires-python = ">=3.11"\n'
        "\n"
        "[tool.finecode]\n"
        "\n"
        "[dependency-groups]\n"
        "dev_workspace = [\n"
        f"{_closure_entries()}"
        "]\n",
        encoding="utf-8",
    )


def _write_sub_pyproject(sub: Path) -> None:
    sub.mkdir(parents=True)
    (sub / "pyproject.toml").write_text(
        "[project]\n"
        'name = "test-subproject"\n'
        'version = "0.1.0"\n'
        'requires-python = ">=3.11"\n'
        "\n"
        "[tool.finecode]\n"
        "\n"
        "[dependency-groups]\n"
        "dev_workspace = [\n"
        f"{_closure_entries()}"
        "]\n",
        encoding="utf-8",
    )


def _python_in_venv(venv_dir: Path) -> Path:
    if sys.platform == "win32":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def test_prepare_envs_creates_managed_addresses(tmp_path: Path) -> None:
    """prepare-envs creates subproject dev_workspace and sibling runtime envs."""
    tree = make_managed_tree(tmp_path)
    _write_root_pyproject(tree.source)
    _write_sub_pyproject(tree.source / "sub")

    bootstrapped = subprocess.run(
        [sys.executable, "-m", "finecode", "bootstrap"],
        cwd=tree.source,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert bootstrapped.returncode == 0, (
        f"bootstrap exited {bootstrapped.returncode}\n"
        f"STDOUT:\n{bootstrapped.stdout}\nSTDERR:\n{bootstrapped.stderr}"
    )

    completed = subprocess.run(
        [sys.executable, "-m", "finecode", "prepare-envs"],
        cwd=tree.source,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    assert completed.returncode == 0, (
        f"prepare-envs exited {completed.returncode}\n"
        f"STDOUT:\n{completed.stdout}\nSTDERR:\n{completed.stderr}"
    )

    for project, env in (
        (tree.source, "dev_workspace"),
        (tree.source, "runtime"),
        (tree.source / "sub", "dev_workspace"),
        (tree.source / "sub", "runtime"),
    ):
        address = env_layout.env_address(project, env)
        assert address.exists(), f"env {env} missing at {address}"
        assert _python_in_venv(address).exists(), f"no python at {address}"

    assert list(tree.source.rglob(".venvs")) == []
