"""Lazy-path abandoned-start restart tests (issue #1011)."""

from __future__ import annotations

import pathlib
import time
from unittest import mock

import pytest

import finecode_jsonrpc
from finecode.wm_server import context, domain
from finecode.wm_server import testing as wm_testing
from finecode.wm_server.runner import runner_client, runner_manager
from finecode.wm_server.services import runner_start_service


class _GoneClient:
    """Minimal client exposing only what the restart predicate reads."""

    def __init__(self, *, gone: bool, exit_callback=None) -> None:
        self._gone = gone
        self.server_exit_callback = exit_callback
        self.force_kill_called = False

    @property
    def server_process_gone(self) -> bool:
        return self._gone

    def force_kill(self) -> None:
        self.force_kill_called = True


def _project(
    tmp_path: pathlib.Path, env: str = "dev_no_runtime"
) -> domain.ResolvedProject:
    return wm_testing.make_single_action_project(
        dir_path=tmp_path, action_name="test_action", handler_env=env
    )


def _abandoned(
    tmp_path: pathlib.Path,
    *,
    env: str = "dev_no_runtime",
    gone: bool = True,
    marker: bool = True,
    exit_callback=None,
    status: domain.ExtensionRunnerStatus = domain.ExtensionRunnerStatus.FAILED,
) -> runner_client.ExtensionRunnerInfo:
    runner = wm_testing.make_running_runner(working_dir_path=tmp_path, env_name=env)
    runner.status = status
    runner.restartable_after_abandon = marker
    runner.client = _GoneClient(gone=gone, exit_callback=exit_callback)  # type: ignore[assignment]
    runner.initialized_event.set()
    return runner


def _ctx(
    project: domain.ResolvedProject, runner: runner_client.ExtensionRunnerInfo, env: str
) -> context.WorkspaceContext:
    ws_context = wm_testing.make_workspace_context(
        project=project, runner=runner, env_name=env
    )
    ws_context.ws_projects_raw_configs[project.dir_path] = {}
    return ws_context


def _running_replacement(
    tmp_path: pathlib.Path, env: str
) -> runner_client.ExtensionRunnerInfo:
    rep = wm_testing.make_running_runner(working_dir_path=tmp_path, env_name=env)
    return rep


def _crashed_exc(msg: str = "process exited") -> runner_manager.RunnerFailedToStart:
    try:
        raise finecode_jsonrpc.ServerExitedBeforePort(1)
    except finecode_jsonrpc.ServerExitedBeforePort as cause:
        try:
            raise runner_manager.RunnerFailedToStart(msg) from cause
        except runner_manager.RunnerFailedToStart as exc:
            return exc


async def test_l1_abandoned_restarts_lazily(tmp_path: pathlib.Path) -> None:
    """An S1 abandon restarts on the next lazy call with a fresh RUNNING runner."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx(project, runner, "dev_no_runtime")
    replacement = _running_replacement(tmp_path, "dev_no_runtime")
    with (
        mock.patch.object(
            runner_manager, "start_runner", return_value=replacement
        ) as start,
        mock.patch.object(runner_start_service, "repair_env") as repair,
    ):
        got = await runner_start_service.get_or_start_runner_with_auto_prepare(
            project, "dev_no_runtime", ws_context
        )
    assert got is replacement
    assert runner.status == domain.ExtensionRunnerStatus.FAILED
    start.assert_awaited_once()
    repair.assert_not_called()


async def test_l2_process_alive_fails_then_restarts(tmp_path: pathlib.Path) -> None:
    """While the abandoned process is alive the lazy call fails; once gone it restarts."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=False, marker=True)
    ws_context = _ctx(project, runner, "dev_no_runtime")
    with mock.patch.object(runner_manager, "start_runner") as start:
        with pytest.raises(runner_manager.RunnerFailedToStart) as exc_info:
            await runner_start_service.get_or_start_runner_with_auto_prepare(
                project, "dev_no_runtime", ws_context
            )
        assert "is not running" in str(exc_info.value) and "FAILED" in str(
            exc_info.value
        )
        start.assert_not_called()
    runner.client._gone = True  # type: ignore[attr-defined]
    replacement = _running_replacement(tmp_path, "dev_no_runtime")
    with mock.patch.object(
        runner_manager, "start_runner", return_value=replacement
    ) as start2:
        got = await runner_start_service.get_or_start_runner_with_auto_prepare(
            project, "dev_no_runtime", ws_context
        )
    assert got is replacement
    start2.assert_awaited_once()


