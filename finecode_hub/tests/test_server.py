"""The resident server, exercised in process (Task 1.9, part 1)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import tempfile
import time
import typing
from pathlib import Path

import pytest
from finecode_jsonrpc import JsonObject, connect_unix
from loguru import logger

from finecode_hub.api_types import OperationScope
from finecode_hub.catalogue import release_catalogue
from finecode_hub.engine import OperationCatalogue
from finecode_hub.errors import ReasonName
from finecode_hub.paths import HubPaths, InstallIdentity
from finecode_hub.server import run_server
from tests.support.ops import make_spec

_SHORT_ROOTS: list[Path] = []


@pytest.fixture(autouse=True)
def _cleanup_short_dirs() -> typing.Iterator[None]:
    yield
    for base in _SHORT_ROOTS:
        shutil.rmtree(base, ignore_errors=True)
    _SHORT_ROOTS.clear()


def _short_state_dir(name: str) -> Path:
    base = Path(tempfile.mkdtemp(prefix="hubt-"))
    _SHORT_ROOTS.append(base)
    return base / name


def _paths_at(state_dir: Path) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity(id="0" * 16, prefix=state_dir),
    )


def _frame(body: bytes) -> bytes:
    return b"Content-Length: %d\r\n\r\n" % len(body) + body


async def _read_frame(reader: asyncio.StreamReader) -> dict[str, typing.Any]:
    content_length = 0
    while True:
        line = await reader.readline()
        assert line, "connection closed while reading a frame"
        if not content_length:
            if line.startswith(b"Content-Length: "):
                content_length = int(line.split(b":")[1].strip())
            continue
        if line.strip():
            continue
        body = await reader.readexactly(content_length)
        return typing.cast(dict[str, typing.Any], json.loads(body))


async def _send_frame(
    writer: asyncio.StreamWriter, message: dict[str, typing.Any]
) -> None:
    body = json.dumps(message).encode()
    writer.write(_frame(body))
    await writer.drain()


async def _wait_serving(paths: HubPaths) -> None:
    for _ in range(200):
        try:
            reader, writer = await asyncio.open_unix_connection(str(paths.socket_path))
        except (FileNotFoundError, ConnectionRefusedError, OSError):
            await asyncio.sleep(0.01)
            continue
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        return
    raise AssertionError("server did not start serving")


async def _handshake(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    request_id: int = 1,
    major: int = 1,
    minor: int = 0,
) -> dict[str, typing.Any]:
    await _send_frame(
        writer,
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "hub/handshake",
            "params": {
                "apiVersion": {"major": major, "minor": minor},
                "client": "test",
                "clientRelease": "test-0",
            },
        },
    )
    return await _read_frame(reader)


async def _started_server(
    paths: HubPaths,
    catalogue: OperationCatalogue | None = None,
    release: str = "0.1.0",
    idle_grace_s: float = 0.5,
) -> asyncio.Task[int]:
    task = asyncio.get_running_loop().create_task(
        run_server(
            paths=paths,
            catalogue=catalogue or release_catalogue(paths),
            release=release,
            idle_grace_s=idle_grace_s,
        )
    )
    await _wait_serving(paths)
    return task


async def _stop_server(task: asyncio.Task[int]) -> None:
    await asyncio.wait_for(task, 10.0)
    assert task.result() == 0


async def test_request_before_handshake_refused() -> None:
    paths = _paths_at(_short_state_dir("state"))
    server = await _started_server(paths)
    reader, writer = await asyncio.open_unix_connection(str(paths.socket_path))
    try:
        await _send_frame(
            writer,
            {"jsonrpc": "2.0", "id": 1, "method": "hub/listOperations"},
        )
        refused = await _read_frame(reader)
        assert refused["id"] == 1
        assert refused["error"]["code"] == -32001
        assert refused["error"]["data"]["reason"] == ReasonName.HANDSHAKE_REQUIRED.value
        hello = await _handshake(reader, writer)
        assert hello["id"] == 1
        assert hello["result"]["apiVersion"] == {"major": 1, "minor": 0}
        assert hello["result"]["release"] == "0.1.0"
        assert hello["result"]["install"]["id"] == "0" * 16
        await _send_frame(
            writer,
            {"jsonrpc": "2.0", "id": 2, "method": "hub/listOperations"},
        )
        listed = await _read_frame(reader)
        assert listed["result"] == {
            "operations": [
                {"name": "status", "scope": "query"},
                {"name": "propose_registration", "scope": "query"},
                {"name": "register_product", "scope": "product"},
                {"name": "reconfirm_product", "scope": "product"},
                {"name": "set_credentials", "scope": "product"},
                {"name": "record_supported_range", "scope": "product"},
                {"name": "set_otel", "scope": "product"},
                {"name": "unregister_product", "scope": "product"},
                {"name": "move_ownership", "scope": "product"},
                {"name": "propose_layout", "scope": "query"},
                {"name": "start", "scope": "workspace"},
                {"name": "stop", "scope": "workspace"},
                {"name": "recreate", "scope": "workspace"},
                {"name": "migrate_remote", "scope": "workspace"},
                {"name": "start_services", "scope": "product"},
                {"name": "stop_services", "scope": "product"},
            ]
        }
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        await _stop_server(server)


async def test_major_mismatch_refused_minor_accepted() -> None:
    paths = _paths_at(_short_state_dir("state"))
    server = await _started_server(paths)
    reader, writer = await asyncio.open_unix_connection(str(paths.socket_path))
    try:
        refused = await _handshake(reader, writer, request_id=1, major=2, minor=0)
        assert refused["error"]["code"] == -32001
        assert (
            refused["error"]["data"]["reason"]
            == ReasonName.INCOMPATIBLE_API_VERSION.value
        )
        assert refused["error"]["data"]["concerns"]["serverApiVersion"] == {
            "major": 1,
            "minor": 0,
        }
        assert refused["error"]["data"]["concerns"]["clientApiVersion"] == {
            "major": 2,
            "minor": 0,
        }
        ok_zero = await _handshake(reader, writer, request_id=2, major=1, minor=0)
        assert ok_zero["result"]["apiVersion"] == {"major": 1, "minor": 0}
        ok_seven = await _handshake(reader, writer, request_id=3, major=1, minor=7)
        assert ok_seven["result"]["apiVersion"] == {"major": 1, "minor": 0}
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        await _stop_server(server)


async def test_oversized_and_invalid_requests_refused_explicitly() -> None:
    paths = _paths_at(_short_state_dir("state"))
    server = await _started_server(paths)
    reader, writer = await asyncio.open_unix_connection(str(paths.socket_path))
    try:
        writer.write(b"Content-Length: 1048577\r\n\r\n")
        await writer.drain()
        refused = await _read_frame(reader)
        assert refused["id"] is None
        assert refused["error"]["code"] == -32001
        assert refused["error"]["data"]["reason"] == ReasonName.REQUEST_TOO_LARGE.value
        assert refused["error"]["data"]["concerns"]["limit"] == 1024 * 1024
        rest = await reader.read()
        assert rest == b""
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()

    reader, writer = await asyncio.open_unix_connection(str(paths.socket_path))
    try:
        writer.write(b"Content-Length: 4\r\n\r\noops")
        await writer.drain()
        refused = await _read_frame(reader)
        assert refused["id"] is None
        assert refused["error"]["code"] == -32001
        assert refused["error"]["data"]["reason"] == ReasonName.INVALID_REQUEST.value
        hello = await _handshake(reader, writer, request_id=10)
        assert hello["result"]["apiVersion"] == {"major": 1, "minor": 0}
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        await _stop_server(server)


async def test_two_clients_receive_one_operations_progress() -> None:
    go = asyncio.Event()

    async def _run(context: typing.Any, params: typing.Any) -> typing.Any:
        await go.wait()
        for step in (1, 2, 3):
            context.progress(f"e{step}")
            await asyncio.sleep(0.01)
        return {"done": True}

    paths = _paths_at(_short_state_dir("state"))
    catalogue = OperationCatalogue(
        [make_spec("op", OperationScope.WORKSPACE, run=_run)]
    )
    server = await _started_server(paths, catalogue=catalogue)
    first = await connect_unix(paths.socket_path, timeout=5.0)
    second = await connect_unix(paths.socket_path, timeout=5.0)
    try:
        first_notes: list[typing.Any] = []
        second_notes: list[typing.Any] = []

        async def _on_first(params: typing.Any) -> None:
            first_notes.append(params)

        async def _on_second(params: typing.Any) -> None:
            second_notes.append(params)

        first.on_notification("hub/progress", _on_first)
        second.on_notification("hub/progress", _on_second)
        first_done: list[typing.Any] = []
        second_done: list[typing.Any] = []

        async def _on_first_done(params: typing.Any) -> None:
            first_done.append(params)

        async def _on_second_done(params: typing.Any) -> None:
            second_done.append(params)

        first.on_notification("hub/finished", _on_first_done)
        second.on_notification("hub/finished", _on_second_done)
        await first.request(
            "hub/handshake",
            {
                "apiVersion": {"major": 1, "minor": 0},
                "client": "t",
                "clientRelease": "t",
            },
            timeout=5.0,
        )
        await second.request(
            "hub/handshake",
            {
                "apiVersion": {"major": 1, "minor": 0},
                "client": "t",
                "clientRelease": "t",
            },
            timeout=5.0,
        )
        first_call = await first.request(
            "hub/call",
            {
                "operation": "op",
                "target": {"product": "p", "workspace": "w"},
                "params": {},
                "subscribe": True,
            },
            timeout=5.0,
        )
        assert first_call["kind"] == "started"
        operation_id = first_call["operationId"]
        second_state = await second.request(
            "hub/subscribe", {"operationId": operation_id}, timeout=5.0
        )
        assert second_state["operationId"] == operation_id
        go.set()
        for _ in range(500):
            if first_done and second_done:
                break
            await asyncio.sleep(0.01)
        assert [event["seq"] for event in first_notes] == [1, 2, 3]
        assert [event["seq"] for event in second_notes] == [1, 2, 3]
        assert first_done[0]["outcome"]["status"] == "done"
        assert second_done[0]["outcome"]["status"] == "done"
    finally:
        await first.close()
        await second.close()
        await _stop_server(server)


async def test_slow_client_dropped_operation_unchanged() -> None:
    async def _blast(context: typing.Any, params: typing.Any) -> typing.Any:
        chunk = "x" * (512 * 1024)
        for step in range(20):
            context.progress(f"chunk-{step}", {"payload": chunk})
            await asyncio.sleep(0.05)
        return {"done": True}

    paths = _paths_at(_short_state_dir("state"))
    catalogue = OperationCatalogue(
        [make_spec("blast", OperationScope.WORKSPACE, run=_blast)]
    )

    async def _reading_run() -> float:
        server = await _started_server(paths, catalogue=catalogue)
        client = await connect_unix(
            paths.socket_path, timeout=10.0, max_frame_bytes=2 * 1024 * 1024
        )
        try:
            await client.request(
                "hub/handshake",
                {
                    "apiVersion": {"major": 1, "minor": 0},
                    "client": "t",
                    "clientRelease": "t",
                },
                timeout=10.0,
            )
            notes: list[typing.Any] = []
            done: list[typing.Any] = []

            async def _on_note(params: typing.Any) -> None:
                notes.append(params)

            async def _on_done(params: typing.Any) -> None:
                done.append(params)

            client.on_notification("hub/progress", _on_note)
            client.on_notification("hub/finished", _on_done)
            start = time.monotonic()
            call = await client.request(
                "hub/call",
                {
                    "operation": "blast",
                    "target": {"product": "p", "workspace": "w"},
                    "params": {},
                    "subscribe": True,
                },
                timeout=30.0,
            )
            assert call["kind"] == "started"
            for _ in range(1000):
                if done:
                    break
                await asyncio.sleep(0.01)
            assert done and done[0]["outcome"]["status"] == "done"
            assert len(notes) == 20
            return time.monotonic() - start
        finally:
            await client.close()
            await _stop_server(server)

    baseline = await _reading_run()

    server = await _started_server(paths, catalogue=catalogue)
    reader_client = await connect_unix(
        paths.socket_path, timeout=10.0, max_frame_bytes=2 * 1024 * 1024
    )
    raw_reader, raw_writer = await asyncio.open_unix_connection(str(paths.socket_path))
    records: list[str] = []
    handler = logger.add(lambda message: records.append(str(message)))
    try:
        await reader_client.request(
            "hub/handshake",
            {
                "apiVersion": {"major": 1, "minor": 0},
                "client": "t",
                "clientRelease": "t",
            },
            timeout=10.0,
        )
        await _send_frame(
            raw_writer,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "hub/handshake",
                "params": {
                    "apiVersion": {"major": 1, "minor": 0},
                    "client": "slow",
                    "clientRelease": "slow",
                },
            },
        )
        hello = await _read_frame(raw_reader)
        assert hello["result"]["apiVersion"] == {"major": 1, "minor": 0}
        await _send_frame(
            raw_writer,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "hub/call",
                "params": {
                    "operation": "blast",
                    "target": {"product": "p", "workspace": "w2"},
                    "params": {},
                    "subscribe": True,
                },
            },
        )
        started = await _read_frame(raw_reader)
        assert started["result"]["kind"] == "started"
        done: list[typing.Any] = []

        async def _on_done(params: typing.Any) -> None:
            done.append(params)

        reader_client.on_notification("hub/finished", _on_done)
        reading = await reader_client.request(
            "hub/call",
            {
                "operation": "blast",
                "target": {"product": "p", "workspace": "w3"},
                "params": {},
                "subscribe": True,
            },
            timeout=60.0,
        )
        assert reading["kind"] == "started"
        start = time.monotonic()
        for _ in range(1000):
            if done:
                break
            await asyncio.sleep(0.01)
        slow_duration = time.monotonic() - start
        assert done and done[0]["outcome"]["status"] == "done"
        assert slow_duration <= 2 * baseline
        assert any("client-too-slow" in record for record in records)

        async def _drain() -> None:
            while True:
                chunk = await asyncio.wait_for(raw_reader.read(65536), timeout=10.0)
                if not chunk:
                    return

        await _drain()
    finally:
        logger.remove(handler)
        raw_writer.close()
        with contextlib.suppress(Exception):
            await raw_writer.wait_closed()
        await reader_client.close()
        await _stop_server(server)


async def test_bad_params_answered_with_todays_messages() -> None:
    """Each method with a missing key is invalid-request; extra keys pass."""
    paths = _paths_at(_short_state_dir("state"))
    server = await _started_server(paths)
    reader, writer = await asyncio.open_unix_connection(str(paths.socket_path))
    try:
        hello = await _handshake(reader, writer)
        assert "result" in hello
        cases: list[tuple[str, JsonObject, str]] = [
            (
                "hub/handshake",
                {"client": "t", "clientRelease": "t"},
                "Bad handshake params",
            ),
            (
                "hub/call",
                {"target": {"product": None, "workspace": None}},
                "Bad call params",
            ),
            ("hub/subscribe", {}, "Bad subscribe params"),
            ("hub/cancel", {}, "Bad cancel params"),
            ("hub/replace", {}, "Bad replace params"),
        ]
        request_id = 100
        for method, params, message in cases:
            await _send_frame(
                writer,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                },
            )
            answered = await _read_frame(reader)
            assert answered["id"] == request_id
            assert answered["error"]["code"] == -32001
            assert (
                answered["error"]["data"]["reason"] == ReasonName.INVALID_REQUEST.value
            )
            assert answered["error"]["message"] == message
            request_id += 1
        await _send_frame(
            writer,
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "hub/call",
                "params": {
                    "operation": "status",
                    "target": "not-an-object",
                    "params": {},
                    "subscribe": False,
                },
            },
        )
        refused_target = await _read_frame(reader)
        assert refused_target["id"] == request_id
        assert refused_target["error"]["data"]["reason"] == "invalid-request"
        request_id += 1
        await _send_frame(
            writer,
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "hub/listOperations",
                "params": {"futureKey": 1},
            },
        )
        listed = await _read_frame(reader)
        assert listed["id"] == request_id
        assert listed["result"] == {
            "operations": [
                {"name": "status", "scope": "query"},
                {"name": "propose_registration", "scope": "query"},
                {"name": "register_product", "scope": "product"},
                {"name": "reconfirm_product", "scope": "product"},
                {"name": "set_credentials", "scope": "product"},
                {"name": "record_supported_range", "scope": "product"},
                {"name": "set_otel", "scope": "product"},
                {"name": "unregister_product", "scope": "product"},
                {"name": "move_ownership", "scope": "product"},
                {"name": "propose_layout", "scope": "query"},
                {"name": "start", "scope": "workspace"},
                {"name": "stop", "scope": "workspace"},
                {"name": "recreate", "scope": "workspace"},
                {"name": "migrate_remote", "scope": "workspace"},
                {"name": "start_services", "scope": "product"},
                {"name": "stop_services", "scope": "product"},
            ]
        }
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        await _stop_server(server)


async def test_boolean_where_int_required_refused() -> None:
    """A handshake with major:true is refused (X5: booleans are not integers)."""
    paths = _paths_at(_short_state_dir("state"))
    server = await _started_server(paths)
    reader, writer = await asyncio.open_unix_connection(str(paths.socket_path))
    try:
        await _send_frame(
            writer,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "hub/handshake",
                "params": {
                    "apiVersion": {"major": True, "minor": 0},
                    "client": "test",
                    "clientRelease": "test-0",
                },
            },
        )
        answered = await _read_frame(reader)
        assert answered["id"] == 1
        assert answered["error"]["code"] == -32001
        assert answered["error"]["data"]["reason"] == ReasonName.INVALID_REQUEST.value
        assert answered["error"]["message"] == "Bad handshake params"
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        await _stop_server(server)
