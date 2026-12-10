"""B1: release stops force-kill a lingering runner."""

from __future__ import annotations

import asyncio
import pathlib
import threading

from finecode.wm_server import context
from finecode.wm_server.runner import runner_client, runner_manager
from finecode.wm_server.testing import FakeErClient


def _ctx() -> context.WorkspaceContext:
    return context.WorkspaceContext(ws_dirs_paths=[pathlib.Path("/tmp")])


def _runner(ignore_exit: bool = False) -> runner_client.ExtensionRunnerInfo:
    client = FakeErClient(readable_id="r")

    async def _shutdown(*a, **k):
        return None

    async def _exit(*a, **k):
        client.sent_requests.append(("exit", None))

    import finecode.wm_server.runner._internal_client_api as _api

    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=pathlib.Path("/tmp"),
        env_name="e",
        status=runner_client.RunnerStatus.RUNNING,
        client=client,
    )
    runner.initialized_event.set()
    return runner


def test_release_stop_force_kills_after_timeout(monkeypatch):
    """A release stop kills a runner that ignores `exit`."""
    monkeypatch.setattr(runner_manager, "_STOP_TIMEOUT_SEC", 0.05)
    ws = _ctx()
    client = FakeErClient()
    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=pathlib.Path("/tmp"),
        env_name="e",
        status=runner_client.RunnerStatus.RUNNING,
        client=client,
    )
    runner.initialized_event.set()

    import finecode.wm_server.runner._internal_client_api as _api

    async def _shutdown(*a, **k):
        return None

    async def _exit(*a, **k):
        client.sent_requests.append(("exit", None))

    monkeypatch.setattr(_api, "shutdown", _shutdown)
    monkeypatch.setattr(_api, "exit", _exit)
    # Never set server_process_stopped: the wait times out.
    asyncio.run(
        runner_manager.stop_extension_runner(runner, ws, force_kill_after_timeout=True)
    )
    assert client.force_kill_called


def test_default_stop_only_warns(monkeypatch):
    """The default stop keeps the warning-only behaviour."""
    monkeypatch.setattr(runner_manager, "_STOP_TIMEOUT_SEC", 0.05)
    ws = _ctx()
    client = FakeErClient()
    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=pathlib.Path("/tmp"),
        env_name="e",
        status=runner_client.RunnerStatus.RUNNING,
        client=client,
    )
    runner.initialized_event.set()
    import finecode.wm_server.runner._internal_client_api as _api

    async def _shutdown(*a, **k):
        return None

    async def _exit(*a, **k):
        client.sent_requests.append(("exit", None))

    monkeypatch.setattr(_api, "shutdown", _shutdown)
    monkeypatch.setattr(_api, "exit", _exit)
    asyncio.run(runner_manager.stop_extension_runner(runner, ws))
    assert not client.force_kill_called
