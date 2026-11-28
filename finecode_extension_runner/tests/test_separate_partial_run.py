"""Send-path checks for separate-type actions (plan 927, Phase 3.1).

A separate partial type is a side stream: wrong-type values are rejected at
the ``send`` call, sends never fold into the final result, and same-type
sends coalesce per window with the type's own ``update()``.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, cast

import pytest
from finecode_extension_api import code_action
from finecode_extension_api.code_action import CoverageStatus, ItemCoverage
from finecode_extension_api.interfaces import iprojectactionrunner
from finecode_extension_api.resource_uri import ResourceUri

from finecode_extension_runner import coverage_sink, partial_result_sender
from finecode_extension_runner._services import run_action as run_action_service
from finecode_extension_runner.testing import handler_test_session


@dataclasses.dataclass
class _TextDelta(code_action.RunActionPartialResult):
    text: str = ""

    def update(self, other: code_action.RunActionPartialResult) -> None:
        if isinstance(other, _TextDelta):
            self.text += other.text

    def to_text(self) -> str:
        return self.text


@dataclasses.dataclass
class _FancyDelta(_TextDelta):
    extra: str = ""


@dataclasses.dataclass
class _BadDelta(code_action.RunActionPartialResult):
    text: str = ""

    def update(self, other: code_action.RunActionPartialResult) -> None:
        if isinstance(other, _BadDelta):
            self.text += other.text

    def to_text(self) -> str:
        raise ValueError("boom-render")


@dataclasses.dataclass
class _Summary(code_action.RunActionResult):
    status: str = ""
    output: str = ""
    chunks: int = 0

    def update(self, other: code_action.RunActionResult) -> None:
        if isinstance(other, _Summary):
            self.status = other.status or self.status
            self.output += other.output
            self.chunks += other.chunks

    def to_text(self) -> str:
        return self.output


class _Payload(code_action.RunActionPayload): ...


class _IterablePayload(code_action.RunActionPayload):
    def __aiter__(self) -> AsyncIterator[str]:
        async def _items() -> AsyncIterator[str]:
            yield "i1"
            yield "i2"

        return _items()


class _IterableContext(code_action.RunActionContext[_IterablePayload]): ...


_MISS = ItemCoverage(
    status=CoverageStatus.NO_SUBACTIONS, item=ResourceUri("file:///input.py")
)


class _Context(code_action.RunActionContext[_Payload]): ...


class _SeparateAction(code_action.Action[_Payload, _Context, _Summary]):
    PAYLOAD_TYPE = _Payload
    RUN_CONTEXT_TYPE = _Context
    RESULT_TYPE = _Summary
    PARTIAL_RESULT_TYPE = _TextDelta


class _BadAction(code_action.Action[_Payload, _Context, _Summary]):
    PAYLOAD_TYPE = _Payload
    RUN_CONTEXT_TYPE = _Context
    RESULT_TYPE = _Summary
    PARTIAL_RESULT_TYPE = _BadDelta


class _ResultAction(code_action.Action[_Payload, _Context, _Summary]):
    PAYLOAD_TYPE = _Payload
    RUN_CONTEXT_TYPE = _Context
    RESULT_TYPE = _Summary


class _ConcurrentSeparateAction(_SeparateAction):
    HANDLER_EXECUTION = code_action.HandlerExecution.CONCURRENT


class _IterableSeparateAction(
    code_action.Action[_IterablePayload, _IterableContext, _Summary]
):
    PAYLOAD_TYPE = _IterablePayload
    RUN_CONTEXT_TYPE = _IterableContext
    RESULT_TYPE = _Summary
    PARTIAL_RESULT_TYPE = _TextDelta


@dataclasses.dataclass
class _RichSummary(_Summary):
    note: str = ""


_GENERATOR_RAN: list[bool] = []


async def _send_three_deltas(payload: _Payload, run_context: _Context) -> _Summary:
    _ = payload
    for piece in ("a", "b", "c"):
        await run_context.partial_result_sender.send(_TextDelta(text=piece))
    return _Summary(output="final")


async def _send_then_return(payload: _Payload, run_context: _Context) -> _Summary:
    _ = payload
    for index in range(50):
        await run_context.partial_result_sender.send(_TextDelta(text=f"{index};"))
    return _Summary(status="done", output="final", chunks=1)


async def _concurrent_send_and_return(
    payload: _Payload, run_context: _Context
) -> _Summary:
    _ = payload
    await run_context.partial_result_sender.send(_TextDelta(text="s1"))
    await run_context.partial_result_sender.send(_TextDelta(text="s2"))
    return _Summary(output="a")


async def _concurrent_return_only(payload: _Payload, run_context: _Context) -> _Summary:
    _ = payload, run_context
    return _Summary(output="b")


async def _return_first(payload: _Payload, run_context: _Context) -> _Summary:
    _ = payload, run_context
    return _Summary(output="a")


async def _return_second(payload: _Payload, run_context: _Context) -> _Summary:
    _ = payload, run_context
    return _Summary(output="b")


async def _refused_generator(
    payload: _Payload, run_context: _Context
) -> AsyncIterator[_TextDelta]:
    _GENERATOR_RAN.append(True)
    _ = payload, run_context
    yield _TextDelta(text="x")


async def _return_wrong_type(payload: _Payload, run_context: _Context) -> Any:
    _ = payload, run_context
    return _TextDelta(text="oops")


async def _return_subclass(payload: _Payload, run_context: _Context) -> _Summary:
    _ = payload, run_context
    return _RichSummary(output="rich", note="n")


async def _send_then_return_a(payload: _Payload, run_context: _Context) -> _Summary:
    _ = payload
    await run_context.partial_result_sender.send(_TextDelta(text="s-"))
    return _Summary(output="other")


async def _stop_with_value(payload: _Payload, run_context: _Context) -> None:
    _ = payload, run_context
    raise code_action.StopActionRunWithResult(
        _Summary(status="stopped", output="stop-value")
    )


async def _stop_first(payload: _Payload, run_context: _Context) -> None:
    _ = payload, run_context
    raise code_action.StopActionRunWithResult(_Summary(output="first"))


async def _stop_second(payload: _Payload, run_context: _Context) -> None:
    _ = payload, run_context
    raise code_action.StopActionRunWithResult(_Summary(output="second"))


async def _raise_boom(payload: _Payload, run_context: _Context) -> None:
    _ = payload, run_context
    raise RuntimeError("boom")


async def _send_two_then_raise(payload: _Payload, run_context: _Context) -> None:
    _ = payload
    await run_context.partial_result_sender.send(_TextDelta(text="a"))
    await run_context.partial_result_sender.send(_TextDelta(text="b"))
    raise RuntimeError("boom")


async def _send_only(payload: _Payload, run_context: _Context) -> None:
    _ = payload
    await run_context.partial_result_sender.send(_TextDelta(text="only"))


async def _send_only_iterable(payload: _IterablePayload, run_context: _Context) -> None:
    _ = run_context
    async for item in payload:
        await run_context.partial_result_sender.send(_TextDelta(text=item))


async def _stop_wrong_type(payload: _Payload, run_context: _Context) -> None:
    _ = payload, run_context
    raise code_action.StopActionRunWithResult(
        cast(code_action.RunActionResult, _TextDelta(text="oops"))
    )


async def _send_then_return_with_sink_miss(
    payload: _Payload, run_context: _Context
) -> _Summary:
    _ = payload
    await run_context.partial_result_sender.send(_TextDelta(text="p"))
    coverage_sink.deposit_from(_Summary(coverage=[_MISS]))
    return _Summary(output="v")


async def _send_then_stop_with_sink_miss(
    payload: _Payload, run_context: _Context
) -> None:
    _ = payload
    await run_context.partial_result_sender.send(_TextDelta(text="p"))
    coverage_sink.deposit_from(_Summary(coverage=[_MISS]))
    raise code_action.StopActionRunWithResult(_Summary(output="s"))


async def _send_wrong_type(payload: _Payload, run_context: _Context) -> None:
    _ = payload
    await run_context.partial_result_sender.send(_Summary(status="x"))


async def _send_partial_on_result_typed(
    payload: _Payload, run_context: _Context
) -> None:
    _ = payload
    await run_context.partial_result_sender.send(_TextDelta(text="a"))


async def _send_then_subclass(payload: _Payload, run_context: _Context) -> _Summary:
    _ = payload
    await run_context.partial_result_sender.send(_TextDelta(text="base-"))
    await run_context.partial_result_sender.send(_FancyDelta(text="fancy", extra="e"))
    return _Summary(output="final")


async def _send_first_handler(payload: _Payload, run_context: _Context) -> None:
    _ = payload
    await run_context.partial_result_sender.send(_TextDelta(text="one-"))


async def _send_second_handler(payload: _Payload, run_context: _Context) -> _Summary:
    _ = payload
    await run_context.partial_result_sender.send(_TextDelta(text="two"))
    return _Summary(output="two-r")


async def _send_bad_then_wait(payload: _Payload, run_context: _Context) -> None:
    _ = payload
    await run_context.partial_result_sender.send(_BadDelta(text="bad"))
    await asyncio.sleep(0.5)


async def _send_three_summaries(payload: _Payload, run_context: _Context) -> None:
    _ = payload
    for piece in ("a", "b", "c"):
        await run_context.partial_result_sender.send(_Summary(output=piece))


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


class _RenderCollector:
    """Mimics the ER server's render: json via asdict, string via to_text()."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        token: int | str,
        value: code_action.RunActionResult | code_action.RunActionPartialResult,
        formats: list[str] | None,
    ) -> None:
        _ = token, formats
        self.calls.append(
            {"json": dataclasses.asdict(value), "string": value.to_text()}
        )


