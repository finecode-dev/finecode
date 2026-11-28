import asyncio
import collections.abc
import typing

from finecode_extension_api import code_action
from loguru import logger

from finecode_extension_runner import coverage_sink
from finecode_extension_runner._converter import converter as _converter


class PartialResultSender:
    # send partial results not more often than every `wait_time_ms` ms. Only the
    # last one can be sent immediately.
    def __init__(self, sender: collections.abc.Callable, wait_time_ms: int) -> None:
        self.sender = sender
        self.wait_time_ms = wait_time_ms

        self.scheduled_task: asyncio.Task | None = None
        self.results_scheduled_to_send_by_token: dict[
            str | int,
            code_action.RunActionResult | code_action.RunActionPartialResult,
        ] = {}
        self.formats_by_token: dict[str | int, list[str]] = {}
        # A render/serialization failure while sending a separate-type partial.
        # The detached timer flush stashes it here instead of dropping it; the
        # next `send_all_immediately` re-raises it so the run fails there.
        self._flush_error: Exception | None = None

    async def schedule_sending(
        self,
        token: int | str,
        value: code_action.RunActionResult | code_action.RunActionPartialResult,
        result_formats: list[str] | None = None,
    ) -> None:
        logger.trace(
            f"PartialResultSender: schedule_sending for token={token}, value_type={type(value).__name__}"
        )
        if isinstance(value, code_action.RunActionPartialResult):
            await self._schedule_separate(token, value, result_formats)
            return
        # Streamed side: fold the run's sink into this partial before it is
        # serialized. A streamed partial is sent mid-run, so the end-of-run
        # fold alone would never reach it — a bridge that sends a fresh result
        # (inspect_code's per-project blocks) would silently drop the miss.
        coverage_sink.fold_into(value)
        if token not in self.results_scheduled_to_send_by_token:
            # The accumulator retains the same object the handler passed, so
            # storing it here as well would merge every later send into one
            # object twice. Copy, with the same round-trip the async-generator
            # path performs — after the fold, so the fold is not normalized
            # away by the round-trip.
            self.results_scheduled_to_send_by_token[token] = typing.cast(
                code_action.RunActionResult,
                _converter.structure(_converter.unstructure(value), type(value)),
            )
        else:
            typing.cast(
                code_action.RunActionResult,
                self.results_scheduled_to_send_by_token[token],
            ).update(value)
        if result_formats is not None:
            self.formats_by_token[token] = result_formats

        self._ensure_timer_task()

    async def _schedule_separate(
        self,
        token: int | str,
        value: code_action.RunActionPartialResult,
        result_formats: list[str] | None,
    ) -> None:
        # Separate-type partials carry no coverage, so the sink is never
        # folded into them. Same-type sends fold with the type's own update()
        # in send order; a concrete-type change ends the window — the buffered
        # value is flushed first, then a new window starts.
        existing = self.results_scheduled_to_send_by_token.get(token)
        if existing is not None and type(existing) is not type(value):
            formats = self.formats_by_token.pop(token, None)
            try:
                self.sender(token, existing, formats)
            except Exception as exc:  # noqa: BLE001 - any flush failure is stashed, never escapes
                if self._flush_error is None:
                    self._flush_error = exc
            existing = None
        if existing is None:
            # Copy, as the result-typed path does: the handler retains its
            # object while this window accumulates into the stored one.
            self.results_scheduled_to_send_by_token[token] = _converter.structure(
                _converter.unstructure(value), type(value)
            )
        else:
            existing.update(value)
        if result_formats is not None:
            self.formats_by_token[token] = result_formats

        self._ensure_timer_task()

    def _ensure_timer_task(self) -> None:
        if self.scheduled_task is None:
            self.scheduled_task = asyncio.create_task(self._wait_and_send())

    def _take_flush_error(self) -> Exception | None:
        error = self._flush_error
        self._flush_error = None
        return error

    async def send_all_immediately(self) -> None:
        logger.trace(
            f"PartialResultSender: send_all_immediately, pending_tokens={list(self.results_scheduled_to_send_by_token.keys())}"
        )
        if self.scheduled_task is not None:
            self.scheduled_task.cancel()
            self.scheduled_task = None

        try:
            self._send_all()
        except Exception:
            self._flush_error = None
            raise
        stashed = self._take_flush_error()
        if stashed is not None:
            raise stashed

    async def _wait_and_send(self) -> None:
        await asyncio.sleep(self.wait_time_ms / 1000)
        try:
            self._send_all()
        except Exception as exc:
            # A stashed separate-type failure is re-raised at the next flush
            # point instead; anything else keeps today's never-retrieved task
            # behaviour for result-typed runs.
            if self._flush_error is not exc:
                raise
            logger.debug(f"PartialResultSender: deferred flush failure: {exc}")
        finally:
            self.scheduled_task = None

    def _send_all(self) -> None:
        count = 0
        while True:
            try:
                token, value = self.results_scheduled_to_send_by_token.popitem()
            except KeyError:
                break

            count += 1
            formats = self.formats_by_token.pop(token, None)
            logger.trace(f"PartialResultSender: _send_all sending token={token}")
            try:
                self.sender(token, value, formats)
            except Exception as exc:
                if (
                    isinstance(value, code_action.RunActionPartialResult)
                    and self._flush_error is None
                ):
                    self._flush_error = exc
                raise
        logger.trace(f"PartialResultSender: _send_all done, sent {count} results")
