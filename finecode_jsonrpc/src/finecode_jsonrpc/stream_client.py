"""JSON-RPC client over a Unix-socket stream connection."""

from __future__ import annotations

import asyncio
import collections.abc
import contextlib
import json
import typing
from pathlib import Path

from loguru import logger

from .json_types import JsonObject, JsonValue
from .jsonrpc_client import JsonRpcError
from .server_transport import CHARSET, CONTENT_LENGTH_PATTERN

_CLOSE_LOCAL = "closed"
_CLOSE_EOF = "eof"
_CLOSE_FRAME_TOO_LARGE = "frame-too-large"


async def _invoke_notification(
    handler: collections.abc.Callable[
        [JsonObject | None], collections.abc.Awaitable[None]
    ],
    params: JsonObject | None,
) -> None:
    await handler(params)


class ConnectionClosed(Exception):
    """The connection ended; pending and later requests cannot be answered."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"Connection closed: {reason}")
        self.reason = reason


class JsonRpcStreamConnection:
    """A JSON-RPC 2.0 connection over an already-open Unix-socket stream."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        max_frame_bytes: int | None = None,
        readable_id: str = "",
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._max_frame_bytes = max_frame_bytes
        self._readable_id = readable_id
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[JsonValue]] = {}
        self._notifications: dict[
            str,
            collections.abc.Callable[
                [JsonObject | None], collections.abc.Awaitable[None]
            ],
        ] = {}
        self._write_lock = asyncio.Lock()
        self._reason = _CLOSE_LOCAL
        self._closed = asyncio.Event()
        self._finished = False
        self._read_task: asyncio.Task[None] | None = None
        self._notify_tasks: set[asyncio.Task[None]] = set()

    def on_notification(
        self,
        method: str,
        handler: collections.abc.Callable[
            [JsonObject | None], collections.abc.Awaitable[None]
        ],
    ) -> None:
        self._notifications[method] = handler

    async def start(self) -> None:
        if self._read_task is None:
            self._read_task = asyncio.get_running_loop().create_task(self._read_loop())

    async def request(
        self, method: str, params: JsonObject | None, *, timeout: float | None
    ) -> JsonValue:
        if self._closed.is_set():
            raise ConnectionClosed(self._reason)
        self._next_id += 1
        request_id = self._next_id
        message: dict[str, JsonValue] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            message["params"] = params
        loop = asyncio.get_running_loop()
        reply: asyncio.Future[JsonValue] = loop.create_future()
        self._pending[request_id] = reply
        try:
            await self._send(message)
        except ConnectionClosed:
            _ = self._pending.pop(request_id, None)
            raise
        try:
            if timeout is None:
                return await reply
            return await asyncio.wait_for(reply, timeout)
        except TimeoutError:
            _ = self._pending.pop(request_id, None)
            raise
        except asyncio.CancelledError:
            _ = self._pending.pop(request_id, None)
            raise

    async def notify(self, method: str, params: JsonObject | None) -> None:
        if self._closed.is_set():
            raise ConnectionClosed(self._reason)
        message: dict[str, JsonValue] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        await self._send(message)

    async def close(self) -> None:
        self._finish(_CLOSE_LOCAL)
        task, self._read_task = self._read_task, None
        if task is not None:
            _ = task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        with contextlib.suppress(Exception):
            self._writer.close()

    async def wait_closed(self) -> str:
        await self._closed.wait()
        return self._reason

    async def _send(self, message: dict[str, JsonValue]) -> None:
        body = json.dumps(message)
        header = (
            f"Content-Length: {len(body.encode(CHARSET))}\r\n"
            f"Content-Type: application/vscode-jsonrpc; charset={CHARSET}\r\n\r\n"
        )
        data = (header + body).encode(CHARSET)
        async with self._write_lock:
            try:
                self._writer.write(data)
                await self._writer.drain()
            except OSError as exc:
                self._finish(str(exc) or type(exc).__name__)
                raise ConnectionClosed(self._reason) from exc

    def _finish(self, reason: str) -> None:
        if self._finished:
            return
        self._finished = True
        self._reason = reason
        for pending_id, future in list(self._pending.items()):
            if not future.done():
                future.set_exception(ConnectionClosed(reason))
            _ = self._pending.pop(pending_id, None)
        self._pending.clear()
        self._closed.set()

    async def _read_loop(self) -> None:
        reason = _CLOSE_EOF
        try:
            content_length = 0
            while True:
                try:
                    header = await self._reader.readline()
                except ConnectionResetError as exc:
                    reason = str(exc) or type(exc).__name__
                    break
                except ValueError as exc:
                    logger.warning(f"Read error | {self._readable_id}: {exc}")
                    break
                if not header:
                    break
                if not content_length:
                    match = CONTENT_LENGTH_PATTERN.fullmatch(header)
                    if match:
                        content_length = int(match.group(1))
                        if (
                            self._max_frame_bytes is not None
                            and content_length > self._max_frame_bytes
                        ):
                            reason = _CLOSE_FRAME_TOO_LARGE
                            break
                    continue
                if content_length and not header.strip():
                    try:
                        body = await self._reader.readexactly(content_length)
                    except (asyncio.IncompleteReadError, ConnectionResetError):
                        break
                    content_length = 0
                    if not body:
                        continue
                    self._dispatch(body)
        except asyncio.CancelledError:
            reason = _CLOSE_LOCAL
            raise
        except OSError as exc:
            reason = str(exc) or type(exc).__name__
        finally:
            self._finish(reason)

    def _dispatch(self, body: bytes) -> None:
        try:
            text = body.decode(CHARSET)
        except UnicodeDecodeError:
            logger.warning(f"Dropping non-UTF-8 frame | {self._readable_id}")
            return
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            logger.warning(f"Dropping non-JSON frame | {self._readable_id}")
            return
        if not isinstance(message, dict):
            logger.warning(f"Dropping non-object frame | {self._readable_id}")
            return
        if "method" in message and "id" not in message:
            self._dispatch_notification(message)
        elif "id" in message and "method" not in message:
            self._dispatch_response(message)
        else:
            logger.warning(f"Dropping malformed frame | {self._readable_id}")

    def _dispatch_notification(self, message: dict[str, typing.Any]) -> None:
        method = message.get("method")
        if not isinstance(method, str):
            return
        handler = self._notifications.get(method)
        params = message.get("params")
        if handler is None:
            logger.debug(f"No handler for notification {method} | {self._readable_id}")
            return
        if params is not None and not isinstance(params, dict):
            logger.warning(
                f"Dropping notification with bad params {method} | {self._readable_id}"
            )
            return
        loop = asyncio.get_running_loop()
        tracked = loop.create_task(
            _invoke_notification(handler, typing.cast(JsonObject | None, params))
        )
        self._notify_tasks.add(tracked)
        tracked.add_done_callback(self._notify_tasks.discard)

        def _log_failure(task: asyncio.Task[None]) -> None:
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                logger.exception(
                    f"Error in notification handler {method} | {self._readable_id}: {exc}"
                )

        tracked.add_done_callback(_log_failure)

    def _dispatch_response(self, message: dict[str, typing.Any]) -> None:
        request_id = message.get("id")
        if not isinstance(request_id, int):
            logger.warning(f"Dropping response with bad id | {self._readable_id}")
            return
        future = self._pending.pop(request_id, None)
        if future is None or future.done():
            logger.warning(
                f"Dropping response for unknown request {request_id} | {self._readable_id}"
            )
            return
        error = message.get("error")
        if error is not None:
            if isinstance(error, dict):
                future.set_exception(
                    JsonRpcError(typing.cast(dict[str, typing.Any], error))
                )
            else:
                future.set_exception(JsonRpcError({"code": -1, "message": "Bad error"}))
            return
        future.set_result(typing.cast(JsonValue, message.get("result")))


async def connect_unix(
    path: Path, *, timeout: float, max_frame_bytes: int | None = None
) -> JsonRpcStreamConnection:
    """Open a JSON-RPC stream connection to the Unix socket at *path*."""
    reader_limit = max(65536, (max_frame_bytes or 0) + 1024)
    reader, writer = await asyncio.wait_for(
        asyncio.open_unix_connection(str(path), limit=reader_limit), timeout
    )
    connection = JsonRpcStreamConnection(
        reader, writer, max_frame_bytes=max_frame_bytes, readable_id=str(path)
    )
    await connection.start()
    return connection
