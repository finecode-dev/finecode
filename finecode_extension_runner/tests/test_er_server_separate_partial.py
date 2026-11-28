"""Wire replies for separate-type actions (plan 927, Phase 4.1).

A separate-type ``actions/run`` or ``actions/runHandlers`` reply carries the
decided outcome beside the final value: ``separatePartialType`` and
``finalOutcome``. Result-typed replies stay byte-identical to today.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from finecode_extension_api import code_action

from finecode_extension_runner import context, er_server, er_wal
from finecode_extension_runner import partial_result_sender as prs_module
from finecode_extension_runner._services import run_action as run_action_service
from finecode_extension_runner.testing import Session, handler_test_session


@dataclasses.dataclass
class _Delta(code_action.RunActionPartialResult):
    text: str = ""

    def update(self, other: code_action.RunActionPartialResult) -> None:
        if isinstance(other, _Delta):
            self.text += other.text

    def to_text(self) -> str:
        return self.text


@dataclasses.dataclass
class _Out(code_action.RunActionResult):
    output: str = ""

    def update(self, other: code_action.RunActionResult) -> None:
        if isinstance(other, _Out):
            self.output += other.output

    def to_text(self) -> str:
        return self.output


class _Payload(code_action.RunActionPayload): ...


class _Context(code_action.RunActionContext[_Payload]): ...


class _SeparateAction(code_action.Action[_Payload, _Context, _Out]):
    PAYLOAD_TYPE = _Payload
    RUN_CONTEXT_TYPE = _Context
    RESULT_TYPE = _Out
    PARTIAL_RESULT_TYPE = _Delta


class _ResultAction(code_action.Action[_Payload, _Context, _Out]):
    PAYLOAD_TYPE = _Payload
    RUN_CONTEXT_TYPE = _Context
    RESULT_TYPE = _Out


async def _return_large(payload: _Payload, run_context: _Context) -> _Out:
    _ = payload, run_context
    return _Out(output="x" * (5 * 1024 * 1024))


@dataclasses.dataclass
class _FancyDelta(_Delta):
    extra: str = ""


class _SubAction(code_action.Action[_Payload, _Context, _Out]):
    PAYLOAD_TYPE = _Payload
    RUN_CONTEXT_TYPE = _Context
    RESULT_TYPE = _Out
    PARTIAL_RESULT_TYPE = _FancyDelta


_CHECK_FLAG: list[str] = []


async def _flag_handler(payload: _Payload, run_context: _Context) -> _Out:
    _ = payload, run_context
    _CHECK_FLAG.append("ran")
    return _Out(output="flag")


async def _send_then_return(payload: _Payload, run_context: _Context) -> _Out:
    _ = payload
    await run_context.partial_result_sender.send(_Delta(text="p"))
    return _Out(output="value")


async def _stop_with_value(payload: _Payload, run_context: _Context) -> None:
    _ = payload, run_context
    raise code_action.StopActionRunWithResult(_Out(output="stop-value"))


async def _send_only(payload: _Payload, run_context: _Context) -> None:
    _ = payload
    await run_context.partial_result_sender.send(_Delta(text="p"))


async def _return_result_typed(payload: _Payload, run_context: _Context) -> _Out:
    _ = payload
    await run_context.partial_result_sender.send(_Out(output="p"))
    return _Out(output="v")


def _action_config(
    action: type[code_action.Action[Any, Any, Any]],
    handlers: list[Callable[..., Any]],
) -> dict[str, dict[str, Any]]:
    action_name = action.__name__
    return {
        action_name: {
            "source": f"{action.__module__}.{action.__qualname__}",
            "handlers": [
                {
                    "name": f"handler{i}",
                    "source": f"{handler.__module__}.{handler.__qualname__}",
                }
                for i, handler in enumerate(handlers)
            ],
        }
    }


def _run_params(
    action: type[code_action.Action[Any, Any, Any]],
    *,
    token: str | None = None,
    formats: list[str] | None = None,
    check: Any = None,
) -> dict[str, Any]:
    options: dict[str, Any] = {
        "runId": "test-run-id",
        "meta": {"trigger": "system", "devEnv": "ci"},
    }
    if token is not None:
        options["partialResultToken"] = token
    if formats is not None:
        options["resultFormats"] = formats
    if check is not None:
        options["partialTypeCheck"] = check
    return {"actionName": action.__name__, "params": {}, "options": options}


def _handlers_params(
    action: type[code_action.Action[Any, Any, Any]],
    handler_names: list[str],
    *,
    token: str | None = None,
    formats: list[str] | None = None,
    previous_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    params = _run_params(action, token=token, formats=formats)
    params["handlerNames"] = handler_names
    if previous_result is not None:
        params["previousResult"] = previous_result
    return params


def _fake_server(session: Session) -> object:
    """Server stand-in with a real runner context from the test session."""

    class _FakeServer:
        _runner_context: context.RunnerContext = session._runner_context
        _wal_writer: er_wal.ErWalWriter | None = None

    return _FakeServer()


def _discard(_token: Any, _value: Any, _formats: Any) -> None:
    """Sender that drops every partial (runs under test assert nothing streamed)."""


async def _run_with_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: type[code_action.Action[Any, Any, Any]],
    handlers: list[Callable[..., Any]],
    params: dict[str, Any],
) -> dict[str, Any]:
    collected: list[tuple[Any, Any, Any]] = []

    def _collect(token: Any, value: Any, formats: Any) -> None:
        collected.append((token, value, formats))

    monkeypatch.setattr(
        run_action_service,
        "partial_result_sender",
        prs_module.PartialResultSender(sender=_collect, wait_time_ms=300),
    )
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(action, handlers),
    ) as session:
        return await er_server.run_action(
            cast(er_server.ErServer, _fake_server(session)), params
        )


async def test_reply_fields_per_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Separate-type replies carry the marker, the outcome and the final value.

    A stop reply has ``status`` ``stopped`` with the value in ``json`` and
    ``string``; returned and none replies have ``status`` ``success``.
    """
    cases = [
        ([_send_then_return], "returned", "success", "value"),
        ([_stop_with_value], "stop", "stopped", "stop-value"),
        ([_send_only], "none", "success", None),
    ]
    for index, (handlers, outcome, status, output) in enumerate(cases):
        reply = await _run_with_server(
            tmp_path / str(index),
            monkeypatch,
            _SeparateAction,
            handlers,
            _run_params(_SeparateAction, token="tok", formats=["json", "string"]),
        )
        assert reply["separatePartialType"] is True
        assert reply["finalOutcome"] == outcome
        assert reply["status"] == status
        assert reply["status"] != "streamed"
        if output is None:
            assert reply["resultByFormat"] == {}
        else:
            assert reply["resultByFormat"]["json"]["output"] == output
            assert reply["resultByFormat"]["string"] == output


