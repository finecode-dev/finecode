"""Unix-socket server for JSON-RPC stream transports."""

from __future__ import annotations

import asyncio
import collections.abc
import contextlib
import os
import sys
import typing
from pathlib import Path

from .server_transport import StreamServerTransport, TransportLimits


def _max_socket_path_bytes(platform: str) -> int:
    # sockaddr_un.sun_path is 108 bytes on Linux and 104 on macOS and the BSDs;
    # one byte is kept for the terminating NUL.
    if platform.startswith("linux"):
        return 107
    return 103


MAX_SOCKET_PATH_BYTES = _max_socket_path_bytes(sys.platform)


class UnixServerError(Exception):
    """The Unix-socket server could not be started or reached."""


class SocketPathTooLong(UnixServerError):
    """The socket path does not fit the platform's address bound."""

    def __init__(self, path: Path, limit: int) -> None:
        super().__init__(f"Socket path too long (over {limit} bytes): {path}")
        self.path = path
        self.limit = limit


class SocketPathInUse(UnixServerError):
    """Something already occupies the socket path."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"Socket path already in use: {path}")
        self.path = path


class UnixServerHandle:
    """A running Unix-socket server."""

    def __init__(
        self,
        path: Path,
        server: asyncio.Server,
        transports: set[StreamServerTransport],
        handlers: set[asyncio.Task[typing.Any]],
    ) -> None:
        self._path = path
        self._server = server
        self._transports = transports
        self._handlers = handlers

    @property
    def path(self) -> Path:
        return self._path

    async def close(self) -> None:
        self._server.close()
        for handler in list(self._handlers):
            _ = handler.cancel()
        await self._server.wait_closed()
        for transport in list(self._transports):
            await transport.stop()
        self._transports.clear()
        self._handlers.clear()
        with contextlib.suppress(FileNotFoundError):
            self._path.unlink()


async def start_unix_server(
    path: Path,
    on_connection: collections.abc.Callable[
        [StreamServerTransport], collections.abc.Awaitable[None]
    ],
    *,
    limits: TransportLimits,
    mode: int = 0o600,
) -> UnixServerHandle:
    """Bind *path* and serve each connection with a limited stream transport."""
    if len(os.fsencode(path)) > MAX_SOCKET_PATH_BYTES:
        raise SocketPathTooLong(path, MAX_SOCKET_PATH_BYTES)
    if path.exists() or path.is_symlink():
        raise SocketPathInUse(path)
    transports: set[StreamServerTransport] = set()
    handlers: set[asyncio.Task[typing.Any]] = set()
    # Size the reader past the largest frame this server accepts, so a bounded
    # body never trips the reader's own limit before the declared-length check.
    reader_limit = max(65536, limits.max_frame_bytes + 1024)

    async def _handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        transport = StreamServerTransport(reader, writer, str(path), limits=limits)
        transports.add(transport)
        current = asyncio.current_task()
        if current is not None:
            handlers.add(current)
        await transport.start()
        try:
            await on_connection(transport)
        finally:
            if current is not None:
                handlers.discard(current)
            transports.discard(transport)
            await transport.stop()

    server = await asyncio.start_unix_server(_handle, str(path), limit=reader_limit)
    os.chmod(path, mode)
    return UnixServerHandle(path, server, transports, handlers)
