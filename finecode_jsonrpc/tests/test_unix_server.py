"""Unix-socket server for the Hub (Task 1.2)."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path

import pytest

from finecode_jsonrpc import (
    SocketPathInUse,
    SocketPathTooLong,
    StreamServerTransport,
    TransportLimits,
    start_unix_server,
)
from finecode_jsonrpc.unix_server import MAX_SOCKET_PATH_BYTES, _max_socket_path_bytes

LIMITS = TransportLimits(max_frame_bytes=1024 * 1024, max_queued_bytes=1024 * 1024)


def _overlong_path(tmp_path: Path) -> Path:
    prefix = str(tmp_path)
    padding = MAX_SOCKET_PATH_BYTES + 1 - len(os.fsencode(prefix)) - 1
    assert padding > 0
    candidate = tmp_path / ("x" * padding)
    assert len(os.fsencode(str(candidate))) == MAX_SOCKET_PATH_BYTES + 1
    return candidate


@pytest.mark.parametrize(
    ("platform", "expected"),
    [("linux", 107), ("darwin", 103), ("freebsd14", 103)],
)
def test_socket_path_bound_matches_platform_sun_path(
    platform: str, expected: int
) -> None:
    # sun_path is 108 bytes on Linux and 104 on macOS/BSD; one byte is the NUL.
    assert _max_socket_path_bytes(platform) == expected


async def _wait_until_closed(transport: StreamServerTransport) -> None:
    closed = asyncio.Event()

    async def _mark_closed() -> None:
        closed.set()

    transport.on_exit(_mark_closed)
    await closed.wait()


async def test_unix_server_socket_mode_and_cleanup(tmp_path: Path) -> None:
    path = tmp_path / "hub.sock"
    seen: list[StreamServerTransport] = []

    async def _on_connection(transport: StreamServerTransport) -> None:
        seen.append(transport)
        await _wait_until_closed(transport)

    handle = await start_unix_server(path, _on_connection, limits=LIMITS)
    try:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert seen == []
        _reader, writer = await asyncio.open_unix_connection(str(path))
        for _ in range(200):
            if seen:
                break
            await asyncio.sleep(0.01)
        assert len(seen) == 1
        writer.close()
    finally:
        await handle.close()
    assert not path.exists()


async def test_unix_server_refuses_too_long_and_existing_path(tmp_path: Path) -> None:
    async def _on_connection(transport: StreamServerTransport) -> None:
        await _wait_until_closed(transport)

    overlong = _overlong_path(tmp_path)
    with pytest.raises(SocketPathTooLong) as exc_info:
        await start_unix_server(overlong, _on_connection, limits=LIMITS)
    assert exc_info.value.path == overlong
    assert exc_info.value.limit == MAX_SOCKET_PATH_BYTES

    occupied = tmp_path / "busy.sock"
    _ = occupied.write_text("mine")
    with pytest.raises(SocketPathInUse) as in_use_info:
        await start_unix_server(occupied, _on_connection, limits=LIMITS)
    assert in_use_info.value.path == occupied
    assert occupied.read_text() == "mine"

    seen: list[StreamServerTransport] = []
    short = tmp_path / "ok.sock"

    async def _record(transport: StreamServerTransport) -> None:
        seen.append(transport)
        await _wait_until_closed(transport)

    handle = await start_unix_server(short, _record, limits=LIMITS)
    try:
        with pytest.raises(SocketPathInUse):
            await start_unix_server(short, _on_connection, limits=LIMITS)
        assert seen == []
    finally:
        await handle.close()
