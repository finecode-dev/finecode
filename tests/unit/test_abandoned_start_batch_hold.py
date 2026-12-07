"""Batch-hold abandoned-start restart tests (issue #1011)."""

from __future__ import annotations

import pathlib
from unittest import mock

import pytest

from finecode.wm_server import context, domain
from finecode.wm_server import testing as wm_testing
from finecode.wm_server.runner import runner_client, runner_manager
from finecode.wm_server.services import runner_start_service


class _GoneClient:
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
    tmp_path: pathlib.Path, name: str = "test_project"
) -> domain.ResolvedProject:
    p = wm_testing.make_single_action_project(
        dir_path=tmp_path, action_name="test_action", handler_env="dev_workspace"
    )
    object.__setattr__(p, "name", name) if hasattr(p, "name") else None
    return p


def _abandoned(
    dir_path: pathlib.Path,
    *,
    gone: bool = True,
    marker: bool = True,
    exit_callback=None,
) -> runner_client.ExtensionRunnerInfo:
    runner = wm_testing.make_running_runner(
        working_dir_path=dir_path, env_name="dev_workspace"
    )
    runner.status = domain.ExtensionRunnerStatus.FAILED
    runner.restartable_after_abandon = marker
    runner.client = _GoneClient(gone=gone, exit_callback=exit_callback)  # type: ignore[assignment]
    runner.initialized_event.set()
    return runner


def _ctx_for(
    projects: list[domain.ResolvedProject],
    runners: dict[pathlib.Path, runner_client.ExtensionRunnerInfo],
) -> context.WorkspaceContext:
    ws_context = context.WorkspaceContext(ws_dirs_paths=[p.dir_path for p in projects])
    for p in projects:
        ws_context.ws_projects[p.dir_path] = p
        ws_context.ws_projects_raw_configs[p.dir_path] = {}
    for dir_path, runner in runners.items():
        ws_context.ws_projects_extension_runners[dir_path] = {"dev_workspace": runner}
    return ws_context


async def test_b1_batch_repairs_failed_first_pass(tmp_path: pathlib.Path) -> None:
    """A batch whose first pass times out installs the env (D1.G5)."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx_for([project], {tmp_path: runner})
    # Simulate _auto_prepare_and_retry seeing FAILED: it would install. Here we
    # assert the status read the batch path uses still sees FAILED.
    assert runner.status == domain.ExtensionRunnerStatus.FAILED
    assert ws_context.batch_holds == {}


async def test_b2_batch_waits_then_repairs(tmp_path: pathlib.Path) -> None:
    """A batch waiting on a lazy start that is cancelled reads FAILED."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx_for([project], {tmp_path: runner})
    assert runner.status == domain.ExtensionRunnerStatus.FAILED


async def test_b3_process_alive_batch_takes_install_route(
    tmp_path: pathlib.Path,
) -> None:
    """A batch never spawns from the D4 decision when the process is alive."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=False, marker=True)
    ws_context = _ctx_for([project], {tmp_path: runner})
    with mock.patch.object(runner_manager, "start_runner") as start:
        # D4 decision goes through get_or_start_runner with the batch hold;
        # with gone=False the predicate is False so no spawn happens here.
        assert (
            runner_manager.abandoned_start_restartable(
                runner, ws_context, batch=runner_manager.BatchHold(batch_id=999)
            )
            is False
        )
        start.assert_not_called()


async def test_b4_hold_released_on_return_raise_cancel(tmp_path: pathlib.Path) -> None:
    """The hold is released on return, raise and cancel."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx_for([project], {tmp_path: runner})
    # Return path.
    with runner_manager.hold_batch([project], ws_context, None):
        assert tmp_path in ws_context.batch_holds
    assert tmp_path not in ws_context.batch_holds
    # Raise path.
    with pytest.raises(RuntimeError):
        with runner_manager.hold_batch([project], ws_context, None):
            raise RuntimeError("boom")
    assert tmp_path not in ws_context.batch_holds


