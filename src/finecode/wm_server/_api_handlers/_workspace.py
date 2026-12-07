"""Workspace and project API handlers."""

from __future__ import annotations

import asyncio
import pathlib
import sys

from loguru import logger

from finecode.wm_server import context, domain
from finecode.wm_server._api_handlers._helpers import (
    _find_project_by_path,
    _project_to_dict,
)
from finecode.wm_server.runner import wm_bridge
from finecode_common import env_layout


async def _handle_list_projects(
    params: dict | None, ws_context: context.WorkspaceContext
) -> list[dict]:
    """List all projects. Params: {}. Result: [{name, path, status}]."""
    return [_project_to_dict(p) for p in ws_context.ws_projects.values()]


async def _handle_get_workspace_packages(
    params: dict | None, ws_context: context.WorkspaceContext
) -> dict:
    """Return workspace packages as name → {dir, wheel, editable}.

    Result: ``{"packages": {"pkg_name": {"dir": "/abs/path", "wheel": null, "editable": true}}}``
    """
    return {"packages": ws_context.workspace_packages_wire()}


async def _handle_get_project_raw_config(
    params: dict | None, ws_context: context.WorkspaceContext
) -> dict:
    """Return the resolved raw config for a project by path.

    Params: ``{"project": "/abs/path/to/project"}``
    Result: ``{"rawConfig": {...}}``
    """
    params = params or {}
    project_path = params.get("project")
    if not project_path:
        raise ValueError("project parameter is required")

    project = _find_project_by_path(ws_context, project_path)
    if project is None:
        raise ValueError(f"Project '{project_path}' not found")

    dir_path = project.dir_path
    if project.status == domain.ProjectStatus.CONFIG_VALID:
        from finecode.wm_server.services import project_resolution_service

        try:
            outcome = await project_resolution_service.ensure_projects_resolved(
                [dir_path], ws_context
            )
            outcome.require([dir_path])
        except project_resolution_service.ProjectResolutionFailed as exc:
            raise ValueError(exc.message) from exc

    raw_config = ws_context.ws_projects_raw_configs.get(dir_path, {})
    return {"rawConfig": raw_config}


async def _handle_find_project_for_file(
    params: dict, ws_context: context.WorkspaceContext
) -> dict:
    """Return project directory path containing a given file.

    It finds the *nearest* project in the
    workspace that actually "uses finecode" (i.e. has a valid config).  The
    project is determined purely based on path containment.

    **Params:** ``{"filePath": "/abs/path/to/file"}``
    **Result:** ``{"project": "/abs/path/to/project"}`` or ``{"project": null}`` if
    the file does not belong to any suitable project.
    """

    file_path = pathlib.Path(params["filePath"])

    # iterate over known projects in reverse-sorted order so that nested/child
    # projects are considered before their parents.  This mirrors the behaviour
    # in ``find_project_with_action_for_file`` but without any action-specific
    # checks.
    sorted_dirs = list(ws_context.ws_projects.keys())
    # reverse sort by path (string) ensures children come first
    sorted_dirs.sort(reverse=True)

    for project_dir in sorted_dirs:
        if file_path.is_relative_to(project_dir):
            project = ws_context.ws_projects[project_dir]
            if project.status == domain.ProjectStatus.CONFIG_VALID:
                return {"project": str(project.dir_path)}
            # skip projects that aren't using finecode
            continue

    # not in any project or none of the containing projects are CONFIG_VALID
    return {"project": None}


