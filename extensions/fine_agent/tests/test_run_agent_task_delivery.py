"""Delivery failures fail the run but keep what was already sent."""

from __future__ import annotations

import asyncio
import dataclasses
import typing
from pathlib import Path

import pytest
from finecode_extension_api import code_action
from finecode_extension_api.interfaces import iprojectactionrunner
from finecode_extension_runner import partial_result_sender
from finecode_extension_runner._services import run_action as run_action_service
from finecode_extension_runner.testing import handler_test_session

from fine_agent.history_types import AgentBackend
from fine_agent.route_agent_task_handler import (
    RouteAgentTaskHandler,
    RouteAgentTaskHandlerConfig,
)
from fine_agent.run_agent_task_action import (
    AgentOutputDelta,
    AgentRunStatus,
    RunAgentTaskAction,
    RunAgentTaskRunPayload,
    RunAgentTaskRunResult,
)
from fine_agent.text_delta_stream import TextDeltaStream


async def _sending_handler(
    payload: RunAgentTaskRunPayload,
    run_context: code_action.RunActionContext[RunAgentTaskRunPayload],
) -> RunAgentTaskRunResult:
    stream = TextDeltaStream(run_context.partial_result_sender, min_interval_sec=2.0)
    await stream.append("first\n")
    await asyncio.sleep(0.5)
    await stream.append("second\n")
    await stream.flush()
    return RunAgentTaskRunResult(
        status=AgentRunStatus.SETTLED, output="first\nsecond\n"
    )


class _FailOnceCollector:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.failed = False

    def __call__(
        self,
        token: int | str,
        value: code_action.RunActionResult | code_action.RunActionPartialResult,
        formats: list[str] | None,
    ) -> None:
        _ = token, formats
        assert isinstance(value, AgentOutputDelta)
        if not self.failed:
            self.failed = True
            raise RuntimeError("offline")
        self.texts.append(value.text)


async def test_direct_timer_flush_failure_fails_run_but_keeps_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored flush failure surfaces as an explicit failure, keeping the tail.

    per-run isolation of a stored flush failure is not claimed; see #1041.
    """
    collector = _FailOnceCollector()
    monkeypatch.setattr(
        run_action_service,
        "partial_result_sender",
        partial_result_sender.PartialResultSender(sender=collector, wait_time_ms=100),
    )
    action_source = f"{RunAgentTaskAction.__module__}.{RunAgentTaskAction.__qualname__}"
    handler_source = f"{_sending_handler.__module__}.{_sending_handler.__qualname__}"
    actions = {
        RunAgentTaskAction.__name__: {
            "source": action_source,
            "handlers": [{"name": "leaf", "source": handler_source}],
        }
    }
    async with handler_test_session(project_dir=tmp_path, actions=actions) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as exc_info:
            await session.run_action(
                RunAgentTaskAction.__name__,
                RunAgentTaskRunPayload(prompt="x"),
                partial_result_token="tok",
            )
    message = exc_info.value.message
    assert RunAgentTaskAction.__name__ in message
    assert "AgentOutputDelta" in message
    assert "".join(collector.texts) == "second\n"


class _FakeIterator:
    def __init__(
        self, deltas: list[AgentOutputDelta], final: RunAgentTaskRunResult
    ) -> None:
        self._deltas = deltas
        self._final = final
        self._index = 0
        self._exhausted = False

    def __aiter__(self) -> _FakeIterator:
        return self

    async def __anext__(self) -> AgentOutputDelta:
        if self._index < len(self._deltas):
            item = self._deltas[self._index]
            self._index += 1
            return item
        self._exhausted = True
        raise StopAsyncIteration

    async def aclose(self) -> None:
        return None

    def final_result(self) -> RunAgentTaskRunResult:
        if not self._exhausted:
            raise iprojectactionrunner.FinalResultUnavailable("not exhausted")
        return self._final


class _FakeRunner:
    def __init__(
        self, deltas: list[AgentOutputDelta], final: RunAgentTaskRunResult
    ) -> None:
        self._deltas = deltas
        self._final = final

    def run_action_iter(
        self,
        action_type: iprojectactionrunner.ActionRef,
        payload: typing.Any,
        meta: typing.Any,
        caller_kwargs: typing.Any = None,
        *,
        progress: typing.Any = None,
    ) -> _FakeIterator:
        _ = action_type, payload, meta, caller_kwargs, progress
        return _FakeIterator(self._deltas, self._final)


async def test_router_own_flush_failure_raises_not_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The router's own delivery failure is an explicit error, not a FAILED result.

    per-run isolation of a stored flush failure is not claimed; see #1041.
    """
    collector = _FailOnceCollector()
    monkeypatch.setattr(
        run_action_service,
        "partial_result_sender",
        partial_result_sender.PartialResultSender(sender=collector, wait_time_ms=100),
    )
    final = RunAgentTaskRunResult(status=AgentRunStatus.SETTLED, output="done")
    adapter = _FakeRunner([AgentOutputDelta("a\n"), AgentOutputDelta("b\n")], final)
    config = RouteAgentTaskHandlerConfig(default_backend=AgentBackend.PI)
    async with handler_test_session(
        project_dir=tmp_path,
        actions={
            RunAgentTaskAction.__name__: {
                "source": f"{RunAgentTaskAction.__module__}.{RunAgentTaskAction.__qualname__}",
                "handlers": [
                    {
                        "name": "router",
                        "source": f"{RouteAgentTaskHandler.__module__}.{RouteAgentTaskHandler.__qualname__}",
                        "config": dataclasses.asdict(config),
                    }
                ],
            }
        },
        service_overrides={iprojectactionrunner.IProjectActionRunner: adapter},
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as exc_info:
            await session.run_action(
                RunAgentTaskAction.__name__,
                RunAgentTaskRunPayload(prompt="x"),
                partial_result_token="tok",
            )
    message = exc_info.value.message
    assert RunAgentTaskAction.__name__ in message
    assert "AgentOutputDelta" in message
