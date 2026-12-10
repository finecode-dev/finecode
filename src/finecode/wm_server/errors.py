"""Workspace Manager error hierarchy.

All WM-domain exceptions are defined here.  Raise these from WM code;
catch them at layer boundaries (services → API handlers, API handlers → LSP/MCP).

Hierarchy
---------
WmError
├── ProjectError
│   ├── FileNotInWorkspaceError
│   └── FileHasNoActionError
├── ConfigurationError
│   └── PresetPackageNotInstalledError
├── ActionError
│   ├── ActionNotFoundError
│   ├── ActionRunFailed
│   │   └── RunnerStartFailed
│   ├── ActionCancelledError
│   └── ActionNotResolvableError
├── InternalError
├── RunnerError
│   ├── StartingEnvironmentsFailed
│   └── RunnerNotFoundError
└── KnowledgeError
    └── FactsNotExtractedError
"""

from __future__ import annotations

import pathlib


class WmError(Exception):
    """Base class for all Workspace Manager errors."""


# ---------------------------------------------------------------------------
# Project errors
# ---------------------------------------------------------------------------


class ProjectError(WmError):
    """Error related to project discovery or lifecycle."""


class FileNotInWorkspaceError(ProjectError):
    """A file path does not belong to any project in the workspace."""


class FileHasNoActionError(ProjectError):
    """The file belongs to projects in the workspace, but none of them defines
    the requested action."""


# ---------------------------------------------------------------------------
# Configuration errors
# ---------------------------------------------------------------------------


class ConfigurationError(WmError):
    """A project or workspace configuration is invalid or cannot be resolved."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class PresetPackageNotInstalledError(ConfigurationError):
    """A required preset package is not installed in the execution environment."""


# ---------------------------------------------------------------------------
# Action errors
# ---------------------------------------------------------------------------


class ActionError(WmError):
    """Error related to action dispatch or execution."""


class ActionNotFoundError(ActionError):
    """The requested action is not defined in the project."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ActionRunFailed(ActionError):
    """Action execution failed in the Extension Runner."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class RunnerStartFailed(ActionRunFailed):
    """A runner failed to start for one item of a run."""

    def __init__(
        self, message: str, *, project_path: pathlib.Path, env_name: str
    ) -> None:
        super().__init__(message)
        self.project_path = project_path
        self.env_name = env_name


class ActionCancelledError(ActionError):
    """Action execution was cancelled rather than failing — either a
    downstream dependency the handler relies on cancelled an in-flight
    operation, or the handler itself decided to abort. This is an expected,
    benign outcome during normal operation, not an error, and must not be
    logged or surfaced as one.

    Distinct from the IDE/WM-client cancelling its own outstanding request
    via `$/cancelRequest` — that case never becomes a named exception; it
    is handled via real `asyncio.CancelledError`/task cancellation inside
    finecode_jsonrpc's transport layer.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ActionNotResolvableError(ActionError):
    """Action metadata could not be resolved from any of its configured handler environments.

    Raised when all handler envs for an action have been tried (including auto
    prepare-envs repair) and none could import the action class.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# ---------------------------------------------------------------------------
# Runner errors
# ---------------------------------------------------------------------------


class InternalError(WmError):
    """An unexpected internal inconsistency in WM state or the WM–ER protocol.

    Raised when the WM encounters a condition that should never occur during
    normal operation (e.g. the ER asks about a project the WM doesn't know).
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class RunnerError(WmError):
    """Error related to Extension Runner lifecycle."""


class StartingEnvironmentsFailed(RunnerError):
    """One or more execution environments failed to start."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class RunnerNotFoundError(RunnerError):
    """The workspace has no runner for the requested project or environment.

    The target does not exist, so the operation was not attempted at all —
    distinct from a runner that exists and failed to start.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# ---------------------------------------------------------------------------
# Knowledge errors
# ---------------------------------------------------------------------------


class KnowledgeError(WmError):
    """Error related to the WM-owned knowledge store."""


class FactsNotExtractedError(KnowledgeError):
    """No fact file exists yet, so the WM has no store to hold.

    Distinct from an unreadable or corrupt one: nothing is wrong, the
    data extraction simply has not run. The caller's response is to
    run it, which is why this is not an ``InternalError``.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
