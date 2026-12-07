"""Requirement tests: JsonRpcClient.server_process_gone tracks spawn settlement.

REQUIREMENT: when a runner start is abandoned before its exit watcher exists,
the WM must tell "the spawn can still produce a process" apart from "no process
is coming". Restarting while a late spawn is still in flight would orphan a
server; never restarting a settled-without-pid start would wedge the
environment on FAILED forever.
"""

from __future__ import annotations

import asyncio
import collections.abc
import concurrent.futures
import sys
import threading
import time
from pathlib import Path

import pytest

from finecode_jsonrpc import _io_thread, _spawn
from finecode_jsonrpc import client as jc


def _make_client() -> jc.JsonRpcClient:
    return jc.JsonRpcClient(message_types={}, readable_id="gone-test")


def _wait_for(pred: collections.abc.Callable[[], bool], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() >= deadline:
            raise AssertionError("condition not met within timeout")
        time.sleep(0.05)


async def _wait_until(
    pred: collections.abc.Callable[[], bool], timeout: float = 10.0
) -> None:
    await asyncio.to_thread(_wait_for, pred, timeout)


def test_fresh_client_without_start_reports_gone() -> None:
    """A client that never spawned has no process to wait for, so the
    environment is immediately restartable instead of wedged on FAILED."""
    assert _make_client().server_process_gone is True


async def test_spawn_in_flight_reports_not_gone_until_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While the spawn can still record a pid, a restart must wait — otherwise
    the late spawn's process would be orphaned with no watcher."""
    io_thread = _io_thread.AsyncIOThread()
    io_thread.start()
    client = _make_client()
    entered = threading.Event()
    gate: concurrent.futures.Future[None] = concurrent.futures.Future()

    async def _blocked(**_kwargs: object) -> tuple[None, None, None, int]:
        entered.set()
        await asyncio.wrap_future(gate)
        return (None, None, None, 4242)

    monkeypatch.setattr(jc, "start_server", _blocked)
    try:
        task = asyncio.create_task(
            client.start(
                server_cmd=["fake-server"],
                working_dir_path=Path.cwd(),
                io_thread=io_thread,
                debug_port_future=None,
                connect=False,
            )
        )
        await _wait_until(entered.is_set, timeout=5.0)
        assert not client.server_process_gone
        gate.set_result(None)
        await asyncio.wait_for(task, timeout=5.0)
        assert client.pid == 4242
        assert not client.server_process_gone
        client.server_process_stopped.set()
        assert client.server_process_gone
    finally:
        io_thread.stop(timeout=5.0)


async def test_failed_spawn_reports_gone_with_no_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A spawn that settled without a pid can never produce a process, so the
    environment must not wait for one that will never arrive."""
    io_thread = _io_thread.AsyncIOThread()
    io_thread.start()
    client = _make_client()

    async def _boom(**_kwargs: object) -> None:
        raise RuntimeError("spawn failed")

    monkeypatch.setattr(jc, "start_server", _boom)
    try:
        with pytest.raises(RuntimeError, match="spawn failed"):
            await client.start(
                server_cmd=["fake-server"],
                working_dir_path=Path.cwd(),
                io_thread=io_thread,
                debug_port_future=None,
                connect=False,
            )
        assert client.pid is None
        assert client.server_process_gone
    finally:
        io_thread.stop(timeout=5.0)


async def test_cancelled_spawn_kills_late_process_and_reports_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancel during the spawn flight must not leak the late process: the
    kill latch fires once the pid lands, and only the process exit flips the
    signal — a restart before that would race the late spawn."""
    io_thread = _io_thread.AsyncIOThread()
    io_thread.start()
    client = _make_client()
    entered = threading.Event()
    gate: concurrent.futures.Future[None] = concurrent.futures.Future()
    killed: list[int] = []

    async def _blocked(**_kwargs: object) -> tuple[None, None, None, int]:
        entered.set()
        await asyncio.wrap_future(gate)
        return (None, None, None, 4242)

    def _record_kill(pid: int, _readable_id: str, **_kwargs: object) -> None:
        killed.append(pid)

    monkeypatch.setattr(jc, "start_server", _blocked)
    monkeypatch.setattr(jc, "force_kill_process_group", _record_kill)
    try:
        task = asyncio.create_task(
            client.start(
                server_cmd=["fake-server"],
                working_dir_path=Path.cwd(),
                io_thread=io_thread,
                debug_port_future=None,
                connect=False,
            )
        )
        await _wait_until(entered.is_set, timeout=5.0)
        _ = task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not client.server_process_gone
        client.force_kill()
        assert not client.server_process_gone
        gate.set_result(None)
        await _wait_until(lambda: client.pid == 4242, timeout=5.0)
        assert killed == [4242]
        assert not client.server_process_gone
        client.server_process_stopped.set()
        assert client.server_process_gone
    finally:
        io_thread.stop(timeout=5.0)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only kill path")
async def test_cancelled_real_spawn_before_port_reports_gone_after_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real process cancelled before its port handshake must still be reaped:
    the kill reaches it even though no stop handler was ever installed, and the
    environment flips to restartable only once the process is actually gone."""
    io_thread = _io_thread.AsyncIOThread()
    io_thread.start()
    client = _make_client()
    entered = threading.Event()
    gate: concurrent.futures.Future[None] = concurrent.futures.Future()
    real_spawn = _spawn.spawn_process

    async def _gated(
        cmd: _spawn.SpawnCommand,
        *,
        stdin_pipe: bool,
        cwd: Path | None,
        env: dict[str, str] | None,
        limit: int | None,
    ) -> asyncio.subprocess.Process:
        entered.set()
        await asyncio.wrap_future(gate)
        return await real_spawn(
            cmd, stdin_pipe=stdin_pipe, cwd=cwd, env=env, limit=limit
        )

    monkeypatch.setattr(_spawn, "spawn_process", _gated)
    try:
        task = asyncio.create_task(
            client.start(
                server_cmd=[sys.executable, "-c", "import time; time.sleep(300)"],
                working_dir_path=Path.cwd(),
                io_thread=io_thread,
                debug_port_future=None,
                connect=True,
            )
        )
        await _wait_until(entered.is_set, timeout=5.0)
        _ = task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client._async_tasks == []
        client.force_kill()
        gate.set_result(None)
        await _wait_until(lambda: client.pid is not None, timeout=5.0)
        await _wait_until(lambda: client.server_process_stopped.is_set(), timeout=10.0)
        assert client.server_process_gone is True
    finally:
        if not gate.done():
            gate.set_result(None)
        io_thread.stop(timeout=5.0)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only kill path")
async def test_started_real_server_reports_gone_after_kill() -> None:
    """A spawned server with no port handshake yet still holds a live process;
    the kill must reap it and flip the signal, or the env stays unrestartable."""
    io_thread = _io_thread.AsyncIOThread()
    io_thread.start()
    client = _make_client()
    debug_port: concurrent.futures.Future[int] = concurrent.futures.Future()
    try:
        await client.start(
            server_cmd=[sys.executable, "-c", "import time; time.sleep(300)"],
            working_dir_path=Path.cwd(),
            io_thread=io_thread,
            debug_port_future=debug_port,
            connect=False,
        )
        assert client.pid is not None
        assert not client.server_process_gone
        client.force_kill()
        await _wait_until(lambda: client.server_process_stopped.is_set(), timeout=10.0)
        assert client.server_process_gone
    finally:
        _ = debug_port.cancel()
        io_thread.stop(timeout=5.0)