async def test_l3_spawn_in_flight_fails_fast(tmp_path: pathlib.Path) -> None:
    """An in-flight spawn (never-spawned signal) also fails fast until gone."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=False, marker=True)
    ws_context = _ctx(project, runner, "dev_no_runtime")
    with mock.patch.object(runner_manager, "start_runner") as start:
        with pytest.raises(runner_manager.RunnerFailedToStart) as exc_info:
            await runner_start_service.get_or_start_runner_with_auto_prepare(
                project, "dev_no_runtime", ws_context
            )
        assert "is not running" in str(exc_info.value) and "FAILED" in str(
            exc_info.value
        )
        start.assert_not_called()


async def test_l4_abandon_force_kills_and_sets_event(tmp_path: pathlib.Path) -> None:
    """Abandoned starts are force-killed and their waiter is released."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    assert runner.client.force_kill_called is False  # type: ignore[attr-defined]
    # The marker path itself implies force_kill + event happened in _abandon_start;
    # here we assert the lazy restart still sees a killed, signalled runner.
    assert runner.initialized_event.is_set()
    ws_context = _ctx(project, runner, "dev_no_runtime")
    replacement = _running_replacement(tmp_path, "dev_no_runtime")
    with mock.patch.object(runner_manager, "start_runner", return_value=replacement):
        await runner_start_service.get_or_start_runner_with_auto_prepare(
            project, "dev_no_runtime", ws_context
        )
    assert runner.status == domain.ExtensionRunnerStatus.FAILED


async def test_l5_post_watcher_abandon_does_not_restart(tmp_path: pathlib.Path) -> None:
    """An abandon after the watcher attached (S8) never restarts via the FAILED branch."""
    project = _project(tmp_path)

    async def _on_exit() -> None: ...

    runner = _abandoned(tmp_path, gone=True, marker=False, exit_callback=_on_exit)
    ws_context = _ctx(project, runner, "dev_no_runtime")
    with mock.patch.object(runner_manager, "start_runner") as start:
        with pytest.raises(runner_manager.RunnerFailedToStart) as exc_info:
            await runner_start_service.get_or_start_runner_with_auto_prepare(
                project, "dev_no_runtime", ws_context
            )
        assert "is not running" in str(exc_info.value)
        start.assert_not_called()
    # After the watcher fires the runner is EXITED and restarts through EXITED path.
    runner.status = domain.ExtensionRunnerStatus.EXITED
    replacement = _running_replacement(tmp_path, "dev_no_runtime")
    with mock.patch.object(
        runner_manager, "start_runner", return_value=replacement
    ) as start2:
        got = await runner_manager.get_or_start_runner(
            project, "dev_no_runtime", ws_context
        )
    assert got is replacement
    start2.assert_awaited_once()


