"""File-routed abandoned-start restart tests (issue #1011)."""

from __future__ import annotations

import pathlib
import time
from unittest import mock

import pytest

from finecode.wm_server import context, domain
from finecode.wm_server import testing as wm_testing
from finecode.wm_server.runner import runner_client, runner_manager
from finecode.wm_server.services import runner_start_service


def _make_context(
    tmp_path: pathlib.Path,
) -> tuple[context.WorkspaceContext, domain.ResolvedProject]:
    project = wm_testing.make_single_action_project(
        dir_path=tmp_path,
        action_name="test_action",
        handler_env="dev_workspace",
    )
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])
    ws_context.ws_projects[project.dir_path] = project
    ws_context.ws_projects_raw_configs[project.dir_path] = {}
    return ws_context, project


async def test_file_routed_returns_running_runner(tmp_path: pathlib.Path) -> None:
    """A file-routed request with a RUNNING runner returns it without starting anything."""
    ws_context, project = _make_context(tmp_path)
    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=project.dir_path,
        env_name="dev_workspace",
        status=domain.ExtensionRunnerStatus.RUNNING,
    )
    ws_context.ws_projects_extension_runners[project.dir_path] = {
        "dev_workspace": runner
    }
    result = await runner_start_service.get_or_start_runners_with_presets(
        project_dir_path=project.dir_path, ws_context=ws_context
    )
    assert result is runner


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


def _make_project(tmp_path: pathlib.Path) -> domain.Project:
    return domain.Project(
        name="proj",
        dir_path=tmp_path,
        def_path=tmp_path / "pyproject.toml",
        status=domain.ProjectStatus.CONFIG_VALID,
    )


def _make_file_context(
    tmp_path: pathlib.Path,
    *,
    gone: bool = True,
    marker: bool = True,
    status: domain.ExtensionRunnerStatus = domain.ExtensionRunnerStatus.FAILED,
    exit_callback=None,
) -> tuple[context.WorkspaceContext, domain.Project, runner_client.ExtensionRunnerInfo]:
    project = _make_project(tmp_path)
    runner = wm_testing.make_running_runner(
        working_dir_path=tmp_path, env_name="dev_workspace"
    )
    runner.status = status
    runner.restartable_after_abandon = marker
    runner.client = _GoneClient(gone=gone, exit_callback=exit_callback)  # type: ignore[assignment]
    runner.initialized_event.set()
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])
    ws_context.ws_projects[tmp_path] = project
    ws_context.ws_projects_raw_configs[tmp_path] = {}
    ws_context.ws_projects_extension_runners[tmp_path] = {"dev_workspace": runner}
    return ws_context, project, runner


async def test_f1_file_routed_restarts_abandoned(tmp_path: pathlib.Path) -> None:
    """A file-routed request restarts an abandoned dev_workspace runner (AC6)."""
    ws_context, project, runner = _make_file_context(tmp_path, gone=True, marker=True)
    replacement = wm_testing.make_running_runner(
        working_dir_path=tmp_path, env_name="dev_workspace"
    )

    async def _fake_presets(projects, ws_context, **_: object) -> None:
        ws_context.ws_projects_extension_runners[tmp_path]["dev_workspace"] = (
            replacement
        )

    with mock.patch.object(
        runner_manager, "start_runners_with_presets", side_effect=_fake_presets
    ) as presets:
        got = await runner_start_service.get_or_start_runners_with_presets(
            project_dir_path=tmp_path, ws_context=ws_context
        )
    assert got is replacement
    presets.assert_awaited_once()


async def test_f2_file_routed_timeout_retries_without_install(
    tmp_path: pathlib.Path,
) -> None:
    """Consecutive file-routed restarts that time out never enter auto-prepare."""
    ws_context, project, runner = _make_file_context(tmp_path, gone=True, marker=True)

    async def _fail(projects, ws_context, **_: object) -> None:
        failed = wm_testing.make_running_runner(
            working_dir_path=tmp_path, env_name="dev_workspace"
        )
        failed.status = domain.ExtensionRunnerStatus.FAILED
        failed.client = _GoneClient(gone=True)  # type: ignore[assignment]
        failed.initialized_event.set()
        ws_context.ws_projects_extension_runners[tmp_path]["dev_workspace"] = failed
        raise runner_manager.RunnerFailedToStart("port timeout")

    with (
        mock.patch.object(
            runner_manager, "start_runners_with_presets", side_effect=_fail
        ),
        mock.patch.object(
            runner_start_service, "start_runners_with_auto_prepare"
        ) as auto,
        mock.patch(
            "finecode.wm_server.services.prepare_envs_service.install_env_for_project"
        ) as install,
    ):
        with pytest.raises(runner_manager.RunnerFailedToStart):
            await runner_start_service.get_or_start_runners_with_presets(
                project_dir_path=tmp_path, ws_context=ws_context
            )
        # Reset marker for the second request.
        ws_context.ws_projects_extension_runners[tmp_path][
            "dev_workspace"
        ].restartable_after_abandon = True
        with pytest.raises(runner_manager.RunnerFailedToStart):
            await runner_start_service.get_or_start_runners_with_presets(
                project_dir_path=tmp_path, ws_context=ws_context
            )
        auto.assert_not_called()
        install.assert_not_called()


