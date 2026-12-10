"""Action run and management API handlers."""

from __future__ import annotations

import asyncio
import pathlib

from loguru import logger

import finecode_jsonrpc as jsonrpc_client
from finecode import telemetry
from finecode.wm_server import context, domain
from finecode.wm_server._api_handlers._helpers import (
    _build_batch_result,
    _find_project_by_path,
    _parse_and_validate_run_action_params,
    _parse_run_batch_params,
    _resolve_actions_by_project,
    find_action_by_source,
)
from finecode.wm_server.config import collect_actions
from finecode.wm_server.services import action_lookup, project_resolution_service
from finecode.wm_server.services.action_tree import (  # noqa: F401 (re-export)
    _handle_get_tree,
)
from finecode.wm_server.services.run_service.exceptions import ActionNotFoundError


async def _handle_run_action(
    params: dict | None, ws_context: context.WorkspaceContext
) -> dict:
    """Run an action on a project."""
    from finecode.wm_server.config import env_selection
    from finecode.wm_server.services import run_service
    from finecode.wm_server.services.run_service import run_selection

    raw_params = params or {}
    with telemetry.attach_incoming_traceparent(raw_params):
        try:
            parsed = await _parse_and_validate_run_action_params(raw_params, ws_context)
        except project_resolution_service.ProjectResolutionFailed as exc:
            raise ValueError(exc.message) from exc

        try:
            # PRD-0003 AC8, ADR-0103: resolve `--interpreter` selectors
            # (+ config default) for this project, to restrict a matrixed
            # action's fan-out. `None` (no selectors, no narrowing default)
            # runs the full declared axis, unchanged. Resolved before the
            # gate so the gate starts only the children the dispatch runs.
            run_selection.validate_run_selectors(
                parsed.options.get("interpreterSelectors", []),
                [parsed.project.dir_path],
                ws_context,
            )
            selected_envs = run_selection.selected_envs_for_project(
                parsed.project.dir_path,
                parsed.options.get("interpreterSelectors", []),
                parsed.dev_env.value,
                ws_context,
            )
            await run_selection.check_variant_selection(
                {parsed.project.dir_path: [parsed.action.name]},
                {parsed.project.dir_path: selected_envs},
                parsed.options.get("interpreterSelectors", []),
                ws_context,
            )
            # Start required environments so that canonical_source is populated for all
            # importable action classes (ADR-0021: canonical_source is the WM's internal
            # identifier after runner initialization; only find_action_by_source at the
            # external API boundary may match by config source alias).
            await run_service.start_required_environments(
                {parsed.project.dir_path: [parsed.action.name]},
                ws_context,
                initialize_all_handlers=True,
                selected_envs_by_project={parsed.project.dir_path: selected_envs},
            )
            executor = run_service.ProjectExecutor(ws_context)
            result = await executor.run_action(
                action_source=parsed.action.canonical_source,
                params=parsed.action_params,
                project_path=parsed.project.dir_path,
                run_trigger=parsed.trigger,
                dev_env=parsed.dev_env,
                result_formats=parsed.result_formats,
                initialize_all_handlers=True,
                selected_envs=selected_envs,
                # Plain request/response: this handler never receives the
                # caller's writer, so there is no connection to put a question
                # to. Elicitation is available on the streamed paths only.
                origin=None,
            )
            return {
                "resultByFormat": result.result_by_format,
                "returnCode": result.return_code,
            }
        except env_selection.EnvSelectionError as exc:
            raise run_service.ActionRunFailed(str(exc)) from exc
        except run_service.ActionRunFailed:
            raise