async def _handle_add_dir(
    params: dict | None, ws_context: context.WorkspaceContext
) -> dict:
    """Add a workspace directory. Discovers projects, reads configs, starts runners.

    Params:
      dir_path: str - absolute path to the workspace directory
      start_runners: bool - whether to start extension runners (default true).
        When false, configs are read and actions collected without starting any
        runners. Useful when runner environments may not exist yet (e.g. before
        running prepare-envs).
      projects: list[str] | null - optional list of project paths (absolute) to initialize.
        Projects not in this list are discovered but not config-initialized or
        started. Omit (or pass null) to initialize all projects.
        Calling add_dir again for the same dir with a different filter (or no
        filter) will initialize the previously skipped projects.
      initialize_all_handlers: bool - whether to eagerly initialize all action handlers
        when starting runners (default true). When false, handlers are not initialized
        during runner startup and will be initialized on demand.
    """
    from finecode.wm_server.config import collect_actions, read_configs
    from finecode.wm_server.runner import runner_manager

    logger.trace(f"Add ws dir: {params}")

    # ── Phase 1: fast, under global lock ────────────────────────────────────────
    # Dir tracking, filesystem scan, and deciding which projects need work.
    # read_projects_in_dir has no awaits inside, so the global lock is never
    # yielded during this phase.
    async with ws_context.workspace_state_lock:
        params = params or {}
        dir_path = pathlib.Path(params["dirPath"])
        start_runners: bool = params.get("startRunners", True)
        # another workspace of the same layout refuses first,
        # then a broken or foreign managed declaration refuses
        # before the dir is tracked, so no runner ever starts from it.
        try:
            env_layout.refuse_other_workspace(dir_path, pathlib.Path(sys.prefix))
        except env_layout.DeclarationRefused as exc:
            raise ValueError(f"{exc.case}: {exc.message}") from None
        try:
            env_layout.find_layout(dir_path)
        except env_layout.DeclarationRefused as exc:
            raise ValueError(f"{exc.case}: {exc.message}") from None
        initialize_all_handlers: bool = params.get("initializeAllHandlers", True)
        projects_filter: set[str] | None = (
            set(params["projects"]) if params.get("projects") else None
        )
        logger.trace(f"Add ws dir: {dir_path}")

        is_new_dir = dir_path not in ws_context.ws_dirs_paths
        if is_new_dir:
            ws_context.ws_dirs_paths.append(dir_path)
            await read_configs.read_projects_in_dir(dir_path, ws_context)
            ws_context.ws_workspace_packages = read_configs.resolve_workspace_packages(
                ws_context
            )

        # Projects in this dir that haven't been config-initialized yet, covering
        # both newly discovered projects and ones filtered out by a previous call.
        projects_to_init = [
            p
            for p in ws_context.ws_projects.values()
            if p.dir_path.is_relative_to(dir_path)
            and p.dir_path not in ws_context.ws_projects_raw_configs
        ]

        if projects_filter is not None:
            projects_to_init = [
                p for p in projects_to_init if str(p.dir_path) in projects_filter
            ]

        # Claim per-project initialization locks before releasing the global lock.
        # acquire() on a freshly created, uncontested Lock completes without yielding,
        # so we don't give up the global lock here.  Any concurrent addDir that enters
        # Phase 1 after us will find these locks already taken and skip those projects.
        claimed_projects: list[domain.Project] = []
        wait_for_locks: list[asyncio.Lock] = []
        for project in projects_to_init:
            init_lock = ws_context.project_init_locks.get(project.dir_path)
            if init_lock is None:
                init_lock = asyncio.Lock()
                ws_context.project_init_locks[project.dir_path] = init_lock
            if not init_lock.locked():
                await init_lock.acquire()  # uncontested → no yield
                claimed_projects.append(project)
            else:
                # Another concurrent addDir is initializing this project.
                # Record the lock so we can wait for it outside the global lock.
                wait_for_locks.append(init_lock)
        projects_to_init = claimed_projects

        # Also wait for projects that already have raw configs but whose init lock
        # is still held — this means another addDir has read their config but
        # hasn't finished starting runners yet (Phase 2 in progress).  Without
        # this check, we'd return before those projects become CollectedProjects.
        already_configured = [
            p
            for p in ws_context.ws_projects.values()
            if p.dir_path.is_relative_to(dir_path)
            and p.dir_path in ws_context.ws_projects_raw_configs
        ]
        if projects_filter is not None:
            already_configured = [
                p for p in already_configured if str(p.dir_path) in projects_filter
            ]
        for project in already_configured:
            init_lock = ws_context.project_init_locks.get(project.dir_path)
            if init_lock is not None and init_lock.locked():
                wait_for_locks.append(init_lock)

        if not projects_to_init and not wait_for_locks:
            return {"projects": []}

    # ── Phase 2: slow, global lock released ──────────────────────────────────
    # Config reading and runner startup happen here, protected only by the
    # per-project locks claimed above.  Unrelated projects and other operations
    # (removeDir, startRunners for different projects) can now proceed concurrently.

    if not projects_to_init:
        # We claimed nothing, but other concurrent addDir calls are initializing
        # our projects.  Wait for them to finish before returning so that callers
        # (e.g. the MCP server's list_tools) see fully-initialized CollectedProject
        # instances immediately after add_dir returns.
        for lock in wait_for_locks:
            async with lock:
                pass  # wait until the lock is released by the owner
        return {"projects": []}

    try:
        for project in projects_to_init:
            read_configs.read_project_config(project=project, ws_context=ws_context)

        if not start_runners:
            # Collect actions directly from raw config without needing runners.
            from finecode.wm_server.config import config_models

            for project in projects_to_init:
                if project.status == domain.ProjectStatus.CONFIG_VALID:
                    try:
                        collect_actions.collect_project(
                            project_path=project.dir_path,
                            ws_context=ws_context,
                            presets_resolved=False,
                        )
                    except config_models.ConfigurationError as exc:
                        logger.warning(
                            f"Failed to collect actions for {project.name}: {exc.message}"
                        )
            return {"projects": [_project_to_dict(p) for p in projects_to_init]}

        from finecode.wm_server.services import runner_start_service

        try:
            await runner_start_service.start_runners_with_auto_prepare(
                projects=projects_to_init,
                ws_context=ws_context,
                initialize_all_handlers=initialize_all_handlers,
            )
        except runner_manager.RunnerFailedToStart as exc:
            wm_bridge.handlers().notify_all_clients(
                "server/userMessage",
                {
                    "message": f"Starting runners failed: {exc.message}",
                    "type": "ERROR",
                },
            )
            raise

        return {"projects": [_project_to_dict(p) for p in projects_to_init]}
    finally:
        for project in projects_to_init:
            lock = ws_context.project_init_locks.get(project.dir_path)
            if lock is not None and lock.locked():
                lock.release()