async def test_f3_file_routed_crash_and_no_venv_no_repair(
    tmp_path: pathlib.Path,
) -> None:
    """A file-routed restart that crashes (or ends NO_VENV) gets no repair."""
    ws_context, project, runner = _make_file_context(tmp_path, gone=True, marker=True)

    async def _fail(projects, ws_context, **_: object) -> None:
        raise runner_manager.RunnerFailedToStart("crashed before port")

    with (
        mock.patch.object(
            runner_manager, "start_runners_with_presets", side_effect=_fail
        ),
        mock.patch(
            "finecode.wm_server.services.prepare_envs_service.install_env_for_project"
        ) as install,
    ):
        with pytest.raises(runner_manager.RunnerFailedToStart):
            await runner_start_service.get_or_start_runners_with_presets(
                project_dir_path=tmp_path, ws_context=ws_context
            )
        install.assert_not_called()


async def test_f4_file_routed_non_restartable_fails_as_today(
    tmp_path: pathlib.Path,
) -> None:
    """S5/S8/S9/held/EXITED file-routed requests never enter a batch start."""
    for gone, marker, status in [
        (True, False, domain.ExtensionRunnerStatus.FAILED),
        (False, True, domain.ExtensionRunnerStatus.FAILED),
        (True, True, domain.ExtensionRunnerStatus.EXITED),
    ]:
        ws_context, project, runner = _make_file_context(
            tmp_path, gone=gone, marker=marker, status=status
        )
        with (
            mock.patch.object(runner_manager, "start_runners_with_presets") as presets,
            mock.patch.object(
                runner_start_service, "start_runners_with_auto_prepare"
            ) as auto,
        ):
            with pytest.raises(runner_manager.RunnerFailedToStart):
                await runner_start_service.get_or_start_runners_with_presets(
                    project_dir_path=tmp_path, ws_context=ws_context
                )
            presets.assert_not_called()
            auto.assert_not_called()


async def test_f5_batch_hold_blocks_file_routed(tmp_path: pathlib.Path) -> None:
    """A batch hold covering P makes the file-routed request fail as today."""
    ws_context, project, runner = _make_file_context(tmp_path, gone=True, marker=True)
    with runner_manager.hold_batch([project], ws_context, None):
        with (
            mock.patch.object(runner_manager, "start_runner") as start,
            mock.patch.object(runner_manager, "start_runners_with_presets") as presets,
        ):
            # Predicate with batch=None is False while held.
            assert (
                runner_manager.abandoned_start_restartable(
                    runner, ws_context, batch=None
                )
                is False
            )
            with pytest.raises(runner_manager.RunnerFailedToStart):
                await runner_start_service.get_or_start_runners_with_presets(
                    project_dir_path=tmp_path, ws_context=ws_context
                )
            presets.assert_not_called()
            start.assert_not_called()


async def test_f6_second_request_uses_cached_resolution(tmp_path: pathlib.Path) -> None:
    """A successful file-routed restart leaves a RUNNING runner for the next call."""
    ws_context, project, runner = _make_file_context(tmp_path, gone=True, marker=True)
    replacement = wm_testing.make_running_runner(
        working_dir_path=tmp_path, env_name="dev_workspace"
    )

    async def _fake_presets(projects, ws_context, **_: object) -> None:
        ws_context.ws_projects_extension_runners[tmp_path]["dev_workspace"] = (
            replacement
        )

    with mock.patch.object(
        runner_manager, "start_runners_with_presets", side_effect=_fake_presets
    ):
        got = await runner_start_service.get_or_start_runners_with_presets(
            project_dir_path=tmp_path, ws_context=ws_context
        )
        assert got is replacement
    # Second call sees RUNNING and returns without starting.
    with mock.patch.object(runner_manager, "start_runners_with_presets") as presets:
        got2 = await runner_start_service.get_or_start_runners_with_presets(
            project_dir_path=tmp_path, ws_context=ws_context
        )
        assert got2 is replacement
        presets.assert_not_called()


async def test_f7_file_routed_over_budget_reports_budget(
    tmp_path: pathlib.Path,
) -> None:
    """An over-budget file-routed restart reports the budget text."""
    ws_context, project, runner = _make_file_context(tmp_path, gone=True, marker=True)
    ws_context.unexpected_runner_exits[(tmp_path, "dev_workspace")] = [
        time.monotonic()
    ] * 3

    async def _budget_fail(projects, ws_context, **_: object) -> None:
        # The D4 start inside refuses with the budget message.
        raise runner_manager.RunnerFailedToStart(
            "exited unexpectedly 3 times in 10 minutes"
        )

    with mock.patch.object(
        runner_manager, "start_runners_with_presets", side_effect=_budget_fail
    ) as presets:
        with pytest.raises(runner_manager.RunnerFailedToStart) as exc_info:
            await runner_start_service.get_or_start_runners_with_presets(
                project_dir_path=tmp_path, ws_context=ws_context
            )
        assert "exited unexpectedly" in str(exc_info.value)
        presets.assert_awaited_once()
