"""Slot-final decision for separate-partial-type actions (plan 927, Phase 6b).

Every row of D1.option's order over environments, plus the malformed and
meta-mismatched replies that fail the slot (D4.G7).
"""

from __future__ import annotations

import typing

import pytest

from finecode.wm_server.runner import runner_client
from finecode.wm_server.services.run_service import separate_final
from finecode.wm_server.services.run_service.exceptions import ActionRunFailed


def _env(
    name: str,
    outcome: separate_final.EnvOutcome,
    *,
    output: str | None = "v",
    return_code: int = 0,
) -> separate_final.EnvFinal:
    rbf: dict[str, runner_client.RunActionRawResult] = {}
    if outcome != "none":
        assert output is not None
        rbf = {"json": {"output": output}}
    return separate_final.EnvFinal(
        env_name=name,
        outcome=outcome,
        result_by_format=rbf,
        return_code=return_code,
    )


def _response(
    *,
    separate: bool,
    outcome: separate_final.EnvOutcome | None,
    rbf: dict | None = None,
) -> runner_client.RunActionResponse:
    return runner_client.RunActionResponse(
        result_by_format=typing.cast(dict, rbf or {}),
        return_code=0,
        status="stopped" if outcome == "stop" else "success",
        separate_partial_type=separate,
        final_outcome=outcome,
    )


async def test_single_returned_is_final() -> None:
    slot = separate_final.decide_single_env("a", "p", _env("e", "returned"))
    assert slot.result_by_format == {"json": {"output": "v"}}
    assert slot.return_code == 0
    assert separate_final.slot_result(slot) == {
        "resultByFormat": {"json": {"output": "v"}},
        "returnCode": 0,
    }


async def test_single_stop_is_final() -> None:
    slot = separate_final.decide_single_env("a", "p", _env("e", "stop"))
    assert slot.result_by_format == {"json": {"output": "v"}}


async def test_single_none_fails() -> None:
    with pytest.raises(ActionRunFailed, match="produced no final result"):
        separate_final.decide_single_env("a", "p", _env("e", "none", output=None))


async def test_missing_marker_fails() -> None:
    with pytest.raises(ActionRunFailed, match="without separatePartialType"):
        separate_final.env_final_from_response(
            "e",
            _response(separate=False, outcome=None, rbf={"json": {}}),
            action_name="a",
            project="p",
            is_separate=True,
        )


async def test_unexpected_marker_fails() -> None:
    with pytest.raises(ActionRunFailed, match="not marked as a separate"):
        separate_final.env_final_from_response(
            "e",
            _response(separate=True, outcome="returned", rbf={"json": {}}),
            action_name="a",
            project="p",
            is_separate=False,
        )


async def test_missing_outcome_fails() -> None:
    with pytest.raises(ActionRunFailed, match="without a finalOutcome"):
        separate_final.env_final_from_response(
            "e",
            _response(separate=True, outcome=None, rbf={"json": {}}),
            action_name="a",
            project="p",
            is_separate=True,
        )


async def test_result_typed_reply_passes_through() -> None:
    assert (
        separate_final.env_final_from_response(
            "e",
            _response(separate=False, outcome=None, rbf={"json": {}}),
            action_name="a",
            project="p",
            is_separate=False,
        )
        is None
    )


@pytest.mark.parametrize(
    "envs",
    [
        [_env("a", "returned", output="x"), _env("b", "returned", output="y")],
        [_env("a", "stop", output="s"), _env("b", "returned", output="y")],
        [_env("a", "returned", output="x"), _env("b", "none", output=None)],
    ],
    ids=["merge", "stop-wins", "none-ignored"],
)
async def test_multi_env_order(
    envs: list[separate_final.EnvFinal],
) -> None:
    """Two stops fail; one stop wins; returned values merge in env order."""
    merged: list[list[dict]] = []

    async def _merge(
        raws: list[dict[str, typing.Any]],
    ) -> dict[str, runner_client.RunActionRawResult]:
        merged.append(raws)
        return {"json": {"output": "+".join(r["output"] for r in raws)}}

    slot = await separate_final.decide_env_finals("a", "p", envs, merge_results=_merge)
    first_stop = next((e for e in envs if e.outcome == "stop"), None)
    if first_stop is not None:
        assert slot.result_by_format == first_stop.result_by_format
        assert merged == []
    elif len([e for e in envs if e.outcome == "returned"]) > 1:
        assert merged == [[{"output": "x"}, {"output": "y"}]]
        assert slot.result_by_format == {"json": {"output": "x+y"}}
    else:
        assert slot.result_by_format == {"json": {"output": "x"}}


async def test_two_stops_fail() -> None:
    with pytest.raises(ActionRunFailed, match="at most once"):
        await separate_final.decide_env_finals(
            "a",
            "p",
            [_env("a", "stop", output="x"), _env("b", "stop", output="y")],
        )


async def test_all_none_fails() -> None:
    with pytest.raises(ActionRunFailed, match="produced no final result"):
        await separate_final.decide_env_finals(
            "a", "p", [_env("a", "none", output=None)]
        )