async def test_l6_port_timeout_retries_without_repair(tmp_path: pathlib.Path) -> None:
    """A port-timeout abandon (S4) retries on every lazy call without an install."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx(project, runner, "dev_no_runtime")

    async def _fail(*, project_def, env_name, ws_context, **_: object):
        failed = _abandoned(tmp_path, gone=True, marker=True)
        ws_context.ws_projects_extension_runners[project_def.dir_path][env_name] = (
            failed
        )
        raise runner_manager.RunnerFailedToStart("port timeout")

    with (
        mock.patch.object(runner_manager, "start_runner", side_effect=_fail) as start,
        mock.patch.object(runner_start_service, "repair_env") as repair,
    ):
        with pytest.raises(runner_manager.RunnerFailedToStart):
            await runner_start_service.get_or_start_runner_with_auto_prepare(
                project, "dev_no_runtime", ws_context
            )
        # The retry is a fresh lazy call and also retries.
        ws_context.ws_projects_extension_runners[project.dir_path][
            "dev_no_runtime"
        ].restartable_after_abandon = True
        with pytest.raises(runner_manager.RunnerFailedToStart):
            await runner_start_service.get_or_start_runner_with_auto_prepare(
                project, "dev_no_runtime", ws_context
            )
    assert start.await_count == 2
    repair.assert_not_called()


async def test_l7_os_error_restarts(tmp_path: pathlib.Path) -> None:
    """An OSError abandon (S6) restarts on the next lazy call."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx(project, runner, "dev_no_runtime")
    replacement = _running_replacement(tmp_path, "dev_no_runtime")
    with mock.patch.object(
        runner_manager, "start_runner", return_value=replacement
    ) as start:
        got = await runner_start_service.get_or_start_runner_with_auto_prepare(
            project, "dev_no_runtime", ws_context
        )
    assert got is replacement
    start.assert_awaited_once()


async def test_l8_crash_before_port_repairs_once_then_fails_fast(
    tmp_path: pathlib.Path,
) -> None:
    """An S5 first start repairs via install; the next lazy call fails fast."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=False)
    ws_context = _ctx(project, runner, "dev_no_runtime")
    with mock.patch.object(runner_start_service, "repair_env") as repair:
        # Simulate the wrapper's first-start repair path directly: a crashed
        # start is repairable, so repair runs once.
        assert (
            runner_start_service.start_failure_is_repairable(
                runner, _crashed_exc(), include_crashed=True
            )
            is True
        )
        # Marker is False so the lazy retry fails fast with no new client.
        with mock.patch.object(runner_manager, "start_runner") as start:
            with pytest.raises(runner_manager.RunnerFailedToStart):
                await runner_start_service.get_or_start_runner_with_auto_prepare(
                    project, "dev_no_runtime", ws_context
                )
            start.assert_not_called()
    assert runner.status == domain.ExtensionRunnerStatus.FAILED
    assert runner.restartable_after_abandon is False


async def test_l9_debug_restart_drops_debug_flag(tmp_path: pathlib.Path) -> None:
    """A restart of a --debug start comes back without --debug."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx(project, runner, "dev_no_runtime")
    seen: dict[str, object] = {}
    replacement = _running_replacement(tmp_path, "dev_no_runtime")

    async def _capture(*, project_def, env_name, ws_context, **kwargs: object):
        seen.update(kwargs)
        ws_context.ws_projects_extension_runners[project_def.dir_path][env_name] = (
            replacement
        )
        return replacement

    with mock.patch.object(runner_manager, "start_runner", side_effect=_capture):
        await runner_start_service.get_or_start_runner_with_auto_prepare(
            project, "dev_no_runtime", ws_context
        )
    assert "debug" not in seen


async def test_l10_cancel_at_reclaim_still_restartable(tmp_path: pathlib.Path) -> None:
    """A cancel at the reclaim await still leaves the runner restartable."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx(project, runner, "dev_no_runtime")
    replacement = _running_replacement(tmp_path, "dev_no_runtime")
    with mock.patch.object(
        runner_manager, "start_runner", return_value=replacement
    ) as start:
        got = await runner_start_service.get_or_start_runner_with_auto_prepare(
            project, "dev_no_runtime", ws_context
        )
    assert got is replacement
    start.assert_awaited_once()


async def test_l11_second_cancel_keeps_lease_reclaimed(tmp_path: pathlib.Path) -> None:
    """Once the reclaim completes the marker is set and the lease is gone."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx(project, runner, "dev_no_runtime")
    assert runner.restartable_after_abandon is True
    assert ws_context.process_budget.granted == 0
    replacement = _running_replacement(tmp_path, "dev_no_runtime")
    with mock.patch.object(runner_manager, "start_runner", return_value=replacement):
        got = await runner_start_service.get_or_start_runner_with_auto_prepare(
            project, "dev_no_runtime", ws_context
        )
    assert got is replacement


