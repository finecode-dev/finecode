"""Shared helpers and fixtures for e2e server lifecycle tests."""

from __future__ import annotations

import contextlib
import importlib.util
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.managed_fixtures import make_managed_tree

# ---------------------------------------------------------------------------
# Process helpers
# ---------------------------------------------------------------------------


def find_free_port() -> int:
    """Bind to port 0 and return the assigned port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for_file(path: Path, timeout: float = 15.0) -> bool:
    """Poll until *path* exists and is non-empty."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.stat().st_size > 0:
            return True
        time.sleep(0.2)
    return False


def wait_for_port(host: str, port: int, timeout: float = 15.0) -> bool:
    """Poll until a TCP connection to *host:port* succeeds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except (ConnectionRefusedError, OSError):
            time.sleep(0.2)
    return False


def start_server(args: list[str], cwd: Path) -> subprocess.Popen:
    """Launch ``python -m finecode <args>`` in an isolated process group.

    Using ``start_new_session=True`` ensures the server and any subprocesses
    it spawns (e.g. WM server started by the MCP server) share a dedicated
    process group, so ``sigint_group`` / ``kill_group`` can reach all of them.

    Stderr is forwarded to the parent process (captured by pytest and shown on
    failure) via a background thread so the pipe buffer never blocks the child.
    """
    proc = subprocess.Popen(
        [sys.executable, "-m", "finecode", *args],
        cwd=cwd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    def _forward_stderr():
        assert proc.stderr is not None
        for line in proc.stderr:
            sys.stderr.buffer.write(line)
            sys.stderr.buffer.flush()

    threading.Thread(target=_forward_stderr, daemon=True).start()
    return proc


def sigint_group(proc: subprocess.Popen) -> None:
    """Deliver a graceful interrupt signal to the entire process group of *proc*.

    On Unix: sends SIGINT to the process group via ``os.killpg``.
    On Windows: sends ``CTRL_C_EVENT`` to the process group.  This requires the
    process to have been started with ``CREATE_NEW_PROCESS_GROUP``, which
    ``subprocess.Popen(..., start_new_session=True)`` guarantees on Windows.
    """
    if sys.platform == "win32":
        os.kill(proc.pid, signal.CTRL_C_EVENT)
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGINT)


def kill_group(proc: subprocess.Popen) -> None:
    """Forcefully kill proc and all its descendants (test teardown).

    On Unix: kills the entire process group via ``os.killpg(SIGKILL)`` so
    children that share the group (e.g. WM spawned inside an MCP session) are
    also terminated, and reaps *proc* so an unreaped zombie cannot keep the
    group non-empty. macOS answers killpg on a zombie-only group with EPERM
    rather than ESRCH, so that is tolerated like "no such group".
    On Windows: ``os.killpg`` is not available, so the process tree is walked
    with psutil and each member is force-killed individually.
    """
    if sys.platform == "win32":
        try:
            import psutil

            parent = psutil.Process(proc.pid)
            for child in parent.children(recursive=True):
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass
            parent.kill()
        except Exception:  # noqa: BLE001
            proc.kill()
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        # Reap proc: an unreaped zombie keeps the group non-empty, and macOS
        # answers killpg on a zombie-only group with EPERM rather than ESRCH.
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)


def wm_shared_port_file() -> Path:
    """Return the shared WM discovery file path for the active Python venv.

    Mirrors the formula in ``wm_server._cache_dir()``:
    ``Path(sys.executable).parent.parent / "cache" / "finecode" / "wm_port"``
    """
    return Path(sys.executable).parent.parent / "cache" / "finecode" / "wm_port"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def workspace_dir(tmp_path: Path) -> Path:
    """Minimal FineCode workspace with an empty pyproject.toml."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "test-project"\nversion = "0.1.0"\n\n[tool.finecode]\n'
    )
    return tmp_path


def _repair_copied_venv_path(venv_dir: Path, old_venv_dir: Path) -> None:
    """Rewrite the recorded self-path in a copied venv's activate script.

    `shutil.copytree` preserves the source venv's absolute path baked into
    `bin/activate` (or `Scripts/activate.bat` on Windows) at creation time.
    ``finecode.wm_server.runner.finecode_cmd`` reads that recorded path to
    detect venvs that were moved/renamed on disk; on a mismatch it wipes and
    reinstalls the env from the project's raw ``dependency-groups`` (see
    ``VenvRelocatedError``), which would strip the pre-seeded
    ``finecode_extension_runner`` install this fixture relies on. The ER is
    started via ``<venv>/bin/python -m finecode_extension_runner...`` — never
    through a console script — so only this recorded path, not any script's
    shebang, needs to match the copy's new location.
    """
    if sys.platform == "win32":
        activate_path = venv_dir / "Scripts" / "activate.bat"
    else:
        activate_path = venv_dir / "bin" / "activate"
    content = activate_path.read_text()
    activate_path.write_text(content.replace(str(old_venv_dir), str(venv_dir)))


