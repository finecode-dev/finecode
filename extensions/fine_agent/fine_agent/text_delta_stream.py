"""Batched text deltas for agent task handlers."""

from __future__ import annotations

import asyncio

from finecode_extension_api import code_action

from fine_agent.run_agent_task_action import AgentOutputDelta

__all__ = ["TextDeltaStream"]


class TextDeltaStream:
    """Buffer answer text and send it as non-empty `AgentOutputDelta` values."""

    def __init__(
        self,
        sender: code_action.PartialResultSender,
        *,
        min_interval_sec: float | None,
    ) -> None:
        self._sender = sender
        self._min_interval_sec = min_interval_sec
        self._buffer = ""
        self._message_text = ""
        self._last_sent_at: float | None = None

    async def append(self, text: str) -> None:
        """Add `text` to the buffer and to the current message."""
        self._buffer += text
        self._message_text += text
        if self._last_sent_at is None:
            await self._send_buffered()
            return
        if self._min_interval_sec is None:
            return
        now = asyncio.get_running_loop().time()
        if now - self._last_sent_at >= self._min_interval_sec:
            await self._send_buffered()

    async def end_message(self) -> None:
        """Terminate the current message, adding one trailing newline."""
        if not self._message_text:
            return
        if not self._message_text.endswith("\n"):
            self._buffer += "\n"
            self._message_text += "\n"
        self._message_text = ""
        await self._send_buffered()

    async def flush(self) -> None:
        """Send whatever is buffered."""
        await self._send_buffered()

    async def _send_buffered(self) -> None:
        if not self._buffer:
            return
        delta = AgentOutputDelta(self._buffer)
        self._buffer = ""
        await self._sender.send(delta)
        self._last_sent_at = asyncio.get_running_loop().time()