async def _handle_actions_reload(
    params: dict | None, ws_context: context.WorkspaceContext
) -> dict:
    """Reload an action's handlers in every extension runner of each target project.

    A runner the action could not be reloaded in is reported in ``failed``, not
    raised: the remaining runners are still attempted, and the record of the
    projects already reloaded survives.  ``reloaded`` names only the
    environments the reload actually reached, so the two lists together account
    for every runner attempted.

    Params: ``{"action": "import.path.Alias", "project": "/abs/path"}`` — ``project``
    omitted means every project exposing that action (ADR-0078).
    Result: ``{"reloaded": [{"project", "envs": [...]}],
    "failed": [{"project", "env", "error"}]}``

    Raises:
        ValueError: ``action`` is missing, the named project is unknown, or the
            target is narrowed by a parameter an action is not addressed by.
        ActionNotFoundError: no target project has that action.
    """
    from finecode.wm_server.runner import runner_client

    params = params or {}
    action_source = params.get("action")
    project_path_param = params.get("project")

    if "env" in params:
        raise ValueError(
            "'env' does not narrow an action reload — an action is reloaded in "
            "every environment of a project, since its handlers may bind to any "
            "of them."
        )
    if not action_source:
        raise ValueError("'action' is required")

    if project_path_param is not None:
        project_path = pathlib.Path(project_path_param)
        project = ws_context.ws_projects.get(project_path)
        if not isinstance(project, domain.CollectedProject):
            raise ValueError(f"Project '{project_path}' not found or not initialized")
        target_projects = [project]
    else:
        target_projects = [
            project
            for project in ws_context.ws_projects.values()
            if isinstance(project, domain.CollectedProject)
            and action_lookup.project_exposes_action(project, action_source)
        ]
        if not target_projects:
            raise ActionNotFoundError(
                f"No project in the workspace exposes an action with source "
                f"'{action_source}'"
            )

    reloaded: list[dict] = []
    failed: list[dict] = []
    for project in target_projects:
        action = await find_action_by_source(
            project.actions, action_source, project, ws_context
        )
        if action is None:
            # Only reachable when the caller named the project: the
            # workspace-wide path selects projects by the same predicate.
            raise ActionNotFoundError(
                f"Action with source '{action_source}' not found in project "
                f"'{project.dir_path}'"
            )

        runners_by_env = ws_context.ws_projects_extension_runners.get(
            project.dir_path, {}
        )
        reached_envs: list[str] = []
        for env_name, runner in runners_by_env.items():
            try:
                reached = await runner_client.reload_action(runner, action.name)
            except jsonrpc_client.BaseRunnerRequestException as exception:
                logger.warning(
                    f"Reload of '{action.name}' did not reach runner "
                    f"'{runner.readable_id}': {exception.message}"
                )
                failed.append(
                    {
                        "project": str(project.dir_path),
                        "env": env_name,
                        "error": exception.message,
                    }
                )
                continue

            if not reached:
                failed.append(
                    {
                        "project": str(project.dir_path),
                        "env": env_name,
                        "error": f"runner is {runner.status.name}, nothing was reloaded in it",
                    }
                )
                continue

            reached_envs.append(env_name)

        reloaded.append({"project": str(project.dir_path), "envs": reached_envs})

    return {"reloaded": reloaded, "failed": failed}


async def _handle_run_batch(
    params: dict | None, ws_context: context.WorkspaceContext
) -> dict:
    """Run multiple actions across multiple (or all) projects.

    Params:
      actionSources: list[str] - action import-path aliases to run
      projects: list[str] | None - project paths (absolute) to filter; absent/null means all projects
      params: dict - action payload shared across all projects
      paramsByProject: dict[str, dict] - per-project payload overrides keyed by project path string
      options:
        concurrently: bool - run actions concurrently within each project (default false)
        resultFormats: list[str] - "string" and/or "json" (default ["string"])
        trigger: str - run trigger (default "user")
        devEnv: str - dev environment (default "cli")

    Result: {"results": {project_path_str: {action_source: {"resultByFormat": ..., "returnCode": int}}},
       "returnCode": int}
    """
    from finecode.wm_server.services import run_service

    raw_params = params or {}
    with telemetry.attach_incoming_traceparent(raw_params):
        parsed = _parse_run_batch_params(raw_params)

        if not parsed.action_sources:
            raise ValueError("actionSources list is required and must be non-empty")

        logger.debug(
            f"runBatch: actionSources={parsed.action_sources} projects={parsed.project_names} formats={parsed.result_format_strs}"
        )

        try:
            actions_by_project, name_to_source = await _resolve_actions_by_project(
                parsed.project_names,
                parsed.action_sources,
                ws_context,
                run_options=raw_params.get("options") or {},
            )
        except project_resolution_service.ProjectResolutionFailed as exc:
            raise ValueError(exc.message) from exc

        await run_service.start_required_environments(actions_by_project, ws_context)

        workspace_executor = run_service.WorkspaceExecutor(ws_context)
        result_by_project = await workspace_executor.run_actions_in_projects(
            actions_by_project=actions_by_project,
            params=parsed.action_params,
            run_trigger=parsed.trigger,
            dev_env=parsed.dev_env,
            concurrently=parsed.concurrently,
            result_formats=parsed.result_formats,
            payload_overrides_by_project=parsed.params_by_project,
            # No writer here either — see `_handle_run_action` above.
            origin=None,
        )

        results, overall_return_code = _build_batch_result(
            result_by_project, name_to_source
        )
        logger.debug(
            f"runBatch: done, projects_count={len(results)} returnCode={overall_return_code}"
        )
        return {"results": results, "returnCode": overall_return_code}


