"""Tests for the shared task-action helpers.

These helpers are the contract every task action is built from: a template that
refuses to render half-filled, a payload-to-slots mapping that cannot silently
drop a field, and a run-and-structure step that keeps the agent's own failure
distinct from a type mismatch.
"""

from __future__ import annotations

import dataclasses

import pytest
from finecode_extension_api import code_action
from finecode_extension_api.interfaces import iprojectactionrunner
from finecode_extension_api.resource_uri import ResourceUri, path_to_resource_uri
from finecode_extension_runner.impls.dataclass_codec import DataclassCodec
from finecode_extension_runner.testing import nonexistent_abs_path

from fine_agent import task_support
from fine_agent.history_types import (
    AgentBackend,
    AgentRunObservation,
    HistoryDiscoveryStatus,
    RelatedHistoryStatus,
    UsageProvenance,
    UsageScope,
    UsageSource,
)
from fine_agent.run_agent_task_action import (
    AgentOutputDelta,
    AgentRunStatus,
    RunAgentTaskRunPayload,
    RunAgentTaskRunResult,
)


@dataclasses.dataclass
class _SlotsPayload(code_action.RunActionPayload):
    plan_path: ResourceUri
    label: str


@dataclasses.dataclass
class _UnslottablePayload(code_action.RunActionPayload):
    count: int


@dataclasses.dataclass
class _Report:
    answer: str


def _meta() -> code_action.RunActionMeta:
    return code_action.RunActionMeta(
        trigger=code_action.RunActionTrigger.USER, dev_env=code_action.DevEnv.CLI
    )


class _StubRunner:
    def __init__(self, result: RunAgentTaskRunResult) -> None:
        self.result = result
        self.calls: list[
            tuple[str, RunAgentTaskRunPayload, code_action.RunActionMeta]
        ] = []

    async def run_action(
        self,
        action_type,
        payload: RunAgentTaskRunPayload,
        meta: code_action.RunActionMeta,
        caller_kwargs: code_action.CallerRunContextKwargs | None = None,
    ) -> RunAgentTaskRunResult:
        self.calls.append((action_type.source, payload, meta))
        return self.result


def test_render_template_substitutes_every_slot() -> None:
    assert (
        task_support.render_template(
            "plan {{plan_path}} ({{kind}})", {"plan_path": "a.md", "kind": "md"}
        )
        == "plan a.md (md)"
    )


def test_render_template_names_every_unfilled_slot() -> None:
    """An unfilled slot would reach the model as a literal `{{name}}`."""
    with pytest.raises(task_support.TemplateError) as exc_info:
        task_support.render_template("{{one}} and {{two}}", {"one": "1"})

    message = str(exc_info.value)
    assert "two" in message
    assert "one" not in message.split("unused")[0]


def test_render_template_names_every_unused_slot() -> None:
    """A provided-but-unused slot is a dropped input, not a harmless extra."""
    with pytest.raises(task_support.TemplateError) as exc_info:
        task_support.render_template("{{one}}", {"one": "1", "extra": "2"})

    message = str(exc_info.value)
    assert "extra" in message
    assert "unfilled" not in message


def test_render_template_names_both_directions_in_one_error() -> None:
    """Both sides are fixed in one edit instead of one run per mismatch."""
    with pytest.raises(task_support.TemplateError) as exc_info:
        task_support.render_template("{{one}} {{missing}}", {"one": "1", "extra": "2"})

    message = str(exc_info.value)
    assert "missing" in message
    assert "extra" in message


def test_slots_from_payload_gives_one_slot_per_field() -> None:
    plan_path = nonexistent_abs_path("plan.md")
    payload = _SlotsPayload(plan_path=path_to_resource_uri(plan_path), label="x")

    assert task_support.slots_from_payload(payload) == {
        "plan_path": str(plan_path),
        "label": "x",
    }


def test_slots_from_payload_rejects_a_non_text_field() -> None:
    """Only str and ResourceUri can become text; anything else is a decision
    the task must make explicitly."""
    with pytest.raises(task_support.TemplateError):
        task_support.slots_from_payload(_UnslottablePayload(count=1))


async def test_run_structured_task_structures_a_settled_answer() -> None:
    runner = _StubRunner(
        RunAgentTaskRunResult(
            status=AgentRunStatus.SETTLED,
            output="the raw text",
            structured_output={"answer": "42"},
        )
    )
    codec = DataclassCodec()

    outcome = await task_support.run_structured_task(
        action_runner=runner,
        codec=codec,
        meta=_meta(),
        prompt="do it",
        profile="my_task",
        report_type=_Report,
    )

    assert outcome.report == _Report(answer="42")
    assert outcome.error is None
    _, payload, _ = runner.calls[0]
    assert payload.prompt == "do it"
    assert payload.profile == "my_task"
    assert payload.output_schema == codec.json_schema(_Report)


async def test_run_structured_task_reports_a_type_mismatch() -> None:
    """JSON that parses but does not fit the report type is a task failure, not
    a backend failure, and the message must say what did not fit."""
    runner = _StubRunner(
        RunAgentTaskRunResult(
            status=AgentRunStatus.SETTLED,
            output="the raw text",
            structured_output={"wrong": True},
        )
    )

    outcome = await task_support.run_structured_task(
        action_runner=runner,
        codec=DataclassCodec(),
        meta=_meta(),
        prompt="do it",
        profile=None,
        report_type=_Report,
    )

    assert outcome.report is None
    assert outcome.error is not None
    assert outcome.error.startswith("agent output does not match _Report:")
    assert "extra fields found" in outcome.error