async def _run_with_sender(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: type[code_action.Action[Any, Any, Any]],
    handlers: list[Callable[..., Any]],
    token: str | None,
) -> tuple[Any, _RenderCollector, list[Any]]:
    collector = _RenderCollector()
    monkeypatch.setattr(
        run_action_service,
        "partial_result_sender",
        partial_result_sender.PartialResultSender(sender=collector, wait_time_ms=300),
    )
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(action, handlers),
    ) as session:
        result = await session.run_action(
            action.__name__, _Payload(), partial_result_token=token
        )
        return result, collector, list(session.partial_results.events)


@pytest.mark.parametrize("token", ["tok", None])
async def test_wrong_type_send_raises_at_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    """A send of the final-result type on a separate-type action fails the run.

    The mismatch surfaces in the handler's ``send`` await, so no partial is
    collected and the run fails instead of folding a result into the stream.
    """
    collector = _RenderCollector()
    monkeypatch.setattr(
        run_action_service,
        "partial_result_sender",
        partial_result_sender.PartialResultSender(sender=collector, wait_time_ms=300),
    )
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(_SeparateAction, [_send_wrong_type]),
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as exc_info:
            await session.run_action(
                _SeparateAction.__name__, _Payload(), partial_result_token=token
            )
    message = exc_info.value.message
    assert _SeparateAction.__name__ in message
    assert "_TextDelta" in message
    assert "_Summary" in message
    assert collector.calls == []
    assert session.partial_results.events == []


