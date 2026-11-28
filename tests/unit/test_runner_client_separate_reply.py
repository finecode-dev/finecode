"""Runner-client handling of separate-partial-type replies (plan 927, Phase 6a).

A reply carrying ``finalOutcome`` returns normally even with ``status``
``"stopped"``; a ``"stopped"`` reply without one still raises
``ActionRunStopped`` as today.
"""

from __future__ import annotations

import pathlib
import typing

import pytest

from finecode.wm_server import testing as wm_testing
from finecode.wm_server.runner import _internal_client_types, runner_client


def _run_response(
    *,
    status: str | None,
    result_by_format: dict | None = None,
    separate: bool = False,
    outcome: typing.Literal["stop", "returned", "none"] | None = None,
) -> _internal_client_types.ErRunActionResponse:
    return _internal_client_types.ErRunActionResponse(
        id=1,
        jsonrpc="2.0",
        result=_internal_client_types.ErRunActionResult(
            return_code=0,
            result_by_format=result_by_format,
            status=status,
            separate_partial_type=separate,
            final_outcome=outcome,
        ),
    )


def _handlers_response(
    *,
    status: str | None,
    result_by_format: dict | None = None,
    separate: bool = False,
    outcome: typing.Literal["stop", "returned", "none"] | None = None,
) -> _internal_client_types.ErRunHandlersResponse:
    return _internal_client_types.ErRunHandlersResponse(
        id=1,
        jsonrpc="2.0",
        result=_internal_client_types.ErRunHandlersResult(
            status=status,
            result={},
            result_by_format=result_by_format,
            return_code=0,
            separate_partial_type=separate,
            final_outcome=outcome,
        ),
    )


async def _call(method: str, runner: runner_client.ExtensionRunnerInfo) -> typing.Any:
    if method == "run_action":
        return await runner_client.run_action(
            runner=runner, action_name="test_action", params={}, child_stops=None
        )
    return await runner_client.run_handlers(
        runner=runner,
        action_name="test_action",
        handler_names=["h"],
        child_stops=None,
    )


@pytest.mark.parametrize("method", ["run_action", "run_handlers"])
async def test_stopped_with_final_outcome_returns(
    tmp_path: pathlib.Path, method: str
) -> None:
    """A ``stopped`` reply with ``finalOutcome`` returns instead of raising."""
    client = wm_testing.FakeErClient()
    runner = wm_testing.make_running_runner(working_dir_path=tmp_path, client=client)
    if method == "run_action":
        client.configure_response(
            _run_response(
                status="stopped",
                result_by_format={"json": {"output": "s"}},
                separate=True,
                outcome="stop",
            )
        )
    else:
        client.configure_response(
            _handlers_response(
                status="stopped",
                result_by_format={"json": {"output": "s"}},
                separate=True,
                outcome="stop",
            )
        )
    response = await _call(method, runner)
    assert response.separate_partial_type is True
    assert response.final_outcome == "stop"
    assert response.status == "stopped"


@pytest.mark.parametrize("method", ["run_action", "run_handlers"])
async def test_stopped_without_final_outcome_raises(
    tmp_path: pathlib.Path, method: str
) -> None:
    """A ``stopped`` reply without ``finalOutcome`` raises as today."""
    client = wm_testing.FakeErClient()
    runner = wm_testing.make_running_runner(working_dir_path=tmp_path, client=client)
    if method == "run_action":
        client.configure_response(_run_response(status="stopped"))
    else:
        client.configure_response(_handlers_response(status="stopped"))
    with pytest.raises(runner_client.ActionRunStopped):
        await _call(method, runner)