async def _handle_reload_config(
    params: dict | None, ws_context: context.WorkspaceContext
) -> dict:
    """Make the configuration on disk take effect for a project or the workspace.

    Params: ``{"project": "/abs/path", "allProjects": false, "rescan": false,
    "killInFlightRuns": false}`` — exactly one of ``project`` and ``allProjects``
    (ADR-0078). ``rescan`` walks the workspace directories again first, so projects
    created since startup are picked up. ``killInFlightRuns`` accepts that the
    recovery kills whatever the project's runners are executing.
    Result: ``{"projects": [{"project", "status", "actionsAdded", "actionsRemoved"}]}``
    — one entry per target project; a project that could not be recovered carries
    ``"status": "failed"`` and an ``error``, and one that was not attempted because a
    run is in flight carries ``"status": "refused"`` with the runs it is waiting on.

    Raises:
        ValueError: the target is unstated or doubly stated.
    """
    from finecode.wm_server.services import config_reload_service

    params = params or {}
    project = params.get("project")
    all_projects = params.get("allProjects", False)
    rescan = params.get("rescan", False)
    kill_in_flight_runs = params.get("killInFlightRuns", False)

    results = await config_reload_service.reload_config(
        ws_context,
        project_dir=pathlib.Path(project) if project is not None else None,
        all_projects=all_projects,
        rescan=rescan,
        kill_in_flight_runs=kill_in_flight_runs,
    )
    return {"projects": results}


async def _handle_remove_dir(
    params: dict | None, ws_context: context.WorkspaceContext
) -> dict:
    """Remove a workspace directory. Stops runners, removes affected projects."""
    from finecode.wm_server.runner import runner_manager

    params = params or {}
    dir_path = pathlib.Path(params["dirPath"])
    logger.trace(f"Remove ws dir: {dir_path}")

    async with ws_context.workspace_state_lock:
        ws_context.ws_dirs_paths.remove(dir_path)

        for project_dir in list(ws_context.ws_projects.keys()):
            if not project_dir.is_relative_to(dir_path):
                continue

            # Keep if the project is also under another remaining ws_dir.
            keep = any(project_dir.is_relative_to(d) for d in ws_context.ws_dirs_paths)
            if keep:
                continue

            runners = ws_context.ws_projects_extension_runners.get(project_dir, {})
            for runner in runners.values():
                await runner_manager.stop_extension_runner(
                    runner=runner, ws_context=ws_context
                )
            del ws_context.ws_projects[project_dir]
            ws_context.ws_projects_raw_configs.pop(project_dir, None)
            ws_context.project_resolution_failures.pop(project_dir, None)

    return {}


