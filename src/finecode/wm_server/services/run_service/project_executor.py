from __future__ import annotations

import collections.abc
import contextlib
import pathlib
import typing

from finecode.wm_server import context, domain
from finecode.wm_server.runner import elicitation_bridge
from finecode.wm_server.runner.runner_client import (
    DevEnv,
    RunActionResponse,
    RunActionTrigger,
    RunResultFormat,
)
from finecode.wm_server.services.run_service import proxy_utils
from finecode.wm_server.services.run_service.exceptions import ActionRunFailed
from finecode.wm_server.services.run_service.execution_scopes import (
    DEFAULT_ORCHESTRATION_POLICY,
    OrchestrationPolicy,
)


class ProjectExecutor:
    """Execute an action at project scope.

    Wraps proxy_utils.run_action() with:
    - source → name resolution via project.actions
    - recursion-depth guard (raises ActionRunFailed before contacting any runner)
    """

    def __init__(self, ws_context: context.WorkspaceContext) -> None:
        self._ws_context = ws_context

    @property
    def ws_context(self) -> context.WorkspaceContext:
        return self._ws_context

    def _find_action_name(
        self, action_source: str, project: domain.CollectedProject
    ) -> str | None:
        return next(
            (a.name for a in project.actions if a.canonical_source == action_source),
            None,
        )

    async def _resolve_action_name(
        self,
        action_source: str,
        project: domain.CollectedProject,
        selected_envs: set[str] | None = None,
    ) -> str:
        # action_source is always canonical here: ER-initiated calls pass
        # canonical_source directly (derived from cls.__module__.__qualname__).
        action = await proxy_utils.find_action_by_canonical_source(
            action_source, project, self._ws_context, selected_envs=selected_envs
        )
        if action is not None:
            return action.name

        lines = proxy_utils.import_error_lines_for_tail(
            project, self._ws_context, action_source.rsplit(".", 1)[-1]
        )
        suffix = ("\n" + "\n".join(lines)) if lines else ""
        raise ActionRunFailed(
            f"No action with canonical source '{action_source}' found in project {project.dir_path}{suffix}"
        )

    async def run_action(
        self,
        action_source: str,
        params: dict[str, typing.Any],
        project_path: pathlib.Path,
        run_trigger: RunActionTrigger,
        dev_env: DevEnv,
        orchestration_depth: int = 0,
        policy: OrchestrationPolicy = DEFAULT_ORCHESTRATION_POLICY,
        result_formats: list[RunResultFormat] | None = None,
        progress_token: int | str | None = None,
        initialize_all_handlers: bool = False,
        caller_kwargs: dict | None = None,
        allow_no_handlers: bool = False,
        selected_envs: set[str] | None = None,
        *,
        origin: elicitation_bridge.RunDispatchOrigin | None,
        paced: bool = False,
        partial_type_check: dict[str, typing.Any] | None = None,
    ) -> RunActionResponse:
        if orchestration_depth >= policy.max_recursion_depth:
            raise ActionRunFailed(
                f"Orchestration depth {orchestration_depth} reached limit "
                f"{policy.max_recursion_depth}. Action source: {action_source}"
            )

        project = self._ws_context.ws_projects.get(project_path)
        if not isinstance(project, domain.CollectedProject):
            raise ActionRunFailed(f"Project {project_path} has no valid config")

        action_name = await self._resolve_action_name(
            action_source, project, selected_envs
        )

        return await proxy_utils.run_action(
            action_name=action_name,
            params=params,
            project_def=project,
            ws_context=self._ws_context,
            run_trigger=run_trigger,
            dev_env=dev_env,
            result_formats=result_formats,
            initialize_all_handlers=initialize_all_handlers,
            progress_token=progress_token,
            orchestration_depth=orchestration_depth + 1,
            caller_kwargs=caller_kwargs,
            allow_no_handlers=allow_no_handlers,
            selected_envs=selected_envs,
            origin=origin,
            partial_type_check=partial_type_check,
            paced=paced,
        )

    @contextlib.asynccontextmanager
    async def run_action_with_partial_results(
        self,
        action_source: str,
        params: dict[str, typing.Any],
        project_path: pathlib.Path,
        partial_result_token: int | str,
        run_trigger: RunActionTrigger,
        dev_env: DevEnv,
        orchestration_depth: int = 0,
        policy: OrchestrationPolicy = DEFAULT_ORCHESTRATION_POLICY,
        result_formats: list[RunResultFormat] | None = None,
        progress_token: int | str | None = None,
        caller_kwargs: dict | None = None,
        *,
        origin: elicitation_bridge.RunDispatchOrigin | None,
        paced: bool = False,
        delegated_progress_limit: int | None = None,
        partial_type_check: dict[str, typing.Any] | None = None,
    ) -> collections.abc.AsyncIterator[proxy_utils.RunWithPartialResultsContext]:
        if orchestration_depth >= policy.max_recursion_depth:
            raise ActionRunFailed(
                f"Orchestration depth {orchestration_depth} reached limit "
                f"{policy.max_recursion_depth}. Action source: {action_source}"
            )

        project = self._ws_context.ws_projects.get(project_path)
        if not isinstance(project, domain.CollectedProject):
            raise ActionRunFailed(f"Project {project_path} has no valid config")

        action_name = await self._resolve_action_name(action_source, project)

        async with self._ws_context.runner_residency.paced_unit(
            self._ws_context, depth=orchestration_depth + 1, paced=paced
        ) as unit:
            async with proxy_utils.run_with_partial_results(
                action_name=action_name,
                params=params,
                partial_result_token=partial_result_token,
                project_dir_path=project_path,
                run_trigger=run_trigger,
                dev_env=dev_env,
                ws_context=self._ws_context,
                result_formats=result_formats,
                progress_token=progress_token,
                caller_kwargs=caller_kwargs,
                orchestration_depth=orchestration_depth + 1,
                wal_writer=self._ws_context.wal_writer,
                origin=origin,
                delegated_progress_limit=delegated_progress_limit,
                partial_type_check=partial_type_check,
                unit=unit,
            ) as ctx:
                yield ctx