async def test_partial_send_on_result_typed_action_raises(tmp_path: Path) -> None:
    """A partial-result value sent on an action without a partial type fails.

    Without the check the value would silently fold into the final result,
    corrupting a result-typed action's return value.
    """
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(_ResultAction, [_send_partial_on_result_typed]),
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as exc_info:
            await session.run_action(_ResultAction.__name__, _Payload())
    message = exc_info.value.message
    assert _ResultAction.__name__ in message
    assert "_TextDelta" in message
    assert session.partial_results.events == []


async def test_coalescing_window_folds_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same-type sends within one window arrive as a single concatenated partial.

    The json carries only the partial type's fields, so coverage can never
    leak into a streamed partial.
    """
    _, collector, observed = await _run_with_sender(
        tmp_path, monkeypatch, _SeparateAction, [_send_three_deltas], "tok"
    )
    assert len(collector.calls) == 1
    assert collector.calls[0]["string"] == "abc"
    assert collector.calls[0]["json"] == {"text": "abc"}
    assert [type(event) for event in observed] == [_TextDelta] * 3


async def test_type_change_starts_new_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A send of a different concrete type flushes the window before starting anew.

    Both partials reach the caller in send order, and the subclass instance
    keeps its extra fields instead of being folded into the parent type.
    """
    _, collector, _ = await _run_with_sender(
        tmp_path, monkeypatch, _SeparateAction, [_send_then_subclass], "tok"
    )
    assert [call["string"] for call in collector.calls] == ["base-", "fancy"]
    assert collector.calls[1]["json"] == {"text": "fancy", "extra": "e"}


