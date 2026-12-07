"""Foreground WM runs with the defined workspace environment (R2.1).

A managed WM started in the foreground must re-execute itself with the
builder's environment, so hostile client variables never reach it or its ERs.
A missing home must refuse with a named error instead of serving.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psutil
import pytest
from finecode_common.workspace_environment import build_workspace_environment

from tests.e2e.conftest import kill_group, wait_for_file, wait_for_port
from tests.managed_fixtures import (
    ManagedTree,
    make_managed_tree,
    managed_python,
)
from tests.venv_copies import copy_venv_for_test

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="managed layouts are Linux-only"
)

_HOSTILE = {
    "GH_TOKEN": "hostile-token",
    "SSH_AUTH_SOCK": "/tmp/hostile-agent.sock",
    "GIT_ASKPASS": "/tmp/hostile-askpass",
    "PYTHONPATH": "/tmp/hostile",
    "FINECODE_OTLP_ENDPOINT": "http://hostile:4317",
    "LANG": "hostile.UTF-8",
}


def _read_environ(pid: int) -> dict[str, str]:
    raw = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    out: dict[str, str] = {}
    for item in raw:
        if b"=" in item:
            key, value = item.split(b"=", 1)
            out[key.decode()] = value.decode(errors="replace")
    return out


def _write_project_with_er(tree: ManagedTree) -> None:
    _ = (tree.source / "pyproject.toml").write_text(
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
        'env = "dev_workspace"\n',
        encoding="utf-8",
    )


def _spawn_foreground(
    python: Path, source: Path, port_file: Path, env: dict[str, str]
) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [
            str(python),
            "-m",
            "finecode",
            "start-wm-server",
            "--port-file",
            str(port_file),
            "--disconnect-timeout",
            "30",
        ],
        cwd=str(source),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )


def _add_dir_and_wait_er(proc: Any, source: Path, port: int) -> int:

    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "workspace/addDir",
                "params": {"dirPath": str(source)},
            }
        ).encode()
        sock.sendall(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        sock.settimeout(30)
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = sock.recv(1)
            if not chunk:
                break
            raw += chunk
    wm_process = psutil.Process(proc.pid)
    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline:
        try:
            children: list[Any] = wm_process.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            children = []
        for child in children:
            try:
                cmdline = " ".join(child.cmdline())
            except (
                psutil.NoSuchProcess,
                psutil.AccessDenied,
                psutil.ZombieProcess,
            ):
                cmdline = ""
            if "finecode_extension_runner" in cmdline:
                return int(child.pid)
        time.sleep(0.5)
    raise AssertionError("no ER child appeared after workspace/addDir")


def _assert_is_defined_environment(
    actual: dict[str, str], expected: dict[str, str]
) -> None:
    assert "GH_TOKEN" not in actual, "hostile GH_TOKEN reached the WM environment"
    assert "SSH_AUTH_SOCK" not in actual
    extra = set(actual) - set(expected) - {"LC_CTYPE"}
    assert not extra, f"unexpected variables in process environment: {sorted(extra)}"
    for key, value in expected.items():
        assert actual.get(key) == value, f"{key}: {actual.get(key)!r} != {value!r}"


def test_foreground_start_runs_with_defined_environment(tmp_path: Path) -> None:
    """A foreground managed WM and its ER run with the builder's environment.

    Without the re-exec, hostile client variables leak into the WM and every
    ER it spawns, defeating the isolation the defined environment promises.
    """
    tree = make_managed_tree(tmp_path)
    _write_project_with_er(tree)
    python = managed_python(tree)
    expected = build_workspace_environment(tree.wrapper)
    port_file = tmp_path / "wm_port"
    env = dict(os.environ)
    env.update(_HOSTILE)
    env["HOME"] = "/tmp/hostile-home"
    env["TMPDIR"] = "/tmp/hostile-tmp"
    env["PATH"] = "/tmp/hostile-bin:" + env.get("PATH", "")

    proc = _spawn_foreground(python, tree.source, port_file, env)
    try:
        assert wait_for_file(port_file, timeout=60), "WM did not write port file"
        port = int(port_file.read_text(encoding="utf-8").strip())
        assert wait_for_port("127.0.0.1", port, timeout=30)
        wm_environ = _read_environ(proc.pid)
        _assert_is_defined_environment(wm_environ, expected)
        er_pid = _add_dir_and_wait_er(proc, tree.source, port)
        er_environ = _read_environ(er_pid)
        _assert_is_defined_environment(er_environ, expected)
    finally:
        kill_group(proc)


def test_foreground_start_refuses_naming_home(tmp_path: Path) -> None:
    """A managed WM with no home refuses instead of serving with the client env.

    Starting without the workspace home would leave the WM running under the
    client's HOME; the refusal names HOME so the operator knows what to fix.
    """
    tree = make_managed_tree(tmp_path)
    _write_project_with_er(tree)
    python = managed_python(tree)
    shutil.rmtree(tree.wrapper / "home")
    port_file = tmp_path / "wm_port"
    env = dict(os.environ)
    env.update(_HOSTILE)

    proc = subprocess.Popen(
        [
            str(python),
            "-m",
            "finecode",
            "start-wm-server",
            "--port-file",
            str(port_file),
            "--keep-alive",
        ],
        cwd=str(tree.source),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        try:
            _, stderr = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            kill_group(proc)
            raise AssertionError(
                "expected exit 1, the WM kept serving without a home"
            ) from None
        assert proc.returncode == 1, f"expected exit 1, got {proc.returncode}"
        assert "workspace-environment: HOME" in stderr
    finally:
        kill_group(proc)
    assert (
        not port_file.exists() or not port_file.read_text(encoding="utf-8").strip()
    ), "no port must be written on refusal"


def test_unmanaged_foreground_start_inherits_client_environment(
    workspace_dir: Path, tmp_path: Path
) -> None:
    """An unmanaged foreground WM keeps today's inherited environment.

    The defined environment applies only to managed workspaces; unmanaged
    checkouts must see no behavior change.
    """
    port_file = tmp_path / "wm_port"
    env = dict(os.environ)
    env["FINECODE_TEST_INHERIT_MARKER"] = "inherit-me"
    unmanaged_venv = tmp_path / "unmanaged-venv"
    _ = copy_venv_for_test(Path(sys.executable).parent.parent, unmanaged_venv)
    if sys.platform == "win32":
        unmanaged_python = unmanaged_venv / "Scripts" / "python.exe"
    else:
        unmanaged_python = unmanaged_venv / "bin" / "python"
    proc = _spawn_foreground(unmanaged_python, workspace_dir, port_file, env)
    try:
        assert wait_for_file(port_file, timeout=60), "WM did not write port file"
        wm_environ = _read_environ(proc.pid)
        assert wm_environ.get("FINECODE_TEST_INHERIT_MARKER") == "inherit-me"
    finally:
        kill_group(proc)


def test_configured_setting_reaches_wm_and_er(tmp_path: Path) -> None:
    """A configured setting reaches the WM and its ERs, not the client's value.

    Workspace configuration is the only channel for settings in a managed
    workspace; the client's own value must not win.
    """
    tree = make_managed_tree(tmp_path)
    _write_project_with_er(tree)
    user_file = tree.source / "finecode-workspace-user.toml"
    with open(user_file, "a", encoding="utf-8") as handle:
        _ = handle.write(
            '\n[environment]\nFINECODE_OTLP_ENDPOINT = "http://configured:4317"\n'
        )
    python = managed_python(tree)
    expected = build_workspace_environment(tree.wrapper)
    assert expected["FINECODE_OTLP_ENDPOINT"] == "http://configured:4317"
    port_file = tmp_path / "wm_port"
    env = dict(os.environ)
    env.update(_HOSTILE)
    env["FINECODE_OTLP_ENDPOINT"] = "http://client:4317"

    proc = _spawn_foreground(python, tree.source, port_file, env)
    try:
        assert wait_for_file(port_file, timeout=60), "WM did not write port file"
        port = int(port_file.read_text(encoding="utf-8").strip())
        assert wait_for_port("127.0.0.1", port, timeout=30)
        wm_environ = _read_environ(proc.pid)
        assert wm_environ.get("FINECODE_OTLP_ENDPOINT") == "http://configured:4317"
        er_pid = _add_dir_and_wait_er(proc, tree.source, port)
        er_environ = _read_environ(er_pid)
        assert er_environ.get("FINECODE_OTLP_ENDPOINT") == "http://configured:4317"
    finally:
        kill_group(proc)


def _hostile_client_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(_HOSTILE)
    env["HOME"] = "/tmp/hostile-home"
    env["TMPDIR"] = "/tmp/hostile-tmp"
    env["PATH"] = "/tmp/hostile-bin:" + env.get("PATH", "")
    return env


def _managed_discovery_file(tree: ManagedTree) -> Path:
    from finecode_common import env_layout as _layout

    venv_dir = _layout.env_address(tree.source, "dev_workspace")
    return venv_dir / "cache" / "finecode" / "wm_port"


def _pid_listening_on(port: int) -> int | None:
    try:
        for conn in psutil.net_connections(kind="inet"):
            try:
                laddr = conn.laddr
                status = conn.status
            except AttributeError:
                continue
            conn_port: int | None = None
            if isinstance(laddr, tuple) and len(laddr) == 2:
                conn_port = int(laddr[1])
            else:
                conn_port = getattr(laddr, "port", None)
            if conn_port == port and status == "LISTEN" and conn.pid:
                return int(conn.pid)
    except (psutil.AccessDenied, psutil.NoSuchProcess):
        return None
    return None


def _wait_wm_pid(port: int, timeout: float = 30.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pid = _pid_listening_on(port)
        if pid is not None:
            return pid
        time.sleep(0.2)
    raise AssertionError(f"no LISTEN pid found for port {port}")


def _er_pid_for_wm(wm_pid: int, timeout: float = 60.0) -> int:
    try:
        wm_process = psutil.Process(wm_pid)
    except psutil.NoSuchProcess:
        raise AssertionError("WM process is gone before its ER appeared") from None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            children: list[Any] = wm_process.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            children = []
        for child in children:
            try:
                cmdline = " ".join(child.cmdline())
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                cmdline = ""
            if "finecode_extension_runner" in cmdline:
                return int(child.pid)
        time.sleep(0.5)
    raise AssertionError("no ER child appeared for the WM")


def _kill_pid(pid: int) -> None:
    try:
        proc = psutil.Process(pid)
        proc.kill()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return
    try:
        proc.wait(timeout=10)
    except (psutil.NoSuchProcess, psutil.TimeoutExpired, psutil.AccessDenied):
        pass


def test_detached_start_path(tmp_path: Path) -> None:
    """A detached managed WM and its ER run with the defined environment.

    The autostart entry starts the shared server detached; hostile client
    variables must not reach the server it leaves behind or its runners.
    """
    tree = make_managed_tree(tmp_path)
    _write_project_with_er(tree)
    python = managed_python(tree)
    expected = build_workspace_environment(tree.wrapper)
    env = _hostile_client_env()
    discovery = _managed_discovery_file(tree)
    if discovery.exists():
        discovery.unlink()
    proc = subprocess.Popen(
        [str(python), "-m", "finecode", "start-wm-server", "--detach", "--keep-alive"],
        cwd=str(tree.source),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    wm_pid: int | None = None
    try:
        try:
            _, stderr = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            kill_group(proc)
            raise AssertionError("detached start did not exit") from None
        assert proc.returncode == 0, f"detached start failed: {stderr}"
        assert wait_for_file(discovery, timeout=60), "shared WM did not appear"
        port = int(discovery.read_text(encoding="utf-8").strip())
        assert wait_for_port("127.0.0.1", port, timeout=30)
        wm_pid = _wait_wm_pid(port)
        wm_environ = _read_environ(wm_pid)
        _assert_is_defined_environment(wm_environ, expected)
        er_pid = _add_dir_and_wait_er(psutil.Process(wm_pid), tree.source, port)
        er_environ = _read_environ(er_pid)
        _assert_is_defined_environment(er_environ, expected)
    finally:
        kill_group(proc)
        if wm_pid is not None:
            _kill_pid(wm_pid)


def test_cli_shared_and_dedicated_paths(tmp_path: Path) -> None:
    """CLI shared and dedicated servers run with the defined environment.

    Both `version --shared-server` and a dedicated start must leave the
    hostile shell behind; cache locations resolve under the layout root.
    """
    tree = make_managed_tree(tmp_path)
    _write_project_with_er(tree)
    python = managed_python(tree)
    expected = build_workspace_environment(tree.wrapper)
    assert expected["UV_CACHE_DIR"].endswith("/.shared/uv-cache")
    env = _hostile_client_env()
    discovery = _managed_discovery_file(tree)
    if discovery.exists():
        discovery.unlink()
    wm_pid: int | None = None
    starter: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            [str(python), "-m", "finecode", "version", "--shared-server"],
            cwd=str(tree.source),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            _, _ = proc.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            kill_group(proc)
            raise AssertionError("shared version did not exit") from None
        assert proc.returncode == 0, "shared version failed"
        assert wait_for_file(discovery, timeout=60), "shared WM did not appear"
        port = int(discovery.read_text(encoding="utf-8").strip())
        assert wait_for_port("127.0.0.1", port, timeout=30)
        wm_pid = _wait_wm_pid(port)
        wm_environ = _read_environ(wm_pid)
        _assert_is_defined_environment(wm_environ, expected)
        er_pid = _add_dir_and_wait_er(psutil.Process(wm_pid), tree.source, port)
        er_environ = _read_environ(er_pid)
        _assert_is_defined_environment(er_environ, expected)
    finally:
        if wm_pid is not None:
            _kill_pid(wm_pid)
        if discovery.exists():
            with contextlib.suppress(OSError):
                discovery.unlink()
    dedicated_port_file = tmp_path / "dedicated.port"
    snippet = (
        "from pathlib import Path;"
        "from finecode.wm_server import wm_lifecycle;"
        f"pf=Path({str(dedicated_port_file)!r});"
        f"wm_lifecycle.start_own_server(Path({str(tree.source)!r}),port_file=pf);"
        "import time;time.sleep(60)"
    )
    starter = subprocess.Popen(
        [str(python), "-c", snippet],
        cwd=str(tree.source),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        assert wait_for_file(dedicated_port_file, timeout=60), "dedicated WM did not appear"
        port = int(dedicated_port_file.read_text(encoding="utf-8").strip())
        assert wait_for_port("127.0.0.1", port, timeout=30)
        dedicated_pid = _wait_wm_pid(port)
        wm_environ = _read_environ(dedicated_pid)
        _assert_is_defined_environment(wm_environ, expected)
    finally:
        if starter is not None:
            kill_group(starter)


def test_mcp_shared_and_dedicated_paths(tmp_path: Path) -> None:
    """MCP shared and dedicated starts run with the defined environment.

    A sandboxed launcher remaps HOME; the WM and its runners must still
    resolve the workspace home instead of the client's one.
    """
    tree = make_managed_tree(tmp_path)
    _write_project_with_er(tree)
    python = managed_python(tree)
    expected = build_workspace_environment(tree.wrapper)
    env = _hostile_client_env()
    env["HOME"] = str(tmp_path / "sandbox-home")
    (tmp_path / "sandbox-home").mkdir(parents=True, exist_ok=True)
    discovery = _managed_discovery_file(tree)
    if discovery.exists():
        discovery.unlink()
    dedicated_port_file = tmp_path / "mcp-dedicated.port"
    wm_pid: int | None = None
    starter: subprocess.Popen[str] | None = None
    try:
        snippet = (
            "from pathlib import Path;"
            "from finecode.mcp_server.core import prepare_wm;"
            f"port=prepare_wm(Path({str(tree.source)!r}),None);"
            "import time;print(port,flush=True);time.sleep(60)"
        )
        starter = subprocess.Popen(
            [str(python), "-c", snippet],
            cwd=str(tree.source),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
            bufsize=1,
        )
        assert starter.stdout is not None
        line = starter.stdout.readline().strip()
        assert line.isdigit(), f"MCP shared prepare did not print a port: {line!r}"
        port = int(line)
        assert wait_for_port("127.0.0.1", port, timeout=30)
        wm_pid = _wait_wm_pid(port)
        wm_environ = _read_environ(wm_pid)
        _assert_is_defined_environment(wm_environ, expected)
        er_pid = _add_dir_and_wait_er(psutil.Process(wm_pid), tree.source, port)
        er_environ = _read_environ(er_pid)
        _assert_is_defined_environment(er_environ, expected)
    finally:
        if starter is not None:
            kill_group(starter)
        if wm_pid is not None:
            _kill_pid(wm_pid)
        if discovery.exists():
            with contextlib.suppress(OSError):
                discovery.unlink()
    starter2: subprocess.Popen[str] | None = None
    try:
        snippet = (
            "from pathlib import Path;"
            "from finecode.mcp_server.core import prepare_wm;"
            f"port=prepare_wm(Path({str(tree.source)!r}),Path({str(dedicated_port_file)!r}));"
            "import time;time.sleep(60)"
        )
        starter2 = subprocess.Popen(
            [str(python), "-c", snippet],
            cwd=str(tree.source),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        assert wait_for_file(dedicated_port_file, timeout=60), "MCP dedicated WM did not appear"
        port = int(dedicated_port_file.read_text(encoding="utf-8").strip())
        assert wait_for_port("127.0.0.1", port, timeout=30)
        dedicated_pid = _wait_wm_pid(port)
        wm_environ = _read_environ(dedicated_pid)
        _assert_is_defined_environment(wm_environ, expected)
    finally:
        if starter2 is not None:
            kill_group(starter2)


def test_vscode_like_forwarded_credentials_absent(tmp_path: Path) -> None:
    """Forwarded agent credentials never reach the WM or its runners.

    An editor forwards SSH and Git helpers into the LSP process; starting
    the WM from there must drop them instead of passing them through.
    """
    tree = make_managed_tree(tmp_path)
    _write_project_with_er(tree)
    python = managed_python(tree)
    expected = build_workspace_environment(tree.wrapper)
    env = _hostile_client_env()
    env["VSCODE_GIT_ASKPASS_MAIN"] = "/tmp/vscode-askpass.sh"
    env["VSCODE_GIT_ASKPASS_NODE"] = "/tmp/vscode-node"
    discovery = _managed_discovery_file(tree)
    if discovery.exists():
        discovery.unlink()
    starter: subprocess.Popen[str] | None = None
    wm_pid: int | None = None
    try:
        snippet = (
            "from pathlib import Path;"
            "from finecode.wm_server import wm_lifecycle;"
            f"wm_lifecycle.ensure_running(Path({str(tree.source)!r}));"
            "import time;time.sleep(60)"
        )
        starter = subprocess.Popen(
            [str(python), "-c", snippet],
            cwd=str(tree.source),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        assert wait_for_file(discovery, timeout=60), "LSP-path WM did not appear"
        port = int(discovery.read_text(encoding="utf-8").strip())
        assert wait_for_port("127.0.0.1", port, timeout=30)
        wm_pid = _wait_wm_pid(port)
        wm_environ = _read_environ(wm_pid)
        _assert_is_defined_environment(wm_environ, expected)
        assert "VSCODE_GIT_ASKPASS_MAIN" not in wm_environ
        er_pid = _add_dir_and_wait_er(psutil.Process(wm_pid), tree.source, port)
        er_environ = _read_environ(er_pid)
        _assert_is_defined_environment(er_environ, expected)
        assert "VSCODE_GIT_ASKPASS_MAIN" not in er_environ
    finally:
        if starter is not None:
            kill_group(starter)
        if wm_pid is not None:
            _kill_pid(wm_pid)
        if discovery.exists():
            with contextlib.suppress(OSError):
                discovery.unlink()


def test_each_client_reports_build_failure(tmp_path: Path) -> None:
    """Every client reports a broken workspace instead of serving it.

    Without the workspace home no client may leave a server behind; each
    names the missing variable so the operator knows what to fix.
    """
    import contextlib as _contextlib

    tree = make_managed_tree(tmp_path)
    _write_project_with_er(tree)
    python = managed_python(tree)
    shutil.rmtree(tree.wrapper / "home")
    env = _hostile_client_env()
    discovery = _managed_discovery_file(tree)
    if discovery.exists():
        discovery.unlink()
    cli = subprocess.Popen(
        [str(python), "-m", "finecode", "version", "--shared-server"],
        cwd=str(tree.source),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        try:
            out, err = cli.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            kill_group(cli)
            raise AssertionError("CLI did not exit on missing home") from None
        assert cli.returncode == 1, f"CLI exit {cli.returncode}: {out}{err}"
        assert "workspace-environment: HOME" in err
    finally:
        kill_group(cli)
    detached = subprocess.Popen(
        [str(python), "-m", "finecode", "start-wm-server", "--detach"],
        cwd=str(tree.source),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        try:
            _, err = detached.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            kill_group(detached)
            raise AssertionError("detach did not exit on missing home") from None
        assert detached.returncode == 1, f"detach exit {detached.returncode}: {err}"
        assert "workspace-environment: HOME" in err
    finally:
        kill_group(detached)
    mcp_proc = subprocess.Popen(
        [str(python), "-m", "finecode", "start-mcp", "--workdir", str(tree.source)],
        cwd=str(tree.source),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        try:
            _, err = mcp_proc.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            kill_group(mcp_proc)
            raise AssertionError("start-mcp did not exit on missing home") from None
        assert mcp_proc.returncode == 1, f"mcp exit {mcp_proc.returncode}: {err}"
        assert "workspace-environment: HOME" in err
    finally:
        kill_group(mcp_proc)
    assert not discovery.exists() or not discovery.read_text(encoding="utf-8").strip(), "no WM may be left behind"
