"""The resident Hub server: JSON-RPC 2.0 API over a Unix socket."""

from __future__ import annotations

import argparse
import asyncio
import collections.abc
import contextlib
import fcntl
import os
import stat
import sys
import typing
from pathlib import Path

from finecode_jsonrpc import (
    InvalidFrame,
    InvalidFrameKind,
    JsonObject,
    StreamServerTransport,
    TransportLimits,
    start_unix_server,
)
from loguru import logger

from . import __version__, model, wire
from .boundaries.docker import DockerEngine
from .boundaries.engine import ContainerEngine
from .boundaries.lifetime import BoundariesRun
from .boundaries.telemetry import delete_retired, sweep
from .catalogue import release_catalogue
from .config import read_hub_config
from .engine import Engine, OperationCatalogue, ProgressSink
from .errors import Concerns, HubRefusal, ReasonName
from .model import API_VERSION
from .paths import HubPaths, InstallIdentity, check_socket_path, ensure_state_dir
from .records import (
    InstallEntry,
    Registry,
    StateLock,
    read_registry,
    start_failure_to_json,
    update_registry,
    write_record_atomic,
)

REFUSAL_CODE = -32001
METHOD_NOT_FOUND_CODE = -32601

_SERVER_LIMITS = TransportLimits(
    max_frame_bytes=1024 * 1024, max_queued_bytes=4 * 1024 * 1024
)


class LifetimeCondition(typing.Protocol):
    """Something outside the server that keeps it alive while true."""

    async def keeps_alive(self) -> bool: ...


class _Connection:
    """One client connection: handshake state, subscriptions and sending."""

    def __init__(self, server: _Server, transport: StreamServerTransport) -> None:
        self._server = server
        self._transport = transport
        self.handshaked = False
        self.alive = True
        self._closed_event = asyncio.Event()
        transport.on_exit(self._on_exit)
        transport.on_invalid_frame(self._on_invalid_frame)

    async def run(self) -> None:
        self._transport.on_message(self._handle_message)
        await self._closed_event.wait()

    async def _on_exit(self) -> None:
        self.alive = False
        self._closed_event.set()

    async def _on_invalid_frame(self, frame: InvalidFrame) -> None:
        if frame.kind is InvalidFrameKind.FRAME_TOO_LARGE:
            self._send_error(
                None,
                self._server._refusal(
                    ReasonName.REQUEST_TOO_LARGE,
                    f"Frame exceeds the {frame.declared_length} byte limit",
                    limit=self._server._limits.max_frame_bytes,
                ),
            )
        elif frame.kind is InvalidFrameKind.QUEUE_FULL:
            logger.warning("client-too-slow: dropping a connection that does not read")
            with contextlib.suppress(Exception):
                self._transport.send(
                    {
                        "jsonrpc": "2.0",
                        "method": "hub/disconnected",
                        "params": {"reason": "client-too-slow"},
                    }
                )
        else:
            self._send_error(
                None,
                self._server._refusal(
                    ReasonName.INVALID_REQUEST,
                    f"Invalid frame: {frame.kind.value}",
                    cause=frame.kind.value,
                ),
            )

    @property
    def closed(self) -> bool:
        return not self.alive

    def progress(self, event: model.ProgressEvent) -> None:
        self._send_notification(
            "hub/progress", wire.as_json(wire.progress_event_to_wire(event))
        )

    def finished(self, event: model.FinishedEvent) -> None:
        self._send_notification(
            "hub/finished", wire.as_json(wire.finished_event_to_wire(event))
        )

    def _send_notification(self, method: str, params: typing.Any) -> None:
        try:
            self._transport.send({"jsonrpc": "2.0", "method": method, "params": params})
        except Exception:
            logger.debug(f"Could not notify {method}; dropping connection")
            self.alive = False

    def _send_result(self, request_id: typing.Any, result: typing.Any) -> None:
        try:
            self._transport.send({"jsonrpc": "2.0", "id": request_id, "result": result})
        except Exception:
            logger.debug("Could not answer; dropping connection")
            self.alive = False

    def _send_error(
        self,
        request_id: typing.Any,
        refusal: HubRefusal | None,
        *,
        code: int = REFUSAL_CODE,
        message: str | None = None,
    ) -> None:
        if refusal is None:
            error: dict[str, typing.Any] = {"code": code, "message": message}
        else:
            error = {
                "code": REFUSAL_CODE,
                "message": refusal.message,
                "data": refusal.to_wire(),
            }
        try:
            self._transport.send({"jsonrpc": "2.0", "id": request_id, "error": error})
        except Exception:
            logger.debug("Could not answer with an error; dropping connection")
            self.alive = False

    async def _handle_message(self, message: dict[str, typing.Any]) -> None:
        method = message.get("method")
        if not isinstance(method, str):
            logger.debug("Dropping message without a method")
            return
        is_request = "id" in message
        request_id = message.get("id")
        if not self.handshaked:
            if is_request and method == "hub/handshake":
                await self._server._handle_handshake(self, request_id, message)
                return
            if is_request:
                self._send_error(
                    request_id,
                    self._server._refusal(
                        ReasonName.HANDSHAKE_REQUIRED,
                        "Send hub/handshake first",
                    ),
                )
            return
        if not is_request:
            logger.debug(f"Dropping client notification {method}")
            return
        if method == "hub/handshake":
            await self._server._handle_handshake(self, request_id, message)
            return
        await self._server._handle_request(self, request_id, method, message)


