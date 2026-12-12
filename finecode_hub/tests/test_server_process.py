"""The resident server as a real process (Task 1.9, part 2)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import socket
import stat
import sys
import tempfile
import typing
from pathlib import Path

import psutil
import pytest
from finecode_jsonrpc import JsonRpcError, connect_unix

from finecode_hub.errors import ReasonName
from finecode_hub.paths import HubPaths, InstallIdentity
from finecode_hub.records import RecordLoaded, read_record

SERVE_TEST_OPS = Path(__file__).resolve().parent / "support" / "serve_test_ops.py"


_SHORT_ROOTS: list[Path] = []


@pytest.fixture(autouse=True)
def _cleanup_short_dirs() -> typing.Iterator[None]:
    yield
    for base in _SHORT_ROOTS:
        shutil.rmtree(base, ignore_errors=True)
    _SHORT_ROOTS.clear()


def _short_state_dir(name: str) -> Path:
    base = Path(tempfile.mkdtemp(prefix="hubt-"))
    _SHORT_ROOTS.append(base)
    return base / name


def _paths_at(state_dir: Path) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity.of_prefix(state_dir),
    )


def _write_registry(paths: HubPaths) -> None:
    paths.shared_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(paths.shared_dir, 0o700)
    os.chmod(paths.state_dir, 0o700)
    _ = paths.registry_path.write_text(
        json.dumps(
            {
                "format": 1,
                "installs": {
                    paths.install.id: {
                        "prefix": str(paths.install.prefix),
                        "command": str(paths.command),
                        "socket": str(paths.socket_path),
                        "release": "0.0.1",
                    }
                },
                "products": {
                    "p": {
                        "owner": paths.install.id,
                        "supported_hub_versions": ">=0.0.1",
                    }
                },
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def _serve_command(
    paths: HubPaths,
    release: str,
    extra_args: list[str] | None = None,
) -> list[str]:
    command = [
        sys.executable,
        str(SERVE_TEST_OPS),
        "--state-dir",
        str(paths.state_dir),
        "--install-prefix",
        str(paths.install.prefix),
        "--release",
        release,
    ]
    if extra_args:
        command.extend(extra_args)
    return command


def _serve_env() -> dict[str, str]:
    env = dict(os.environ)
    root = Path(__file__).resolve().parents[2]
    extra = [
        str(root / "finecode_hub" / "src"),
        str(root / "finecode_jsonrpc" / "src"),
    ]
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join([*extra, existing] if existing else extra)
    return env


async def _wait_serving(paths: HubPaths) -> None:
    for _ in range(500):
        try:
            reader, writer = await asyncio.open_unix_connection(str(paths.socket_path))
        except (FileNotFoundError, ConnectionRefusedError, OSError):
            await asyncio.sleep(0.01)
            continue
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        return
    raise AssertionError("server did not start serving")


async def _wait_gone(paths: HubPaths) -> None:
    for _ in range(500):
        if not paths.socket_path.exists():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("socket file did not go away")


async def _wait_exit(child: asyncio.subprocess.Process, code: int = 0) -> None:
    for _ in range(500):
        if child.returncode is not None:
            break
        await asyncio.sleep(0.01)
    assert child.returncode == code, child.returncode


async def _handshake(client: typing.Any) -> dict[str, typing.Any]:
    return typing.cast(
        dict[str, typing.Any],
        await client.request(
            "hub/handshake",
            {
                "apiVersion": {"major": 1, "minor": 0},
                "client": "test",
                "clientRelease": "test-0",
            },
            timeout=10.0,
        ),
    )


async def test_replace_refused_while_running_then_disconnects_watchers() -> None:
    paths = _paths_at(_short_state_dir("state"))
    child = await asyncio.create_subprocess_exec(
        *_serve_command(paths, "0.0.1"),
        env=_serve_env(),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await _wait_serving(paths)
        api = await connect_unix(paths.socket_path, timeout=10.0)
        try:
            hello = await _handshake(api)
            assert hello["release"] == "0.0.1"
            running = await api.request(
                "hub/call",
                {
                    "operation": "wait",
                    "target": {"product": "p", "workspace": "w"},
                    "params": {"seconds": 3},
                    "subscribe": False,
                },
                timeout=10.0,
            )
            assert running["kind"] == "started"
            watcher = await connect_unix(paths.socket_path, timeout=10.0)
            try:
                await _handshake(watcher)
                watcher_gone: list[dict[str, typing.Any]] = []

                async def _on_disconnected(params: typing.Any) -> None:
                    watcher_gone.append(params)

                watcher.on_notification("hub/disconnected", _on_disconnected)
                try:
                    await api.request("hub/replace", {"release": "0.0.2"}, timeout=10.0)
                except JsonRpcError as exc:
                    assert exc.code == -32001
                    assert exc.data["reason"] == ReasonName.OPERATION_RUNNING.value
                    assert exc.data["concerns"]["operation"] == "wait"
                    assert exc.data["concerns"]["serverRelease"] == "0.0.1"
                    assert exc.data["concerns"]["clientRelease"] == "0.0.2"
                else:
                    raise AssertionError("expected operation-running")
                finished: list[dict[str, typing.Any]] = []

                async def _on_finished(params: typing.Any) -> None:
                    finished.append(params)

                watcher.on_notification("hub/finished", _on_finished)
                subscribed = await watcher.request(
                    "hub/subscribe",
                    {"operationId": running["operationId"]},
                    timeout=10.0,
                )
                assert subscribed["operationId"] == running["operationId"]
                for _ in range(1000):
                    if finished:
                        break
                    await asyncio.sleep(0.01)
                assert finished and finished[0]["outcome"]["status"] == "done"
                replaced = await api.request(
                    "hub/replace", {"release": "0.0.2"}, timeout=10.0
                )
                assert replaced == {}
                for _ in range(500):
                    if watcher_gone:
                        break
                    await asyncio.sleep(0.01)
                assert watcher_gone == [{"reason": "server-replaced"}]
                await _wait_gone(paths)
                await _wait_exit(child)
            finally:
                await watcher.close()
        finally:
            await api.close()
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


async def test_two_concurrent_starts_leave_one_server() -> None:
    paths = _paths_at(_short_state_dir("state"))
    first = await asyncio.create_subprocess_exec(
        *_serve_command(paths, "0.0.1"),
        env=_serve_env(),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    second = await asyncio.create_subprocess_exec(
        *_serve_command(paths, "0.0.1"),
        env=_serve_env(),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await _wait_serving(paths)
        exited = None
        for _ in range(500):
            done = [child for child in (first, second) if child.returncode is not None]
            if done:
                exited = done
                break
            await asyncio.sleep(0.01)
        assert exited is not None and len(exited) == 1
        assert exited[0].returncode == 0
        survivor = second if first.returncode == 0 else first
        assert survivor.returncode is None
        api = await connect_unix(paths.socket_path, timeout=10.0)
        try:
            hello = await _handshake(api)
            assert hello["release"] == "0.0.1"
        finally:
            await api.close()
    finally:
        for child in (first, second):
            if child.returncode is None:
                child.kill()
        for child in (first, second):
            await child.wait()


async def test_killed_server_leaves_interrupted_ops_and_stale_socket_not_live() -> None:
    paths = _paths_at(_short_state_dir("state"))
    _write_registry(paths)
    child = await asyncio.create_subprocess_exec(
        *_serve_command(paths, "0.0.1"),
        env=_serve_env(),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await _wait_serving(paths)
        api = await connect_unix(paths.socket_path, timeout=10.0)
        try:
            await _handshake(api)
            first = await api.request(
                "hub/call",
                {
                    "operation": "wait",
                    "target": {"product": "p", "workspace": "w1"},
                    "params": {"seconds": 60},
                    "subscribe": False,
                },
                timeout=10.0,
            )
            second = await api.request(
                "hub/call",
                {
                    "operation": "wait",
                    "target": {"product": "p", "workspace": "w2"},
                    "params": {"seconds": 60},
                    "subscribe": False,
                },
                timeout=10.0,
            )
            assert first["kind"] == "started"
            assert second["kind"] == "started"
        finally:
            await api.close()
        child.send_signal(signal.SIGKILL)
        await child.wait()
        assert paths.socket_path.exists()
        with pytest.raises((ConnectionRefusedError, FileNotFoundError, OSError)):
            await asyncio.open_unix_connection(str(paths.socket_path))
        revived = await asyncio.create_subprocess_exec(
            *_serve_command(paths, "0.0.1"),
            env=_serve_env(),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await _wait_serving(paths)
            api = await connect_unix(paths.socket_path, timeout=10.0)
            try:
                await _handshake(api)
                overview = await api.request(
                    "hub/call",
                    {
                        "operation": "status",
                        "target": {"product": None, "workspace": None},
                        "params": {},
                        "subscribe": False,
                    },
                    timeout=10.0,
                )
                assert overview["kind"] == "answered"
                shown = {
                    entry["operationId"]: entry
                    for entry in overview["result"]["operations"]
                }
                assert set(shown) == {
                    first["operationId"],
                    second["operationId"],
                }
                assert {entry["status"] for entry in shown.values()} == {"interrupted"}
                late: list[dict[str, typing.Any]] = []

                async def _on_late(params: typing.Any) -> None:
                    late.append(params)

                api.on_notification("hub/progress", _on_late)
                api.on_notification("hub/finished", _on_late)
                subscribed = await api.request(
                    "hub/subscribe",
                    {"operationId": first["operationId"]},
                    timeout=10.0,
                )
                assert subscribed["status"] == "interrupted"
                await asyncio.sleep(2.0)
                assert late == []
                cleared = await api.request(
                    "hub/call",
                    {
                        "operation": "clear",
                        "target": {"product": "p", "workspace": "w1"},
                        "params": {},
                        "subscribe": False,
                    },
                    timeout=10.0,
                )
                assert cleared["kind"] == "started"
            finally:
                await api.close()
        finally:
            revived.terminate()
            await revived.wait()
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


async def test_idle_exit_after_grace_and_lifetime_condition_holds_it() -> None:
    paths = _paths_at(_short_state_dir("state"))
    child = await asyncio.create_subprocess_exec(
        *_serve_command(paths, "0.0.1", ["--idle-grace-s", "0.5"]),
        env=_serve_env(),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await _wait_exit(child)

    hold = _short_state_dir("hold-root") / "hold"
    hold.parent.mkdir(parents=True, exist_ok=True)
    hold.write_text("stay")
    held = await asyncio.create_subprocess_exec(
        *_serve_command(
            paths, "0.0.1", ["--idle-grace-s", "0.5", "--hold-path", str(hold)]
        ),
        env=_serve_env(),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.sleep(3.0)
        assert held.returncode is None
        hold.unlink()
        await _wait_exit(held)
    finally:
        if held.returncode is None:
            held.kill()
            await held.wait()


async def test_server_listens_on_unix_socket_only() -> None:
    paths = _paths_at(_short_state_dir("state"))
    child = await asyncio.create_subprocess_exec(
        *_serve_command(paths, "0.0.1"),
        env=_serve_env(),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await _wait_serving(paths)
        assert child.pid is not None
        process = psutil.Process(child.pid)
        unix_listeners = 0
        for connection in process.net_connections(kind="all"):
            assert connection.family not in (socket.AF_INET, socket.AF_INET6), (
                connection
            )
            if connection.family == socket.AF_UNIX and connection.laddr == str(
                paths.socket_path
            ):
                unix_listeners += 1
        assert unix_listeners >= 1
        assert stat.S_IMODE(os.stat(paths.socket_path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(paths.state_dir).st_mode) == 0o700
    finally:
        child.terminate()
        await child.wait()


async def test_config_refusal_written_as_start_failure() -> None:
    paths = _paths_at(_short_state_dir("state"))
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(paths.state_dir, 0o700)
    paths.config_path.write_text("[operations]\n", encoding="utf-8")
    child = await asyncio.create_subprocess_exec(
        *_serve_command(paths, "0.0.1"),
        env=_serve_env(),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await _wait_exit(child, code=2)
    assert child.returncode == 2
    assert not paths.socket_path.exists()
    loaded = read_record(paths.start_failure_path)
    assert isinstance(loaded, RecordLoaded)
    refusal = loaded.data.get("refusal", {})
    assert refusal.get("reason") == "config-unsupported"
    assert refusal.get("concerns", {}).get("key") == "operations"
    assert refusal.get("concerns", {}).get("path") == str(paths.config_path)