async def _handle_list_actions(
    params: dict | None, ws_context: context.WorkspaceContext
) -> dict:
    """List available actions, optionally filtered by project path(s) or names.

    Params: ``{"project": "/abs/path"}``, ``{"projects": [...]}`` or
    ``{"names": [...]}`` — ``project`` and ``projects`` are mutually exclusive;
    ``names`` filters the listing by action name in every mode.
    Result: ``{"actions": [...], "unresolvedProjects": [{"project", "error"}]}`` —
    ``unresolvedProjects`` is always present, ``[]`` when everything resolved.
    """
    from finecode.wm_server.services import project_resolution_service, run_service

    params = params or {}
    project_filter = params.get("project")
    project_names: list[str] | None = params.get("projects")
    names: list[str] | None = params.get("names")

    if project_filter is not None and project_names is not None:
        raise ValueError("pass project or projects, not both")

    if project_names is not None:
        paths = [pathlib.Path(p) for p in project_names]
        try:
            projects = (
                await project_resolution_service.ensure_projects_resolved(
                    paths, ws_context
                )
            ).require(paths)
        except project_resolution_service.ProjectResolutionFailed as exc:
            raise ValueError(exc.message) from exc
        unresolved: list[dict] = []
    elif project_filter is not None:
        path = pathlib.Path(project_filter)
        try:
            projects = (
                await project_resolution_service.ensure_projects_resolved(
                    [path], ws_context
                )
            ).require([path])
        except project_resolution_service.ProjectResolutionFailed as exc:
            raise ValueError(exc.message) from exc
        unresolved = []
    elif names is not None:
        hosting = await project_resolution_service.resolve_hosting_projects(
            names, "name", ws_context, opportunistic=True
        )
        projects = list(hosting.outcome.resolved.values())
        unresolved = (
            [
                {"project": str(p), "error": reason}
                for p, reason in hosting.outcome.failed.items()
            ]
            if not hosting.root_only
            else []
        )
    else:
        outcome = await project_resolution_service.ensure_all_projects_resolved(
            ws_context
        )
        projects = list(outcome.resolved.values())
        unresolved = [
            {"project": str(p), "error": reason} for p, reason in outcome.failed.items()
        ]

    actions = []
    for project in projects:
        targets = [
            a
            for a in project.actions
            if (names is None or a.name in names)
            and a.handlers
            and a.canonical_source is None
        ]
        if targets:
            try:
                await run_service.resolve_unresolved_metadata(
                    project, ws_context, actions=targets
                )
            except Exception as exc:
                logger.debug(
                    f"actions/list: could not resolve metadata in {project.dir_path}: {exc}"
                )
        for action in project.actions:
            if names is not None and action.name not in names:
                continue
            if action.canonical_source is None and action.handlers:
                logger.debug(
                    f"actions/list: could not resolve metadata for {action.source!r} "
                    f"in {project.dir_path}"
                )
            actions.append(
                {
                    "name": action.name,
                    "source": action.source,
                    "canonicalSource": action.canonical_source,
                    "scope": action.scope.value if action.scope is not None else None,
                    "project": str(project.dir_path),
                    "handlers": [
                        {"name": h.name, "source": h.source, "env": h.env}
                        for h in action.handlers
                    ],
                }
            )
    return {"actions": actions, "unresolvedProjects": unresolved}


async def _handle_prepare_envs(
    params: dict | None, ws_context: context.WorkspaceContext
) -> dict:
    """Prepare all virtual environments for the workspace.

    Params:
      dirPath: str - absolute path to the workspace root directory
      recreate: bool - delete and recreate the venvs this run covers (default false)
      envNames: list[str] | null - limit create and install to these env names
      projectNames: list[str] | null - limit to these projects
      devEnv: str - active dev-env, used to resolve each matrix env's
        config-declared default interpreter subset (default "cli")
      workspacePackagesMode: "editable" | "wheel" | null - override how
        workspace packages are installed (default: resolved from config)
    Result: {}
    """
    from finecode.wm_server.services.prepare_envs_service import (
        PrepareEnvsFailed,
        prepare_envs,
    )

    params = params or {}
    dir_path_str = params.get("dirPath")
    if not dir_path_str:
        raise ValueError("dirPath parameter is required")
    try:
        env_layout.refuse_other_workspace(
            pathlib.Path(dir_path_str), pathlib.Path(sys.prefix)
        )
    except env_layout.DeclarationRefused as exc:
        raise ValueError(f"{exc.case}: {exc.message}") from None
    recreate: bool = params.get("recreate", False)
    env_names: list[str] | None = params.get("envNames")
    project_names: list[str] | None = params.get("projectNames")
    dev_env: str = params.get("devEnv", "cli")
    workspace_packages_mode: str | None = params.get("workspacePackagesMode")

    try:
        await prepare_envs(
            ws_context=ws_context,
            workdir_path=pathlib.Path(dir_path_str),
            recreate=recreate,
            env_names=env_names,
            project_names=project_names,
            dev_env=dev_env,
            workspace_packages_mode=workspace_packages_mode,
        )
    except PrepareEnvsFailed as exc:
        raise ValueError(exc.message) from exc
    return {}
