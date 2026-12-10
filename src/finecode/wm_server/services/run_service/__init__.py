# Installs this package's implementation into runner.run_dispatch_bridge on import
# (side effect only — nothing here is re-exported). Imported last so the submodules
# it depends on (project_executor, workspace_executor, proxy_utils, exceptions) are
# already initialized. See er_dispatch.py and runner/run_dispatch_bridge.py.
#
# Nothing schedules this install explicitly: it happens because _api_handlers/_helpers
# imports run_service.exceptions at module level, which initializes this package, and
# wm_server imports _api_handlers at startup. An ER's first back-channel call therefore
# always finds the slot filled. Keep that chain intact — breaking it turns ER-initiated
# runs into "no run-dispatch service installed" errors rather than an import failure.
from finecode.wm_server.services.action_meta_cache import (
    resolve_unresolved as resolve_unresolved_metadata,
)

from . import (
    er_dispatch,  # noqa: F401
    separate_final,
)
from .exceptions import ActionRunFailed, StartingEnvironmentsFailed
from .execution_scopes import OrchestrationPolicy
from .project_executor import ProjectExecutor
from .proxy_utils import (
    DevEnv,
    RunActionTrigger,
    RunResultFormat,
    collect_required_envs,
    ensure_action_metadata,
    find_all_projects_with_action,
    run_actions_in_projects,
    run_with_partial_results,
    start_required_environments,
)
from .workspace_executor import WorkspaceExecutor

__all__ = [
    "ActionRunFailed",
    "DevEnv",
    "OrchestrationPolicy",
    "ProjectExecutor",
    "RunActionTrigger",
    "RunResultFormat",
    "StartingEnvironmentsFailed",
    "WorkspaceExecutor",
    "ensure_action_metadata",
    "find_all_projects_with_action",
    "resolve_unresolved_metadata",
    "run_actions_in_projects",
    "run_with_partial_results",
    "separate_final",
    "collect_required_envs",
    "start_required_environments",
]