async def test_sequential_handlers_flush_between(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each sequential handler's sends are flushed before the next handler runs.

    A caller watching the stream sees one partial per handler in order, not a
    single merged window spanning both handlers.
    """
    _, collector, _ = await _run_with_sender(
        tmp_path,
        monkeypatch,
        _SeparateAction,
        [_send_first_handler, _send_second_handler],
        "tok",
    )
    assert [call["string"] for call in collector.calls] == ["one-", "two"]


async def test_result_typed_coalescing_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Result-typed actions keep today's fold, including the coverage key.

    The separate-type window rules must not change what a result-typed action
    streams: same window count and the coverage field in the json.
    """
    _, collector, _ = await _run_with_sender(
        tmp_path, monkeypatch, _ResultAction, [_send_three_summaries], "tok"
    )
    assert len(collector.calls) == 1
    assert collector.calls[0]["string"] == "abc"
    assert collector.calls[0]["json"]["output"] == "abc"
    assert "coverage" in collector.calls[0]["json"]


async def test_flush_render_error_fails_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A render failure in the detached timer flush fails the run, not silently.

    The timer fires while the handler sleeps; the stashed failure surfaces at
    the next flush point, naming the action and the partial type.
    """
    collector = _RenderCollector()
    monkeypatch.setattr(
        run_action_service,
        "partial_result_sender",
        partial_result_sender.PartialResultSender(sender=collector, wait_time_ms=300),
    )
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(_BadAction, [_send_bad_then_wait]),
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as exc_info:
            await session.run_action(
                _BadAction.__name__, _Payload(), partial_result_token="tok"
            )
    message = exc_info.value.message
    assert _BadAction.__name__ in message
    assert "_BadDelta" in message


async def test_stop_sequential_replaces_other_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sequential stop is the final value, replacing other handlers' returns."""
    result, collector, _ = await _run_with_sender(
        tmp_path,
        monkeypatch,
        _SeparateAction,
        [_send_then_return_a, _stop_with_value],
        "tok",
    )
    assert isinstance(result, _Summary)
    assert (result.status, result.output) == ("stopped", "stop-value")
    assert [call["string"] for call in collector.calls] == ["s-"]


async def test_stop_concurrent_replaces_other_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent stop is the final value, replacing other handlers' returns."""
    result, _, _ = await _run_with_sender(
        tmp_path,
        monkeypatch,
        _ConcurrentSeparateAction,
        [_send_then_return_a, _stop_with_value],
        "tok",
    )
    assert isinstance(result, _Summary)
    assert (result.status, result.output) == ("stopped", "stop-value")


@pytest.mark.parametrize("action", [_SeparateAction, _ConcurrentSeparateAction])
async def test_two_stops_fail(
    tmp_path: Path,
    action: type[code_action.Action[Any, Any, Any]],
) -> None:
    """Two stops in one run fail it; neither value becomes the final result."""
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(action, [_stop_first, _stop_second]),
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as exc_info:
            await session.run_action(action.__name__, _Payload())
    assert action.__name__ in exc_info.value.message


@pytest.mark.parametrize("action", [_SeparateAction, _ConcurrentSeparateAction])
async def test_sibling_raises_after_stop_fails_run(
    tmp_path: Path,
    action: type[code_action.Action[Any, Any, Any]],
) -> None:
    """A sibling failure after a stop fails the run; the stop value is dropped."""
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(action, [_stop_with_value, _raise_boom]),
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as exc_info:
            await session.run_action(action.__name__, _Payload())
    assert "boom" in exc_info.value.message


@pytest.mark.parametrize("token", ["tok", None])
async def test_raise_after_partials_fails_with_partials_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    """A handler that raises after sending fails the run; sends stay, no fold."""
    collector = _RenderCollector()
    monkeypatch.setattr(
        run_action_service,
        "partial_result_sender",
        partial_result_sender.PartialResultSender(sender=collector, wait_time_ms=300),
    )
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(_SeparateAction, [_send_two_then_raise]),
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed):
            await session.run_action(
                _SeparateAction.__name__, _Payload(), partial_result_token=token
            )
        assert [type(event) for event in session.partial_results.events] == [
            _TextDelta,
            _TextDelta,
        ]
    if token is not None:
        assert [call["string"] for call in collector.calls] == ["ab"]


@pytest.mark.parametrize("token", ["tok", None])
async def test_sends_only_none_outcome_raises_in_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    """Sends without a final value raise 'produced no final result' in-process."""
    collector = _RenderCollector()
    monkeypatch.setattr(
        run_action_service,
        "partial_result_sender",
        partial_result_sender.PartialResultSender(sender=collector, wait_time_ms=300),
    )
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(_SeparateAction, [_send_only]),
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as exc_info:
            await session.run_action(
                _SeparateAction.__name__, _Payload(), partial_result_token=token
            )
    message = exc_info.value.message
    assert "produced no final result" in message
    assert _SeparateAction.__name__ in message
    assert "Unexpected result type" not in message


async def test_sends_only_iterable_none_outcome_raises(tmp_path: Path) -> None:
    """An iterable run whose handlers only sent raises, not 'Unexpected type'."""
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(_IterableSeparateAction, [_send_only_iterable]),
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as exc_info:
            await session.run_action(
                _IterableSeparateAction.__name__, _IterablePayload()
            )
    assert "produced no final result" in exc_info.value.message


