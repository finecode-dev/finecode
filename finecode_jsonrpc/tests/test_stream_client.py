"""Stream client over a Unix socket (Task 1.3)."""

from __future__ import annotations

import asyncio
import typing
from pathlib import Path

from finecode_jsonrpc import (
    ConnectionClosed,
    JsonRpcError,
    StreamServerTransport,
    TransportLimits,
    connect_unix,
    start_unix_server,
)

LIMITS = TransportLimits(max_frame_bytes=1024 * 1024, max_queued_bytes=1024 * 1024)


async def _serve_echo(transport: StreamServerTransport) -> None:
    received: list[dict[str, typing.Any]] = []

    async def _on_message(message: dict[str, typing.Any]) -> None:
        method = message.get("method")
        if not isinstance(method, str):
            return
        if "id" in message:
            request_id = message["id"]
            if method == "echo":
                transport.send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": message.get("params"),
                    }
                )
            elif method == "fail":
                transport.send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {
                            "code": -32001,
                            "message": "nope",
                            "data": {"reason": "x"},
                        },
                    }
                )
            elif method == "who":
                transport.send(
                    {"jsonrpc": "2.0", "id": request_id, "result": {"you": request_id}}
                )
            # "slow" is never answered.
        else:
            received.append(message)
        if method == "ping":
            transport.send({"jsonrpc": "2.0", "method": "pong", "params": {"n": 1}})

    transport.on_message(_on_message)
    closed = asyncio.Event()

    async def _mark_closed() -> None:
        closed.set()

    transport.on_exit(_mark_closed)
    await closed.wait()


async def test_request_response_and_notification_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "hub.sock"
    handle = await start_unix_server(path, _serve_echo, limits=LIMITS)
    try:
        client = await connect_unix(path, timeout=5.0)
        try:
            notes: list[tuple[str, typing.Any]] = []

            async def _on_pong(params: typing.Any) -> None:
                notes.append(("pong", params))

            client.on_notification("pong", _on_pong)
            result = await client.request("echo", {"x": 1}, timeout=5.0)
            assert result == {"x": 1}
            await client.notify("ping", {"n": 0})
            for _ in range(200):
                if notes:
                    break
                await asyncio.sleep(0.01)
            assert notes == [("pong", {"n": 1})]
        finally:
            await client.close()
    finally:
        await handle.close()


async def test_error_response_raises_jsonrpc_error_with_data(tmp_path: Path) -> None:
    path = tmp_path / "hub.sock"
    handle = await start_unix_server(path, _serve_echo, limits=LIMITS)
    try:
        client = await connect_unix(path, timeout=5.0)
        try:
            try:
                await client.request("fail", None, timeout=5.0)
            except JsonRpcError as exc:
                assert exc.code == -32001
                assert exc.data == {"reason": "x"}
            else:
                raise AssertionError("expected JsonRpcError")
        finally:
            await client.close()
    finally:
        await handle.close()


async def test_pending_requests_fail_when_server_closes(tmp_path: Path) -> None:
    path = tmp_path / "hub.sock"
    handle = await start_unix_server(path, _serve_echo, limits=LIMITS)
    client = await connect_unix(path, timeout=5.0)
    pending = asyncio.ensure_future(client.request("slow", None, timeout=30.0))
    await asyncio.sleep(0.1)
    assert not pending.done()
    await handle.close()
    try:
        await client.request("slow", None, timeout=5.0)
    except ConnectionClosed:
        pass
    else:
        raise AssertionError("expected ConnectionClosed for a new request")
    try:
        await pending
    except ConnectionClosed as exc:
        assert exc.reason
    else:
        raise AssertionError("expected ConnectionClosed for the pending request")
    assert await client.wait_closed()
    await client.close()


async def test_two_clients_served_concurrently(tmp_path: Path) -> None:
    path = tmp_path / "hub.sock"
    peers: list[StreamServerTransport] = []

    async def _serve(transport: StreamServerTransport) -> None:
        peers.append(transport)
        await _serve_echo(transport)

    handle = await start_unix_server(path, _serve, limits=LIMITS)
    try:
        first = await connect_unix(path, timeout=5.0)
        second = await connect_unix(path, timeout=5.0)
        try:
            first_notes: list[tuple[str, typing.Any]] = []
            second_notes: list[tuple[str, typing.Any]] = []

            async def _on_first(params: typing.Any) -> None:
                first_notes.append(("pong", params))

            async def _on_second(params: typing.Any) -> None:
                second_notes.append(("pong", params))

            first.on_notification("pong", _on_first)
            second.on_notification("pong", _on_second)
            first_first = await first.request("who", None, timeout=5.0)
            first_second = await first.request("who", None, timeout=5.0)
            second_first = await second.request("who", None, timeout=5.0)
            assert first_first == {"you": 1}
            assert first_second == {"you": 2}
            assert second_first == {"you": 1}
            for peer in tuple(peers):
                peer.send({"jsonrpc": "2.0", "method": "pong", "params": {"n": 2}})
            for _ in range(200):
                if first_notes and second_notes:
                    break
                await asyncio.sleep(0.01)
            assert first_notes == [("pong", {"n": 2})]
            assert second_notes == [("pong", {"n": 2})]
        finally:
            await first.close()
            await second.close()
    finally:
        await handle.close()