class _Server:
    """Owns the engine, the connections and the shutdown sequence."""

    def __init__(
        self,
        paths: HubPaths,
        catalogue: OperationCatalogue,
        release: str,
        *,
        container_engine: ContainerEngine | None = None,
    ) -> None:
        self._paths = paths
        self._release = release
        self._engine = Engine(
            paths=paths,
            catalogue=catalogue,
            release=release,
            container_engine=container_engine,
        )
        self._limits = _SERVER_LIMITS
        self._connections: set[_Connection] = set()
        self._shutdown = False
        self._shutdown_event = asyncio.Event()

    def _refusal(
        self, reason: ReasonName, message: str, **concerns: typing.Unpack[Concerns]
    ) -> HubRefusal:
        return HubRefusal(reason, message, **concerns)

    def _install_ref(self) -> model.InstallRef:
        install = self._paths.install
        return model.InstallRef(
            id=install.id,
            prefix=str(install.prefix),
            command=str(self._paths.command),
            socket=str(self._paths.socket_path),
        )

    async def on_connection(self, transport: StreamServerTransport) -> None:
        connection = _Connection(self, transport)
        self._connections.add(connection)
        try:
            await connection.run()
        finally:
            self._connections.discard(connection)

    def _params_dict(
        self, message: dict[str, typing.Any]
    ) -> dict[str, typing.Any] | None:
        params = message.get("params")
        return params if isinstance(params, dict) else None

    async def _handle_handshake(
        self,
        connection: _Connection,
        request_id: typing.Any,
        message: dict[str, typing.Any],
    ) -> None:
        params = self._params_dict(message)
        if params is None:
            connection._send_error(
                request_id,
                self._refusal(ReasonName.INVALID_REQUEST, "Bad handshake params"),
            )
            return
        try:
            handshake = wire.parse_handshake(typing.cast(JsonObject, params))
        except wire.WireError:
            connection._send_error(
                request_id,
                self._refusal(ReasonName.INVALID_REQUEST, "Bad handshake params"),
            )
            return
        if handshake.api_version.major != API_VERSION.major:
            connection._send_error(
                request_id,
                self._refusal(
                    ReasonName.INCOMPATIBLE_API_VERSION,
                    "Incompatible API version",
                    serverApiVersion={
                        "major": API_VERSION.major,
                        "minor": API_VERSION.minor,
                    },
                    clientApiVersion={
                        "major": handshake.api_version.major,
                        "minor": handshake.api_version.minor,
                    },
                ),
            )
            return
        connection.handshaked = True
        connection._send_result(
            request_id,
            wire.as_json(
                wire.handshake_reply_to_wire(
                    model.HandshakeReply(
                        api_version=model.API_VERSION,
                        release=self._release,
                        install=self._install_ref(),
                    )
                )
            ),
        )

    async def _handle_request(
        self,
        connection: _Connection,
        request_id: typing.Any,
        method: str,
        message: dict[str, typing.Any],
    ) -> None:
        if method == "hub/listOperations":
            connection._send_result(
                request_id,
                wire.as_json(
                    {
                        "operations": [
                            wire.operation_info_to_wire(info)
                            for info in self._engine._catalogue.infos()
                        ]
                    }
                ),
            )
            return
        if method == "hub/call":
            await self._handle_call(connection, request_id, message)
            return
        if method == "hub/subscribe":
            await self._handle_subscribe(connection, request_id, message)
            return
        if method == "hub/cancel":
            await self._handle_cancel(connection, request_id, message)
            return
        if method == "hub/replace":
            await self._handle_replace(connection, request_id, message)
            return
        connection._send_error(
            request_id,
            None,
            code=METHOD_NOT_FOUND_CODE,
            message=f"Unknown method: {method}",
        )

    async def _handle_call(
        self,
        connection: _Connection,
        request_id: typing.Any,
        message: dict[str, typing.Any],
    ) -> None:
        params = self._params_dict(message)
        if params is None:
            connection._send_error(
                request_id,
                self._refusal(ReasonName.INVALID_REQUEST, "Bad call params"),
            )
            return
        try:
            request = wire.parse_call_request(typing.cast(JsonObject, params))
        except wire.WireError:
            connection._send_error(
                request_id,
                self._refusal(ReasonName.INVALID_REQUEST, "Bad call params"),
            )
            return
        try:
            result = await self._engine.call(
                request,
                subscriber=connection if request.subscribe else None,
            )
        except HubRefusal as exc:
            connection._send_error(request_id, exc)
            return
        connection._send_result(
            request_id, wire.as_json(wire.call_result_to_wire(result))
        )

    async def _handle_subscribe(
        self,
        connection: _Connection,
        request_id: typing.Any,
        message: dict[str, typing.Any],
    ) -> None:
        params = self._params_dict(message)
        if params is None:
            connection._send_error(
                request_id,
                self._refusal(ReasonName.INVALID_REQUEST, "Bad subscribe params"),
            )
            return
        try:
            operation_id = wire.parse_operation_ref(typing.cast(JsonObject, params))
        except wire.WireError:
            connection._send_error(
                request_id,
                self._refusal(ReasonName.INVALID_REQUEST, "Bad subscribe params"),
            )
            return
        try:
            state = await self._engine.subscribe(operation_id, connection)
        except HubRefusal as exc:
            connection._send_error(request_id, exc)
            return
        connection._send_result(
            request_id, wire.as_json(wire.operation_state_to_wire(state))
        )

    async def _handle_cancel(
        self,
        connection: _Connection,
        request_id: typing.Any,
        message: dict[str, typing.Any],
    ) -> None:
        params = self._params_dict(message)
        if params is None:
            connection._send_error(
                request_id,
                self._refusal(ReasonName.INVALID_REQUEST, "Bad cancel params"),
            )
            return
        try:
            operation_id = wire.parse_operation_ref(typing.cast(JsonObject, params))
        except wire.WireError:
            connection._send_error(
                request_id,
                self._refusal(ReasonName.INVALID_REQUEST, "Bad cancel params"),
            )
            return
        try:
            self._engine.cancel(operation_id)
        except HubRefusal as exc:
            connection._send_error(request_id, exc)
            return
        connection._send_result(request_id, {})

    async def _handle_replace(
        self,
        connection: _Connection,
        request_id: typing.Any,
        message: dict[str, typing.Any],
    ) -> None:
        params = self._params_dict(message)
        if params is None:
            connection._send_error(
                request_id,
                self._refusal(ReasonName.INVALID_REQUEST, "Bad replace params"),
            )
            return
        try:
            release = wire.parse_replace(typing.cast(JsonObject, params))
        except wire.WireError:
            connection._send_error(
                request_id,
                self._refusal(ReasonName.INVALID_REQUEST, "Bad replace params"),
            )
            return
        if release == self._release:
            connection._send_error(
                request_id,
                self._refusal(
                    ReasonName.INVALID_REQUEST,
                    f"Already running release {release}",
                ),
            )
            return
        try:
            await self._engine.begin_close()
        except HubRefusal as exc:
            operation = exc.concerns.get("operation")
            operation_id = exc.concerns.get("operationId")
            if isinstance(operation, str) and isinstance(operation_id, str):
                replacement = self._refusal(
                    ReasonName.OPERATION_RUNNING,
                    exc.message,
                    operation=operation,
                    operationId=operation_id,
                    serverRelease=self._release,
                    clientRelease=release,
                )
            else:
                replacement = self._refusal(
                    ReasonName.OPERATION_RUNNING,
                    exc.message,
                    serverRelease=self._release,
                    clientRelease=release,
                )
            connection._send_error(
                request_id,
                replacement,
            )
            return
        connection._send_result(request_id, {})
        for other in list(self._connections):
            if other is connection:
                continue
            try:
                other._transport.send(
                    {
                        "jsonrpc": "2.0",
                        "method": "hub/disconnected",
                        "params": {"reason": "server-replaced"},
                    }
                )
            except Exception:
                logger.debug("Could not notify a watching connection")
        self._shutdown = True
        self._shutdown_event.set()

    async def serve_until_done(
        self,
        idle_grace_s: float,
        lifetime: collections.abc.Sequence[LifetimeCondition],
    ) -> int:
        loop = asyncio.get_running_loop()
        idle_since = loop.time()
        while not self._shutdown:
            try:
                await asyncio.wait_for(
                    self._shutdown_event.wait(),
                    timeout=max(min(idle_grace_s, 0.5), 0.01),
                )
            except TimeoutError:
                pass
            if self._shutdown:
                break
            if self._connections or self._engine.has_running():
                idle_since = loop.time()
                continue
            holds = False
            for condition in lifetime:
                if await condition.keeps_alive():
                    holds = True
                    break
            if holds:
                idle_since = loop.time()
                continue
            if loop.time() - idle_since >= idle_grace_s:
                break
        return 0