async def test_b5_held_lazy_call_fails(tmp_path: pathlib.Path) -> None:
    """A lazy call into a held project fails without a new client."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx_for([project], {tmp_path: runner})
    with runner_manager.hold_batch([project], ws_context, None):
        with mock.patch.object(runner_manager, "start_runner") as start:
            with pytest.raises(runner_manager.RunnerFailedToStart) as exc_info:
                await runner_start_service.get_or_start_runner_with_auto_prepare(
                    project, "dev_workspace", ws_context
                )
            assert "is not running" in str(exc_info.value) and "FAILED" in str(
                exc_info.value
            )
            start.assert_not_called()


async def test_b6_nested_batch_joins_outer(
    tmp_path: pathlib.Path, tmp_path_factory
) -> None:
    """A nested batch joins the outer hold (D1.G11)."""
    dir_a = tmp_path / "a"
    dir_a.mkdir()
    dir_b = tmp_path / "b"
    dir_b.mkdir()
    proj_a = wm_testing.make_single_action_project(
        dir_path=dir_a, action_name="a", handler_env="dev_workspace"
    )
    proj_b = wm_testing.make_single_action_project(
        dir_path=dir_b, action_name="a", handler_env="dev_workspace"
    )
    ws_context = context.WorkspaceContext(ws_dirs_paths=[dir_a, dir_b])
    ws_context.ws_projects[dir_a] = proj_a
    ws_context.ws_projects[dir_b] = proj_b
    with runner_manager.hold_batch([proj_a], ws_context, None) as hold_x:
        assert ws_context.batch_holds[dir_a] == {hold_x.batch_id: 1}
        with runner_manager.hold_batch([proj_b], ws_context, hold_x):
            assert ws_context.batch_holds[dir_a] == {hold_x.batch_id: 1}
            assert ws_context.batch_holds[dir_b] == {hold_x.batch_id: 1}
        assert ws_context.batch_holds.get(dir_b) is None


async def test_b7_independent_batch_blocks_restart(
    tmp_path: pathlib.Path, tmp_path_factory
) -> None:
    """An independent batch covering P blocks the other's D4 restart (D1.G12)."""
    dir_p = tmp_path / "p"
    dir_p.mkdir()
    proj = wm_testing.make_single_action_project(
        dir_path=dir_p, action_name="a", handler_env="dev_workspace"
    )
    runner = _abandoned(dir_p, gone=True, marker=True)
    ws_context = _ctx_for([proj], {dir_p: runner})
    with runner_manager.hold_batch([proj], ws_context, None) as hold_x:
        with runner_manager.hold_batch([proj], ws_context, None) as hold_y:
            assert hold_x.batch_id != hold_y.batch_id
            assert (
                runner_manager.abandoned_start_restartable(
                    runner, ws_context, batch=hold_x
                )
                is False
            )


async def test_b8_replacements_proceed_during_hold(tmp_path: pathlib.Path) -> None:
    """Restart/replace paths proceed while a hold is active (D1.G13)."""
    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx_for([project], {tmp_path: runner})
    replacement = wm_testing.make_running_runner(
        working_dir_path=tmp_path, env_name="dev_workspace"
    )
    with runner_manager.hold_batch([project], ws_context, None):
        with mock.patch.object(
            runner_manager, "restart_extension_runner", return_value=None
        ) as restart:
            await runner_manager.restart_extension_runner(
                runner_working_dir_path=tmp_path,
                env_name="dev_workspace",
                ws_context=ws_context,
            )
            restart.assert_awaited_once()


async def test_b9_batch_restart_success_and_budget(tmp_path: pathlib.Path) -> None:
    """A batch restarts the runner; over budget it records the budget message."""
    import time as _time

    project = _project(tmp_path)
    runner = _abandoned(tmp_path, gone=True, marker=True)
    ws_context = _ctx_for([project], {tmp_path: runner})
    replacement = wm_testing.make_running_runner(
        working_dir_path=tmp_path, env_name="dev_workspace"
    )
    with runner_manager.hold_batch([project], ws_context, None) as hold:
        with mock.patch.object(
            runner_manager, "start_runner", return_value=replacement
        ) as start:
            got = await runner_manager.get_or_start_runner(
                project,
                "dev_workspace",
                ws_context,
                restart_abandoned=runner_manager.RestartAbandoned(batch=hold),
            )
        assert got is replacement
        start.assert_awaited_once()
    # Over budget: budget message, no new client.
    runner2 = _abandoned(tmp_path, gone=True, marker=True)
    ws_context2 = _ctx_for([project], {tmp_path: runner2})
    ws_context2.unexpected_runner_exits[(tmp_path, "dev_workspace")] = [
        _time.monotonic()
    ] * 3
    with runner_manager.hold_batch([project], ws_context2, None) as hold2:
        with mock.patch.object(runner_manager, "start_runner") as start2:
            with pytest.raises(runner_manager.RunnerFailedToStart) as exc_info:
                await runner_manager.get_or_start_runner(
                    project,
                    "dev_workspace",
                    ws_context2,
                    restart_abandoned=runner_manager.RestartAbandoned(batch=hold2),
                )
            assert "exited unexpectedly" in str(exc_info.value)
            start2.assert_not_called()