async def test_result_typed_reply_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Result-typed replies carry no new keys and keep today's shape."""
    reply = await _run_with_server(
        tmp_path,
        monkeypatch,
        _ResultAction,
        [_return_result_typed],
        _run_params(_ResultAction, token="tok", formats=["json", "string"]),
    )
    assert "separatePartialType" not in reply
    assert "finalOutcome" not in reply
    assert set(reply) == {
        "status",
        "resultByFormat",
        "returnCode",
        "subtreeStopped",
    }


async def test_run_handlers_seed_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A segment with a seed and no returns replies with the seed as returned."""
    collected: list[tuple[Any, Any, Any]] = []

    def _append(token: Any, value: Any, formats: Any) -> None:
        collected.append((token, value, formats))

    monkeypatch.setattr(
        run_action_service,
        "partial_result_sender",
        prs_module.PartialResultSender(
            sender=_append,
            wait_time_ms=300,
        ),
    )
    seed: dict[str, Any] = {"output": "seeded", "coverage": []}
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(_SeparateAction, [_send_only]),
    ) as session:
        server = _fake_server(session)
        reply = await er_server.run_handlers(
            cast(er_server.ErServer, server),
            _handlers_params(
                _SeparateAction,
                ["handler0"],
                formats=["json", "string"],
                previous_result=seed,
            ),
        )
    assert reply["separatePartialType"] is True
    assert reply["finalOutcome"] == "returned"
    assert reply["result"] == seed
    assert reply["resultByFormat"]["json"] == seed


async def test_run_handlers_no_seed_none_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A segment with no seed and no returns replies ``none`` with empty result."""

    def _discard(token: Any, value: Any, formats: Any) -> None:
        _ = token, value, formats

    monkeypatch.setattr(
        run_action_service,
        "partial_result_sender",
        prs_module.PartialResultSender(sender=_discard, wait_time_ms=300),
    )
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(_SeparateAction, [_send_only]),
    ) as session:
        server = _fake_server(session)
        reply = await er_server.run_handlers(
            cast(er_server.ErServer, server),
            _handlers_params(_SeparateAction, ["handler0"], formats=["json"]),
        )
    assert reply["separatePartialType"] is True
    assert reply["finalOutcome"] == "none"
    assert reply["result"] == {}
    assert reply["resultByFormat"] == {}
    assert reply["status"] == "success"


