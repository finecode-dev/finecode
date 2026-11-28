"""Decide a separate-partial-type slot's final result from its env outcomes.

A slot is one action in one project. Every environment that ran it reports
one outcome — ``"stop"``, ``"returned"`` or ``"none"`` — and this module
applies ADR-0189's outcome order over them (ADR-0191 rule 5): errors fail,
two or more stops fail, one stop wins, one or more returned values are used
as is or merged in environment order, and all-``"none"`` fails. The callers
feed it one decided outcome per environment; they never merge a partial into
a final here.
"""

from __future__ import annotations

import collections.abc
import dataclasses
import pathlib
import typing
from typing import Any

from finecode.wm_server import context, domain
from finecode.wm_server.runner import _internal_client_types, runner_client
from finecode.wm_server.services.run_service.exceptions import ActionRunFailed

EnvOutcome = typing.Literal["stop", "returned", "none"]


@dataclasses.dataclass
class EnvFinal:
    """One environment's decided outcome for a separate-type slot."""

    env_name: str
    outcome: EnvOutcome
    result_by_format: dict[str, runner_client.RunActionRawResult]
    return_code: int


@dataclasses.dataclass
class SlotFinal:
    """The decided final result of one slot."""

    result_by_format: dict[str, runner_client.RunActionRawResult]
    return_code: int


class SlotResult(typing.TypedDict):
    """The response entry ``results[project][actionSource]``."""

    resultByFormat: dict[str, object]
    returnCode: int


def slot_result(final: SlotFinal) -> SlotResult:
    """Shape a decided final for a response ``results`` entry."""
    return {
        "resultByFormat": dict(final.result_by_format),
        "returnCode": final.return_code,
    }


def _none_error(action_name: str) -> ActionRunFailed:
    return ActionRunFailed(
        f"Action '{action_name}' produced no final result: no handler returned "
        "a value and the run did not stop"
    )


def env_final_from_response(
    env_name: str,
    response: runner_client.RunActionResponse | runner_client.RunHandlersResponse,
    *,
    action_name: str,
    project: str,
    is_separate: bool,
) -> EnvFinal | None:
    """Read one environment's outcome, or ``None`` for a result-typed action.

    A reply without ``separatePartialType``/``finalOutcome`` for a marked
    action — or with them for an action whose metadata says otherwise — fails
    the slot. A reply with no outcome for a marked action fails too.
    """
    marked = response.separate_partial_type
    if is_separate and not marked:
        raise ActionRunFailed(
            f"Action '{action_name}' in project '{project}' is marked as a "
            f"separate-partial-type action but env '{env_name}' replied without "
            "separatePartialType/finalOutcome"
        )
    if not is_separate and marked:
        raise ActionRunFailed(
            f"Action '{action_name}' in project '{project}' is not marked as a "
            f"separate-partial-type action but env '{env_name}' replied with "
            "separatePartialType/finalOutcome"
        )
    if not is_separate:
        return None
    outcome = response.final_outcome
    if outcome is None:
        raise ActionRunFailed(
            f"Action '{action_name}' in project '{project}' replied without "
            f"a finalOutcome for env '{env_name}'"
        )
    return EnvFinal(
        env_name=env_name,
        outcome=outcome,
        result_by_format=dict(response.result_by_format),
        return_code=response.return_code,
    )


def decide_single_env(action_name: str, project: str, env: EnvFinal) -> SlotFinal:
    """Decide a slot that ran in one environment (or one deciding segment)."""
    _ = project
    if env.outcome == "none":
        raise _none_error(action_name)
    return SlotFinal(
        result_by_format=dict(env.result_by_format),
        return_code=env.return_code,
    )


async def decide_env_finals(
    action_name: str,
    project: str,
    envs: list[EnvFinal],
    *,
    merge_results: (
        collections.abc.Callable[
            [list[dict[str, Any]]],
            collections.abc.Awaitable[dict[str, runner_client.RunActionRawResult]],
        ]
        | None
    ) = None,
) -> SlotFinal:
    """Apply ADR-0189's outcome order over one slot's environments, in order."""
    stops = [env for env in envs if env.outcome == "stop"]
    if len(stops) > 1:
        raise ActionRunFailed(
            f"Action '{action_name}' in project '{project}' stopped "
            f"{len(stops)} times: a separate-partial-type slot must stop at most once"
        )
    if stops:
        only = stops[0]
        return SlotFinal(
            result_by_format=dict(only.result_by_format),
            return_code=only.return_code,
        )
    returned = [env for env in envs if env.outcome == "returned"]
    if not returned:
        raise _none_error(action_name)
    if len(returned) == 1:
        only = returned[0]
        return SlotFinal(
            result_by_format=dict(only.result_by_format),
            return_code=only.return_code,
        )
    if merge_results is None:
        raise ActionRunFailed(
            f"Action '{action_name}' in project '{project}' needs several "
            "returned values merged but no merge runner is available"
        )
    json_values: list[dict[str, Any]] = []
    for env in returned:
        json_value = env.result_by_format.get("json")
        if not isinstance(json_value, dict):
            raise ActionRunFailed(
                f"Action '{action_name}' in project '{project}' has no json "
                f"result to merge for env '{env.env_name}'"
            )
        json_values.append(json_value)
    merged = await merge_results(json_values)
    return_code = 0
    for env in returned:
        return_code |= env.return_code
    return SlotFinal(result_by_format=dict(merged), return_code=return_code)


def select_merge_runner(
    ws_context: context.WorkspaceContext,
    project_path: pathlib.Path,
    env_names: list[str],
) -> runner_client.ExtensionRunnerInfo | None:
    """A running ER of one of the handler envs, in environment order."""
    runners_by_env = ws_context.ws_projects_extension_runners.get(project_path, {})
    for env_name in env_names:
        candidate = runners_by_env.get(env_name)
        if (
            candidate is not None
            and candidate.status == runner_client.RunnerStatus.RUNNING
        ):
            return candidate
    return None


async def merge_with_runner(
    ws_context: context.WorkspaceContext,
    project_path: pathlib.Path,
    action_name: str,
    env_names: list[str],
    result_formats: list[runner_client.RunResultFormat],
    results: list[dict[str, Any]],
) -> _internal_client_types.ResultByFormat:
    """Merge returned values through a running ER of one of the handler envs."""
    runner = select_merge_runner(ws_context, project_path, env_names)
    if runner is None:
        raise ActionRunFailed(
            f"Cannot merge results for separate-partial-type action '{action_name}' "
            f"in project '{project_path}': no runner is in RUNNING status among "
            f"the handler envs {env_names}"
        )
    try:
        return await runner_client.merge_results(
            runner=runner,
            action_name=action_name,
            results=results,
            result_formats=result_formats,
        )
    except runner_client.BaseRunnerRequestException as exc:
        raise ActionRunFailed(
            f"merge_results failed for {action_name}: {exc.message}"
        ) from exc


def is_separate_action(action: domain.Action | None) -> bool:
    """Whether the slot's action carries a separate partial type."""
    return action is not None and action.separate_partial_type