def _write_start_failure(paths: HubPaths, exc: HubRefusal) -> int:
    paths.install_dir.mkdir(parents=True, exist_ok=True)
    try:
        write_record_atomic(paths.start_failure_path, start_failure_to_json(exc))
    except OSError:
        logger.exception("Could not write the start-failure record")
    return 2


async def run_server(
    paths: HubPaths,
    *,
    catalogue: OperationCatalogue,
    release: str,
    idle_grace_s: float = 30.0,
    lifetime: collections.abc.Sequence[LifetimeCondition] = (),
    container_engine: ContainerEngine | None = None,
) -> int:
    try:
        ensure_state_dir(paths)
        check_socket_path(paths)
        read_hub_config(paths)
    except HubRefusal as exc:
        return _write_start_failure(paths, exc)

    lock_fd = os.open(paths.server_lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock_fd)
            return 0
        try:
            entry = os.lstat(paths.socket_path)
            if stat.S_ISSOCK(entry.st_mode):
                paths.socket_path.unlink()
            else:
                os.close(lock_fd)
                return _write_start_failure(
                    paths,
                    HubRefusal(
                        ReasonName.STATE_DIR_UNSAFE,
                        f"Socket path is not a socket: {paths.socket_path}",
                        path=str(paths.socket_path),
                    ),
                )
        except FileNotFoundError:
            pass
        server = _Server(paths, catalogue, release, container_engine=container_engine)
        retired: tuple[Path, ...] = ()
        try:
            with StateLock(paths).hold():
                paths.start_failure_path.unlink(missing_ok=True)

                def _record_install(registry: Registry) -> None:
                    registry.installs[paths.install.id] = InstallEntry(
                        prefix=str(paths.install.prefix),
                        command=str(paths.command),
                        socket=str(paths.socket_path),
                        release=release,
                        extra={},
                    )

                update_registry(paths.registry_path, _record_install)
                registered = frozenset(read_registry(paths.registry_path).products)
                retired = sweep(paths, registered)
        except HubRefusal as exc:
            os.close(lock_fd)
            return _write_start_failure(paths, exc)
        for retired_path in retired:
            if not delete_retired(retired_path):
                logger.warning(f"telemetry sweep: could not delete {retired_path}")
        handle = await start_unix_server(
            paths.socket_path,
            server.on_connection,
            limits=_SERVER_LIMITS,
            mode=0o600,
        )
        try:
            code = await server.serve_until_done(idle_grace_s, lifetime)
        finally:
            await handle.close()
            with contextlib.suppress(OSError):
                os.close(lock_fd)
        return code
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(lock_fd)
        raise


def main(argv: collections.abc.Sequence[str] | None = None) -> int:
    """Serve the Hub API: `python -m finecode_hub.server --state-dir ...`."""
    parser = argparse.ArgumentParser(prog="finecode_hub.server")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--install-prefix", required=True)
    args = parser.parse_args(argv)

    paths = HubPaths(
        state_dir=Path(args.state_dir),
        install=InstallIdentity.of_prefix(Path(args.install_prefix)),
    )
    engine = DockerEngine.for_server(paths)
    return asyncio.run(
        run_server(
            paths,
            catalogue=release_catalogue(paths, container_engine=engine),
            release=__version__,
            lifetime=(BoundariesRun(paths, engine),),
            container_engine=engine,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