async def test_wrong_type_stop_fails(tmp_path: Path) -> None:
    """A stop carrying a non-RESULT_TYPE value fails naming both types."""
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(_SeparateAction, [_stop_wrong_type]),
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as exc_info:
            await session.run_action(_SeparateAction.__name__, _Payload())
    message = exc_info.value.message
    assert _SeparateAction.__name__ in message
    assert "_TextDelta" in message
    assert "_Summary" in message


@pytest.mark.parametrize("token", ["tok", None])
async def test_coverage_miss_on_final_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    """A sink miss lands on the returned final, never on a streamed partial."""
    result, collector, _ = await _run_with_sender(
        tmp_path,
        monkeypatch,
        _SeparateAction,
        [_send_then_return_with_sink_miss],
        token,
    )
    assert isinstance(result, _Summary)
    assert result.unhandled == [_MISS]
    if token is not None:
        assert collector.calls[0]["json"] == {"text": "p"}


async def test_coverage_miss_on_stop_final(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sink miss lands on the stop final, never on a streamed partial."""
    result, collector, _ = await _run_with_sender(
        tmp_path,
        monkeypatch,
        _SeparateAction,
        [_send_then_stop_with_sink_miss],
        "tok",
    )
    assert isinstance(result, _Summary)
    assert result.output == "s"
    assert result.unhandled == [_MISS]
    assert collector.calls[0]["json"] == {"text": "p"}


@pytest.mark.parametrize("token", ["tok", None])
async def test_sends_then_return_final_is_return_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    """Sent partials never fold into the final result; the return value is final.

    A caller with a token and one without observe the same final value after
    any number of sends, and the accumulated sends never surface in it.
    """
    result, collector, _ = await _run_with_sender(
        tmp_path, monkeypatch, _SeparateAction, [_send_then_return], token
    )
    assert isinstance(result, _Summary)
    assert (result.status, result.output, result.chunks) == ("done", "final", 1)
    if token is not None:
        assert len(collector.calls) == 1


async def test_concurrent_one_sends_one_returns_both_join(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a concurrent run every handler's return counts, whether it sent or not.

    Send tracking is per handler, so the sending handler's return is not
    dropped and the join covers both handlers' returns.
    """
    result, collector, _ = await _run_with_sender(
        tmp_path,
        monkeypatch,
        _ConcurrentSeparateAction,
        [_concurrent_send_and_return, _concurrent_return_only],
        "tok",
    )
    assert isinstance(result, _Summary)
    assert result.output == "ab"
    assert [call["string"] for call in collector.calls] == ["s1s2"]


async def test_no_partial_sent_returns_join(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no sends, the final result is the join of the returned values."""
    result, _, _ = await _run_with_sender(
        tmp_path,
        monkeypatch,
        _SeparateAction,
        [_return_first, _return_second],
        "tok",
    )
    assert isinstance(result, _Summary)
    assert result.output == "ab"


@pytest.mark.parametrize("token", ["tok", None])
async def test_async_generator_refused_body_never_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    """An async-generator handler of a separate-type action fails the run.

    The generator is closed before its first item, so its body never runs
    and no partial is delivered.
    """
    _GENERATOR_RAN.clear()
    collector = _RenderCollector()
    monkeypatch.setattr(
        run_action_service,
        "partial_result_sender",
        partial_result_sender.PartialResultSender(sender=collector, wait_time_ms=300),
    )
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(_SeparateAction, [_refused_generator]),
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as exc_info:
            await session.run_action(
                _SeparateAction.__name__, _Payload(), partial_result_token=token
            )
    message = exc_info.value.message
    assert _SeparateAction.__name__ in message
    assert "handler0" in message
    assert _GENERATOR_RAN == []
    assert collector.calls == []
    assert session.partial_results.events == []


async def test_wrong_type_return_fails(tmp_path: Path) -> None:
    """A returned value outside RESULT_TYPE fails the run naming both types."""
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_action_config(_SeparateAction, [_return_wrong_type]),
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as exc_info:
            await session.run_action(_SeparateAction.__name__, _Payload())
    message = exc_info.value.message
    assert _SeparateAction.__name__ in message
    assert "_TextDelta" in message
    assert "_Summary" in message


async def test_subclass_return_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A returned subclass of RESULT_TYPE joins as the final result."""
    result, _, _ = await _run_with_sender(
        tmp_path, monkeypatch, _SeparateAction, [_return_subclass], None
    )
    assert isinstance(result, _RichSummary)
    assert result.output == "rich"