async def test_run_structured_task_keeps_the_backend_error() -> None:
    """A backend failure is more specific than "the value did not fit", and the
    run's agent result is what carries the raw output."""
    runner = _StubRunner(
        RunAgentTaskRunResult(
            status=AgentRunStatus.FAILED,
            output="partial",
            error="no fenced json block",
        )
    )

    outcome = await task_support.run_structured_task(
        action_runner=runner,
        codec=DataclassCodec(),
        meta=_meta(),
        prompt="do it",
        profile=None,
        report_type=_Report,
    )

    assert outcome.report is None
    assert outcome.error == "no fenced json block"
    assert outcome.agent.output == "partial"


async def test_run_structured_task_defaults_to_no_capture() -> None:
    runner = _StubRunner(
        RunAgentTaskRunResult(status=AgentRunStatus.FAILED, error="boom")
    )

    await task_support.run_structured_task(
        action_runner=runner,
        codec=DataclassCodec(),
        meta=_meta(),
        prompt="do it",
        profile=None,
        report_type=_Report,
    )

    _, payload, _ = runner.calls[0]
    assert payload.capture_history is False


async def test_run_structured_task_forwards_capture_history() -> None:
    runner = _StubRunner(
        RunAgentTaskRunResult(
            status=AgentRunStatus.SETTLED,
            output="the raw text",
            structured_output={"answer": "42"},
        )
    )

    outcome = await task_support.run_structured_task(
        action_runner=runner,
        codec=DataclassCodec(),
        meta=_meta(),
        prompt="do it",
        profile=None,
        report_type=_Report,
        capture_history=True,
    )

    _, payload, _ = runner.calls[0]
    assert payload.capture_history is True
    assert outcome.report == _Report(answer="42")


async def test_run_structured_task_keeps_observation_on_agent() -> None:
    observation = AgentRunObservation(
        backend=AgentBackend.PI,
        backend_version=None,
        session_id=None,
        history_root=None,
        history_status=HistoryDiscoveryStatus.UNAVAILABLE,
        files=[],
        related_status=RelatedHistoryStatus.UNAVAILABLE,
        usage_provenance=UsageProvenance(
            token_source=UsageSource.UNKNOWN,
            token_scope=UsageScope.UNKNOWN,
            cost_source=UsageSource.UNKNOWN,
            cost_scope=UsageScope.UNKNOWN,
        ),
        gaps=["no native session"],
    )
    runner = _StubRunner(
        RunAgentTaskRunResult(
            status=AgentRunStatus.FAILED,
            output="partial",
            error="boom",
            observation=observation,
        )
    )

    outcome = await task_support.run_structured_task(
        action_runner=runner,
        codec=DataclassCodec(),
        meta=_meta(),
        prompt="do it",
        profile=None,
        report_type=_Report,
        capture_history=True,
    )

    assert outcome.agent.observation == observation


class _StreamingStubRunner(_StubRunner):
    """`run_action_iter` yields deltas; `final_result()` returns the result."""

    def __init__(
        self,
        result: RunAgentTaskRunResult,
        snapshots: list[AgentOutputDelta],
    ) -> None:
        super().__init__(result)
        self.snapshots = snapshots

    def run_action_iter(
        self,
        action_type: object,
        payload: object,
        meta: object,
        caller_kwargs: object | None = None,
        *,
        progress: object | None = None,
    ):
        _ = (action_type, payload, meta, caller_kwargs, progress)
        result = self.result
        deltas = list(self.snapshots)

        class _It:
            def __aiter__(self):
                return self

            def __init__(self):
                self._i = 0

            async def __anext__(self):
                if self._i < len(deltas):
                    item = deltas[self._i]
                    self._i += 1
                    return item
                raise StopAsyncIteration

            async def aclose(self):
                return None

            def final_result(self):
                return result

        return _It()


async def test_run_structured_task_streams_snapshots_and_returns_the_same_outcome() -> (
    None
):
    final = RunAgentTaskRunResult(
        status=AgentRunStatus.SETTLED,
        output="the raw text",
        structured_output={"answer": "42"},
    )
    runner = _StreamingStubRunner(
        final,
        [
            AgentOutputDelta(text="the "),
            AgentOutputDelta(text="raw text"),
        ],
    )
    seen: list[str] = []

    async def on_delta(delta: AgentOutputDelta) -> None:
        seen.append(delta.text)

    outcome = await task_support.run_structured_task(
        action_runner=runner,
        codec=DataclassCodec(),
        meta=_meta(),
        prompt="do it",
        profile=None,
        report_type=_Report,
        on_delta=on_delta,
    )

    assert seen == ["the ", "raw text"]
    assert outcome.report == _Report(answer="42")
    assert outcome.agent is final


async def test_run_agent_task_streaming_rejects_an_empty_stream() -> None:
    class EmptyStreamRunner:
        def run_action_iter(self, *args: object, **kwargs: object):
            class _It:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    raise StopAsyncIteration

                async def aclose(self):
                    return None

                def final_result(self):
                    raise iprojectactionrunner.FinalResultUnavailable("empty")

            return _It()

    async def on_delta(delta: AgentOutputDelta) -> None:
        pytest.fail("an empty stream must not invoke the delta callback")

    with pytest.raises(
        iprojectactionrunner.ActionRunFailed,
        match="run_agent_task ended without a result",
    ):
        await task_support.run_agent_task_streaming(
            action_runner=EmptyStreamRunner(),
            payload=RunAgentTaskRunPayload(prompt="do it"),
            meta=_meta(),
            on_delta=on_delta,
        )