async def _handle_set_config_overrides(
    params: dict | None, ws_context: context.WorkspaceContext
) -> dict:
    """Handle ``workspace/setConfigOverrides``.

    Stores handler config overrides persistently in the workspace context so that
    they are applied to all subsequent action runs. These overrides survive across
    multiple requests and do not require runners to be stopped first.

    ``serviceOverrides`` is the service-config counterpart (optional, keyed by
    service name rather than action/handler name); it is stored and applied the
    same way.

    If extension runners are already running they receive a config-update push
    immediately; their initialized handlers are dropped and will be re-initialized
    with the new config on the next run.
    """
    from finecode.wm_server.runner import runner_manager
    from finecode.wm_server.runner.runner_client import RunnerStatus

    params = params or {}
    overrides: dict = params.get("overrides", {})
    service_overrides: dict = params.get("serviceOverrides", {})

    ws_context.handler_config_overrides = overrides
    ws_context.service_config_overrides = service_overrides

    # Apply to all existing project domain objects so that project.action_handler_configs
    # reflects the new overrides.
    for project in list(ws_context.ws_projects.values()):
        if not isinstance(project, domain.CollectedProject):
            continue
        if project.dir_path not in ws_context.ws_projects_raw_configs:
            continue
        collect_actions.rebuild_handler_configs(project, ws_context)

    # Service overrides need no application here: they are forwarded verbatim to
    # each runner, which matches them against its own bindings (ADR-0070).

    # Push the updated config to any already-running runners so they drop their
    # initialized handlers and pick up the new config on the next invocation.
    try:
        async with asyncio.TaskGroup() as tg:
            for (
                project_path,
                runners_by_env,
            ) in ws_context.ws_projects_extension_runners.items():
                project = ws_context.ws_projects.get(project_path)
                if project is None or not isinstance(project, domain.CollectedProject):
                    continue
                for runner in runners_by_env.values():
                    if runner.status == RunnerStatus.RUNNING:
                        tg.create_task(
                            runner_manager.update_runner_config(
                                runner=runner,
                                project=project,
                                handlers_to_initialize=None,
                                ws_context=ws_context,
                            )
                        )
    except* Exception as eg:
        for exc in eg.exceptions:
            logger.warning(f"Failed to push config update to runner: {exc}")

    return {}