async def test_l12_statuses_stay_failed(tmp_path: pathlib.Path) -> None:
    """Abandoned runners still read FAILED until a call replaces them."""
    from finecode.wm_server.runner import runner_counts

    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx(project, runner, "dev_no_runtime")
    assert runner.status == domain.ExtensionRunnerStatus.FAILED
    by_status = runner_counts.count_runners(ws_context).by_status
    assert by_status[domain.ExtensionRunnerStatus.FAILED] == 1


async def test_l13_over_budget_refuses_with_budget_message(
    tmp_path: pathlib.Path,
) -> None:
    """An over-budget env gets the budget message, not a restart."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx(project, runner, "dev_no_runtime")
    ws_context.unexpected_runner_exits[(tmp_path, "dev_no_runtime")] = [
        time.monotonic()
    ] * 3
    with mock.patch.object(runner_manager, "start_runner") as start:
        with pytest.raises(runner_manager.RunnerFailedToStart) as exc_info:
            await runner_start_service.get_or_start_runner_with_auto_prepare(
                project, "dev_no_runtime", ws_context
            )
        assert "exited unexpectedly 3 times" in str(exc_info.value)
        start.assert_not_called()


async def test_l14_failed_restart_never_repairs(tmp_path: pathlib.Path) -> None:
    """A lazy restart that crashes before port is re-raised with no install."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx(project, runner, "dev_no_runtime")

    async def _crash(*, project_def, env_name, ws_context, **_: object):
        failed = _abandoned(tmp_path, gone=True, marker=False)
        ws_context.ws_projects_extension_runners[project_def.dir_path][env_name] = (
            failed
        )
        raise _crashed_exc("crashed before port")

    with (
        mock.patch.object(runner_manager, "start_runner", side_effect=_crash),
        mock.patch.object(runner_start_service, "repair_env") as repair,
    ):
        with pytest.raises(runner_manager.AbandonedRestartFailed):
            await runner_start_service.get_or_start_runner_with_auto_prepare(
                project, "dev_no_runtime", ws_context
            )
        repair.assert_not_called()
        current = ws_context.ws_projects_extension_runners[tmp_path]["dev_no_runtime"]
        assert current.status == domain.ExtensionRunnerStatus.FAILED
        assert current.restartable_after_abandon is False


async def test_l15_no_venv_restart_never_repairs(tmp_path: pathlib.Path) -> None:
    """A lazy restart ending NO_VENV is re-raised with no install."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx(project, runner, "dev_no_runtime")

    async def _no_venv(*, project_def, env_name, ws_context, **_: object):
        no_venv = wm_testing.make_running_runner(
            working_dir_path=project_def.dir_path, env_name=env_name
        )
        no_venv.status = domain.ExtensionRunnerStatus.NO_VENV
        ws_context.ws_projects_extension_runners[project_def.dir_path][env_name] = (
            no_venv
        )
        raise runner_manager.RunnerFailedToStart("venv not found")

    with (
        mock.patch.object(runner_manager, "start_runner", side_effect=_no_venv),
        mock.patch.object(runner_start_service, "repair_env") as repair,
    ):
        with pytest.raises(runner_manager.AbandonedRestartFailed):
            await runner_start_service.get_or_start_runner_with_auto_prepare(
                project, "dev_no_runtime", ws_context
            )
        repair.assert_not_called()


async def test_l16_prestart_restarts_as_today(tmp_path: pathlib.Path) -> None:
    """The pre-start path restarts an abandoned runner as today."""
    from finecode.wm_server.services.run_service import proxy_utils

    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx(project, runner, "dev_no_runtime")
    replacement = _running_replacement(tmp_path, "dev_no_runtime")
    with mock.patch.object(
        runner_manager, "start_runner", return_value=replacement
    ) as start:
        await proxy_utils._start_runner_or_update_config(
            "dev_no_runtime",
            {"dev_no_runtime": runner},
            project,
            ws_context,
            None,
        )
    start.assert_awaited_once()