def _build_workspace_with_er_venv(tmp_path: Path) -> Path:
    """Shared setup for ``workspace_dir_with_er`` and its stuck-ER variant."""
    (tmp_path / "pyproject.toml").write_text(
        "[project]\n"
        'name = "test-project"\n'
        'version = "0.1.0"\n'
        "\n"
        "[dependency-groups]\n"
        'dev_workspace = ["finecode"]\n'
        "\n"
        "[tool.finecode]\n\n"
        "[[tool.finecode.actions]]\n"
        'name = "test_action"\n\n'
        "[[tool.finecode.actions.handlers]]\n"
        'handler = "fine_envs.DumpConfigHandler"\n'
        'env = "dev_workspace"\n'
    )
    venvs_dir = tmp_path / ".venvs"
    venvs_dir.mkdir()
    current_venv = Path(sys.executable).parent.parent
    new_venv_dir = venvs_dir / "dev_workspace"
    shutil.copytree(current_venv, new_venv_dir, symlinks=True)
    _repair_copied_venv_path(new_venv_dir, current_venv)
    return tmp_path


@pytest.fixture
def workspace_dir_with_er(tmp_path: Path) -> Path:
    """Workspace with a dev_workspace env copied from the current Python venv.

    Copying (rather than symlinking) gives each test an isolated venv the WM
    can write into (e.g. cache files) without conflicting with parallel tests.
    ``finecode_extension_runner`` is already installed in the active venv, so
    the WM can start a real ER immediately without running prepare-envs.
    """
    return _build_workspace_with_er_venv(tmp_path)


@pytest.fixture
def managed_workspace_dir_with_er(tmp_path: Path) -> Path:
    """Managed (S1) workspace with a dev_workspace env at its managed address.

    Same shape as ``workspace_dir_with_er`` but declared managed: the project
    lives at ``<L>/finecode/ws/source`` and its env at
    ``<L>/finecode/ws/envs/.venvs/dev_workspace``. Returns the source dir.
    """
    return _build_managed_workspace_with_er_venv(tmp_path)


def _build_managed_workspace_with_er_venv(tmp_path: Path) -> Path:
    """Managed variant of ``_build_workspace_with_er_venv`` (P3.6)."""
    from finecode_common import env_layout

    tree = make_managed_tree(tmp_path)
    (tree.source / "pyproject.toml").write_text(
        "[project]\n"
        'name = "test-project"\n'
        'version = "0.1.0"\n'
        "\n"
        "[dependency-groups]\n"
        'dev_workspace = ["finecode"]\n'
        "\n"
        "[tool.finecode]\n\n"
        "[[tool.finecode.actions]]\n"
        'name = "test_action"\n\n'
        "[[tool.finecode.actions.handlers]]\n"
        'handler = "fine_envs.DumpConfigHandler"\n'
        'env = "dev_workspace"\n'
    )
    venv_dir = env_layout.env_address(tree.source, "dev_workspace")
    venv_dir.parent.mkdir(parents=True)
    current_venv = Path(sys.executable).parent.parent
    shutil.copytree(current_venv, venv_dir, symlinks=True)
    _repair_copied_venv_path(venv_dir, current_venv)
    return tree.source


def resolve_finecode_closure() -> dict[str, Path]:
    """Local monorepo packages `finecode` transitively depends on, by name.

    Shared by the bootstrap e2e (which must point every first-party package
    at local source via `file://` so the test is independent of PyPI's
    publish state) and the managed prepare-envs e2e.
    """
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "list_dev_workspace_editables.py"
    spec = importlib.util.spec_from_file_location(
        "list_dev_workspace_editables", script_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.resolve_workspace_packages(repo_root, roots=["finecode"])


@pytest.fixture
def workspace_dir_with_stuck_er(tmp_path: Path) -> Path:
    """Like ``workspace_dir_with_er``, but the dev_workspace ER never reports
    its port — it hangs right after being spawned and is never reachable over
    RPC, simulating a start attempt that stalls (e.g. under severe resource
    contention) rather than one that fails outright.

    Replaces the copied venv's ``bin/python`` with a wrapper that intercepts
    only the exact ``-m finecode_extension_runner.cli start ...`` invocation
    (what the WM actually runs to launch an ER, see ``finecode_cmd``) and
    hangs instead of running it; any other invocation still delegates to the
    real interpreter, so the venv otherwise behaves normally.
    """
    workspace_dir = _build_workspace_with_er_venv(tmp_path)
    python_path = workspace_dir / ".venvs" / "dev_workspace" / "bin" / "python"
    real_python = python_path.resolve()
    python_path.unlink()
    python_path.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *"finecode_extension_runner.cli start"*)\n'
        "    exec sleep 3600\n"
        "    ;;\n"
        "  *)\n"
        f'    exec "{real_python}" "$@"\n'
        "    ;;\n"
        "esac\n"
    )
    python_path.chmod(0o755)
    return workspace_dir