async def _handle_get_payload_schemas(
    params: dict | None, ws_context: context.WorkspaceContext
) -> dict:
    """Return payload schemas for the given actions in a project.

    Params: ``{"project": "/abs/path/to/project", "actionSources": ["fine_lint.LintAction"]}``
    Result: ``{"schemas": {"fine_lint.LintAction": {...} | null}}``

    Schemas are fetched on-demand from Extension Runners keyed by the canonical
    action name internally, then re-keyed by the requested source for the response.
    """
    from finecode.wm_server.runner import runner_client

    params = params or {}
    project_path = params.get("project")
    action_sources: list[str] = params.get("actionSources", [])

    if not project_path:
        raise ValueError("project parameter is required")

    project = _find_project_by_path(ws_context, project_path)
    if project is None:
        raise ValueError(f"Project '{project_path}' not found")
    # Gate + require: a lazily attached WM resolves the named project here, and
    # an uncollected, invalid or unstartable project fails with its real reason
    try:
        project = (
            await project_resolution_service.ensure_projects_resolved(
                [project.dir_path], ws_context
            )
        ).require([project.dir_path])[0]
    except project_resolution_service.ProjectResolutionFailed as exc:
        raise ValueError(exc.message) from exc

    # Bind the narrowed type for the nested probe below: pyrefly widens a
    # closure variable back to its declared type, so the isinstance narrowing
    # above does not reach inside ``_probe_handler_envs``.
    collected_project: domain.CollectedProject = project

    async def start_dev_workspace() -> runner_client.ExtensionRunnerInfo:
        from finecode.wm_server.services import runner_start_service

        return await runner_start_service.get_or_start_runner_with_auto_prepare(
            collected_project, "dev_workspace", ws_context
        )

    await ws_context.runner_residency.keep_started(
        ws_context, (project.dir_path, "dev_workspace"), start_dev_workspace
    )

    # Resolve each requested source to an action and its name (for schema cache lookup).
    source_to_name: dict[str, str] = {}
    action_names: list[str] = []
    for source in action_sources:
        action = await find_action_by_source(
            project.actions, source, project, ws_context
        )
        if action is not None:
            source_to_name[source] = action.name
            if action.name not in action_names:
                action_names.append(action.name)

    cache = ws_context.ws_action_schemas.setdefault(project.dir_path, {})
    missing = [name for name in action_names if name not in cache]

    if missing:
        runners_by_env = ws_context.ws_projects_extension_runners.get(
            project.dir_path, {}
        )

        # Phase 1: query dev_workspace runner (covers all finecode_extension_api actions)
        dev_runner = runners_by_env.get("dev_workspace")
        if (
            dev_runner is not None
            and dev_runner.status == runner_client.RunnerStatus.RUNNING
        ):
            try:
                schemas = await runner_client.get_payload_schemas(dev_runner)
                cache.update(schemas)
            except Exception as exc:
                logger.debug(
                    f"Failed to get payload schemas from dev_workspace runner: {exc}"
                )

        # Phase 2: for actions still None, try the handler env runners
        async def _probe_handler_envs(names: list[str]) -> None:
            for action_name in names:
                action = next(
                    (a for a in collected_project.actions if a.name == action_name),
                    None,
                )
                if action is None:
                    continue
                envs_to_try = {
                    h.env for h in action.handlers if h.env and h.env != "dev_workspace"
                }
                for env_name in envs_to_try:
                    runner = runners_by_env.get(env_name)
                    if (
                        runner is None
                        or runner.status != runner_client.RunnerStatus.RUNNING
                    ):
                        continue
                    try:
                        schemas = await runner_client.get_payload_schemas(runner)
                        if schemas.get(action_name) is not None:
                            cache[action_name] = schemas[action_name]
                            break
                    except Exception as exc:
                        logger.debug(
                            f"Failed to get payload schemas from runner '{env_name}': {exc}"
                        )

        still_missing = [name for name in missing if cache.get(name) is None]
        await _probe_handler_envs(still_missing)

        # A caller that cannot proceed without the schema may ask the WM to start
        # the handler envs first; the run's own gate starts the same envs a moment
        # later, so this only moves that start earlier. Off by default so MCP's
        # startup tool listing never starts every handler env.
        start_runners = params.get("startRunners", False)
        if start_runners and still_missing:
            from finecode.wm_server.config import env_selection
            from finecode.wm_server.config.interpreter_matrix import (
                InvalidInterpreterError,
            )
            from finecode.wm_server.services import run_service
            from finecode.wm_server.services.run_service import run_selection

            run_options = params.get("runOptions") or {}
            try:
                selection = run_selection.selection_for_matrixed_actions(
                    {project.dir_path: still_missing},
                    run_options.get("interpreterSelectors", []),
                    run_options.get("devEnv", "cli"),
                    ws_context,
                )
            except (env_selection.EnvSelectionError, InvalidInterpreterError) as exc:
                # Never validate selectors here: the run validates against
                # every in-scope project and tolerates a selector valid in
                # only one of them, while this fetch sees a single project.
                # The run's own validation raises the real error a moment
                # later; the schemas stay None until then.
                logger.debug(f"Skipping runner start for schema fetch: {exc}")
            else:
                await run_service.start_required_environments(
                    {project.dir_path: still_missing},
                    ws_context,
                    selected_envs_by_project=selection,
                )
                started = run_service.collect_required_envs(
                    {project.dir_path: still_missing},
                    ws_context,
                    selected_envs_by_project=selection,
                )
                ws_context.runner_residency.pin_envs(
                    project.dir_path, started.get(project.dir_path, set())
                )
                await _probe_handler_envs(still_missing)

    # Re-key schemas by the requested source rather than internal action name.
    result_schemas: dict[str, dict | None] = {}
    for source in action_sources:
        name = source_to_name.get(source)
        result_schemas[source] = cache.get(name) if name is not None else None

    return {"schemas": result_schemas}
