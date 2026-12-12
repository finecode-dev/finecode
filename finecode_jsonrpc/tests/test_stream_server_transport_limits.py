"""Transport limits and framing for the Hub's Unix-socket server (Task 1.2)."""

from __future__ import annotations

import asyncio
import json
import typing

from finecode_jsonrpc import (
    InvalidFrame,
    StreamServerTransport,
    TcpServerTransport,
    TransportLimits,
)


def _frame(body: bytes) -> bytes:
    return b"Content-Length: %d\r\n\r\n" % len(body) + body


class _FakeWriter:
    def __init__(self) -> None:
        self.written = bytearray()
        self.closed = False
        self.block_drain = False
        self.drain_release = asyncio.Event()
        self.drain_release.set()

    def write(self, data: bytes) -> None:
        self.written += data

    async def drain(self) -> None:
        if self.block_drain:
            await self.drain_release.wait()

    def close(self) -> None:
        self.closed = True


async def _wait_for(condition: typing.Callable[[], bool]) -> None:
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.01)
    assert condition(), "condition not met within 2 s"


async def test_tcp_transport_skips_invalid_json_and_reads_next_frame() -> None:
    reader = asyncio.StreamReader()
    writer = _FakeWriter()
    transport = TcpServerTransport(
        typing.cast(typing.Any, reader), typing.cast(typing.Any, writer)
    )
    received: list[dict[str, typing.Any]] = []

    async def _on_message(message: dict[str, typing.Any]) -> None:
        received.append(message)

    transport.on_message(_on_message)
    await transport.start()
    try:
        reader.feed_data(_frame(b"oops") + _frame(json.dumps({"ok": True}).encode()))
        await _wait_for(lambda: len(received) == 1)
        assert received == [{"ok": True}]
        assert not writer.closed
    finally:
        await transport.stop()


async def test_oversized_frame_reported_before_body_read() -> None:
    reader = asyncio.StreamReader()
    writer = _FakeWriter()
    transport = StreamServerTransport(
        typing.cast(typing.Any, reader),
        typing.cast(typing.Any, writer),
        limits=TransportLimits(max_frame_bytes=10, max_queued_bytes=1024),
    )
    invalid: list[InvalidFrame] = []
    received: list[dict[str, typing.Any]] = []

    async def _on_invalid(frame: InvalidFrame) -> None:
        invalid.append(frame)

    async def _on_message(message: dict[str, typing.Any]) -> None:
        received.append(message)

    async def _on_exit() -> None:
        exited.set()

    transport.on_invalid_frame(_on_invalid)
    transport.on_message(_on_message)
    exited = asyncio.Event()
    transport.on_exit(_on_exit)
    await transport.start()
    try:
        reader.feed_data(b"Content-Length: 100\r\n\r\n")
        await _wait_for(lambda: exited.is_set())
        assert [frame.kind.value for frame in invalid] == ["frame-too-large"]
        assert [frame.declared_length for frame in invalid] == [100]
        assert received == []
        assert writer.closed
    finally:
        await transport.stop()


async def test_non_utf8_and_non_object_bodies_reported_and_reading_continues() -> None:
    reader = asyncio.StreamReader()
    writer = _FakeWriter()
    transport = StreamServerTransport(
        typing.cast(typing.Any, reader),
        typing.cast(typing.Any, writer),
        limits=TransportLimits(max_frame_bytes=1024, max_queued_bytes=1024),
    )
    invalid: list[tuple[str, int | None]] = []
    received: list[dict[str, typing.Any]] = []

    async def _on_invalid(frame: InvalidFrame) -> None:
        invalid.append((frame.kind.value, frame.declared_length))

    async def _on_message(message: dict[str, typing.Any]) -> None:
        received.append(message)

    transport.on_invalid_frame(_on_invalid)
    transport.on_message(_on_message)
    await transport.start()
    try:
        reader.feed_data(
            _frame(b"\xff\xfe")
            + _frame(b"oops")
            + _frame(b"[1, 2]")
            + _frame(json.dumps({"ok": 1}).encode())
        )
        await _wait_for(lambda: len(received) == 1)
        assert [kind for kind, _ in invalid] == ["not-utf8", "not-json", "not-object"]
        assert received == [{"ok": 1}]
        assert not writer.closed
    finally:
        await transport.stop()


async def test_queue_full_drops_and_stops_without_blocking_sender() -> None:
    reader = asyncio.StreamReader()
    writer = _FakeWriter()
    writer.block_drain = True
    writer.drain_release.clear()
    transport = StreamServerTransport(
        typing.cast(typing.Any, reader),
        typing.cast(typing.Any, writer),
        limits=TransportLimits(max_frame_bytes=1024 * 1024, max_queued_bytes=1024),
    )
    invalid: list[tuple[str, int | None]] = []

    async def _on_invalid(frame: InvalidFrame) -> None:
        invalid.append((frame.kind.value, frame.declared_length))

    transport.on_invalid_frame(_on_invalid)
    exited = asyncio.Event()

    async def _on_exit() -> None:
        exited.set()

    transport.on_exit(_on_exit)
    await transport.start()
    try:
        for i in range(50):
            transport.send({"jsonrpc": "2.0", "id": i, "result": "x" * 200})
        await _wait_for(lambda: exited.is_set())
        assert invalid == [("queue-full", None)]
        assert writer.closed
    finally:
        writer.drain_release.set()
        await transport.stop()


async def test_content_length_counts_utf8_bytes() -> None:
    reader = asyncio.StreamReader()
    writer = _FakeWriter()
    transport = StreamServerTransport(
        typing.cast(typing.Any, reader),
        typing.cast(typing.Any, writer),
        limits=TransportLimits(
            max_frame_bytes=1024 * 1024, max_queued_bytes=1024 * 1024
        ),
    )
    await transport.start()
    try:
        transport.send({"text": "héllo 🌍"})
        await _wait_for(lambda: len(writer.written) > 0)
        raw = bytes(writer.written)
        header, _, body = raw.partition(b"\r\n\r\n")
        assert body
        declared = int(header.split(b"Content-Length: ")[1].split(b"\r\n")[0])
        assert declared == len(body)
        assert json.loads(body) == {"text": "héllo 🌍"}
    finally:
        await transport.stop()