async def test_large_final_result_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 5 MB final value round-trips through the reply unchanged."""
    big = "x" * (5 * 1024 * 1024)
    reply = await _run_with_server(
        tmp_path,
        monkeypatch,
        _SeparateAction,
        [_return_large],
        _run_params(_SeparateAction, formats=["json", "string"]),
    )
    assert reply["separatePartialType"] is True
    assert reply["finalOutcome"] == "returned"
    assert reply["resultByFormat"]["json"]["output"] == big
    assert reply["resultByFormat"]["string"] == big


def _qualname(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


async def test_partial_type_check_kinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """partialTypeCheck mismatches fail before any handler runs; matches pass."""
    cases: list[
        tuple[
            type[code_action.Action[Any, Any, Any]],
            list[Callable[..., Any]],
            dict[str, Any],
            bool,
        ]
    ] = [
        # (action, handlers, check, succeeds)
        (_SeparateAction, [_flag_handler], {"expected": None}, False),
        (_ResultAction, [_flag_handler], {"expected": _qualname(_Delta)}, False),
        (_SeparateAction, [_flag_handler], {"expected": "nope.Missing"}, False),
        (
            _SeparateAction,
            [_flag_handler],
            {"expected": _qualname(code_action.RunActionPartialResult)},
            False,
        ),
        (_SeparateAction, [_flag_handler], {"expected": _qualname(_Delta)}, True),
        (_SubAction, [_flag_handler], {"expected": _qualname(_FancyDelta)}, True),
        (_SubAction, [_flag_handler], {"expected": _qualname(_Delta)}, True),
    ]
    for index, (action, handlers, check, succeeds) in enumerate(cases):
        _CHECK_FLAG.clear()
        reply = await _run_with_server(
            tmp_path / str(index),
            monkeypatch,
            action,
            handlers,
            _run_params(action, formats=["json"], check=check),
        )
        if succeeds:
            assert reply.get("separatePartialType") is True, check
            assert _CHECK_FLAG == ["ran"]
        else:
            assert "error" in reply, check
            assert action.__name__ in reply["error"], check
            assert _CHECK_FLAG == []


async def test_merge_results_joins_separate_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """actions/mergeResults joins a separate-type action's complete values in order."""
    monkeypatch.setattr(
        run_action_service,
        "partial_result_sender",
        prs_module.PartialResultSender(sender=_discard, wait_time_ms=300),
    )
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(_SeparateAction, [_send_then_return]),
    ) as session:
        server = _fake_server(session)
        reply = await er_server.merge_results_cmd(
            cast(er_server.ErServer, server),
            {
                "actionName": _SeparateAction.__name__,
                "results": [
                    {"output": "a", "coverage": []},
                    {"output": "b", "coverage": []},
                ],
                "resultFormats": ["json", "string"],
            },
        )
    assert "error" not in reply
    assert reply["resultByFormat"]["json"]["output"] == "ab"
    assert reply["resultByFormat"]["string"] == "ab"
