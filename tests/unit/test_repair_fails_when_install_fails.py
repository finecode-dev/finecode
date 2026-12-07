"""A failed install fails the repair without restarting the runner (P4.4).

ADR-0112 paragraph 4: when the reinstall behind a NO_VENV auto-repair
fails — for example a managed hardlink-reuse proof refusing — the repair
reports the failure instead of restarting the runner as repaired.
"""

from __future__ import annotations

import pathlib
from unittest import mock

import pytest

from finecode.wm_server import domain
from finecode.wm_server import testing as wm_testing
from finecode.wm_server.services import prepare_envs_service, runner_start_service


async def test_repair_fails_when_install_fails(tmp_path: pathlib.Path) -> None:
    """A failed reinstall surfaces PrepareEnvsFailed; the runner never restarts."""
    project = wm_testing.make_single_action_project(
        dir_path=tmp_path,
        action_name="get_src_artifact_language",
        handler_env="dev_no_runtime",
    )
    runner = wm_testing.make_running_runner(
        working_dir_path=tmp_path, env_name="dev_no_runtime"
    )
    runner.status = domain.ExtensionRunnerStatus.NO_VENV
    ws_context = wm_testing.make_workspace_context(
        project=project, runner=runner, env_name="dev_no_runtime"
    )

    with (
        mock.patch.object(
            prepare_envs_service,
            "install_env_for_project",
            side_effect=prepare_envs_service.PrepareEnvsFailed(
                "Install in managed env 'dev_no_runtime' refused: "
                "link-probe-failed: cannot hardlink"
            ),
        ) as install_mock,
        mock.patch.object(
            runner_start_service.runner_manager,
            "restart_extension_runner",
            side_effect=AssertionError("must not restart after a failed install"),
        ),
    ):
        with pytest.raises(prepare_envs_service.PrepareEnvsFailed):
            await runner_start_service.repair_env(project, "dev_no_runtime", ws_context)

    install_mock.assert_called_once()
    assert (
        ws_context.ws_projects_extension_runners[tmp_path]["dev_no_runtime"].status
        != domain.ExtensionRunnerStatus.RUNNING
    )
