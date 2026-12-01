"""Batched text deltas keep every byte and never send an empty delta."""

from __future__ import annotations

import asyncio
import typing

import pytest
from finecode_extension_api import code_action
from finecode_extension_runner.testing import run_on_virtual_time

from fine_agent.run_agent_task_action import AgentOutputDelta
from fine_agent.text_delta_stream import TextDeltaStream


class _RecordingSender:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def send(
        self, result: code_action.RunActionResult | code_action.RunActionPartialResult
    ) -> None:
        assert isinstance(result, AgentOutputDelta)
        self.texts.append(result.text)


def test_first_append_sends_immediately_and_buffers_rest_until_interval() -> None:
    """Early text is visible at once; later text waits for the interval so a
    fast token stream does not flood the client, without losing any bytes."""
    sender = _RecordingSender()
    stream = TextDeltaStream(sender, min_interval_sec=2.0)

    async def scenario() -> None:
        await stream.append("a")
        await stream.append("b")
        await stream.append("c")
        await asyncio.sleep(2.0)
        await stream.append("d")
        await stream.flush()

    _ = run_on_virtual_time(scenario())

    assert "".join(sender.texts) == "abcd"
    assert sender.texts[0] == "a"


def test_end_message_adds_exactly_one_trailing_newline() -> None:
    """Readers join deltas verbatim, so each message needs its own terminator
    to stay separable from the next one."""
    sender = _RecordingSender()
    stream = TextDeltaStream(sender, min_interval_sec=None)

    async def scenario() -> None:
        await stream.append("hello")
        await stream.end_message()
        await stream.append("done\n")
        await stream.end_message()
        await stream.end_message()
        await stream.flush()

    _ = run_on_virtual_time(scenario())

    assert "".join(sender.texts) == "hello\ndone\n"


def test_flush_sends_tail_and_never_sends_empty() -> None:
    """A tail that never filled a batch still reaches the reader; an idle
    flush does not emit a zero-length delta that readers would append."""
    sender = _RecordingSender()
    stream = TextDeltaStream(sender, min_interval_sec=None)

    async def scenario() -> None:
        await stream.append("x")
        await stream.flush()
        await stream.flush()

    _ = run_on_virtual_time(scenario())

    assert sender.texts == ["x"]


def test_interval_bound_holds_for_fast_token_stream() -> None:
    """A token-rate stream stays bounded: first send plus one per interval
    plus the tail, instead of one partial per token."""
    sender = _RecordingSender()
    stream = TextDeltaStream(sender, min_interval_sec=2.0)

    async def scenario() -> None:
        for _ in range(1000):
            await stream.append("t")
            await asyncio.sleep(0.01)
        await stream.flush()

    _ = run_on_virtual_time(scenario())

    assert "".join(sender.texts) == "t" * 1000
    assert len(sender.texts) <= 5 + 1 + 1


def test_send_failure_propagates() -> None:
    """A lost delivery must fail the run rather than silently drop text the
    reader will never see."""

    class _FailingSender:
        async def send(
            self,
            result: code_action.RunActionResult | code_action.RunActionPartialResult,
        ) -> None:
            _ = result
            raise RuntimeError("offline")

    async def scenario() -> None:
        stream = TextDeltaStream(
            typing.cast(code_action.PartialResultSender, _FailingSender()),
            min_interval_sec=None,
        )
        with pytest.raises(RuntimeError, match="offline"):
            await stream.append("lost")

    _ = run_on_virtual_time(scenario())


def test_identical_consecutive_messages_both_arrive() -> None:
    """A backend repeating itself is streamed text, not a duplicate to drop;
    skipping it would lose part of the answer."""
    sender = _RecordingSender()
    stream = TextDeltaStream(sender, min_interval_sec=None)

    async def scenario() -> None:
        await stream.append("same")
        await stream.end_message()
        await stream.append("same")
        await stream.end_message()

    _ = run_on_virtual_time(scenario())

    assert "".join(sender.texts) == "same\nsame\n"
