"""Extension Runner server.

Replaces the former pygls-based ``CustomLanguageServer``.  The server is built
directly on :class:`finecode_jsonrpc.JsonRpcServerSession` — no LSP abstraction
layer is used.  The WM↔ER protocol is custom JSON-RPC; the only LSP-derived
method names that are kept are the handshake (``initialize`` / ``initialized``),
text document notifications (``textDocument/did*``), and lifecycle
(``shutdown`` / ``exit``).

All former ``workspace/executeCommand`` routes are replaced by direct method
names: ``actions/run``, ``finecodeRunner/updateConfig``, etc.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import dataclasses
import functools
import importlib
import io
import json
import os
import pathlib
import sys
import threading
import typing

import finecode_jsonrpc as finecode_jsonrpc_module
from cattrs import Converter
from cattrs.gen import make_dict_structure_fn, make_dict_unstructure_fn, override
from finecode_extension_api import code_action
from finecode_extension_api import textstyler as _textstyler
from finecode_extension_api.interfaces import (
    ifileeditor,
    iprojectinfoprovider,
)
from finecode_extension_api.phase_timing_runtime import (
    get_phase_timing_binding,
    set_phase_timing_binding,
)
from loguru import logger

from finecode_extension_runner import (
    context,
    coverage_sink,
    delegation_ledger,
    er_errors,
    er_lag_monitor,
    er_telemetry,
    er_wal,
    global_state,
    logs,
    owned_commands,
    process_slots,
    run_context,
    schemas,
    services,
    work_slots,
)
from finecode_extension_runner._converter import converter as _converter
from finecode_extension_runner._services import merge_results as merge_results_service
from finecode_extension_runner._services import run_action as run_action_service
from finecode_extension_runner.di import bootstrap as di_bootstrap
from finecode_extension_runner.impls import (
    _delegated_progress,
)
from finecode_extension_runner.impls import (
    project_action_runner as project_action_runner_module,
)
from finecode_extension_runner.shared_telemetry import providers as shared_providers
from finecode_extension_runner.shared_telemetry.health import (
    HealthEmitter,
    register_health_metrics,
)
from finecode_extension_runner.shared_telemetry.phase_spans import (
    OtelPhaseTimingBinding,
)

# ---------------------------------------------------------------------------
# Protocol types
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class Position:
    line: int
    character: int


@dataclasses.dataclass
class Range:
    start: Position
    end: Position


@dataclasses.dataclass
class TextEdit:
    range: Range
    new_text: str


@dataclasses.dataclass
class TextDocumentContentChangePartial:
    range: Range
    text: str


@dataclasses.dataclass
class TextDocumentContentChangeWhole:
    text: str


@dataclasses.dataclass
class TextDocumentId:
    uri: str
    version: int | None = None


@dataclasses.dataclass
class TextDocumentItem:
    uri: str
    text: str


@dataclasses.dataclass
class TextDocumentEdit:
    text_document: TextDocumentId
    edits: list[TextEdit]


@dataclasses.dataclass
class WorkspaceEdit:
    document_changes: list[TextDocumentEdit]


@dataclasses.dataclass
class ApplyWorkspaceEditParams:
    edit: WorkspaceEdit


@dataclasses.dataclass
class DidOpenTextDocumentParams:
    text_document: TextDocumentItem


@dataclasses.dataclass
class DidCloseTextDocumentParams:
    text_document: TextDocumentId


@dataclasses.dataclass
class DidChangeTextDocumentParams:
    text_document: TextDocumentId
    content_changes: list[
        TextDocumentContentChangePartial | TextDocumentContentChangeWhole
    ]


# JSON-RPC error code signalling that the WM should reinstall the env and restart the ER.
# Value is in the implementation-defined server error range (-32000 to -32099).
_ENV_REINSTALL_NEEDED_ERROR_CODE = -32001

# Appended to a WM-timeout error. The combined budget bounds ER startup and
# prepare-envs' per-project env work, but most other action runs escape it, so a
# timeout is not evidence that a wide run was throttled (ADR-0094).
_WM_STARVATION_HINT = (
    "This usually means the WM's event loop was starved of CPU by many "
    "extension runners starting or running subprocesses at once. Lowering "
    "FINECODE_MAX_CONCURRENT_PROCESSES bounds ER startup and prepare-envs' "
    "per-project env work, so the combined budget leaves at least one core "
    "free; most other action runs are still granted a slot when the budget is "
    "exhausted, so a wide `run` is not bounded by it "
    "(see docs/guides/wm-server-internals.md#process-budget)."
)

# Converter for the protocol types — handles camelCase ↔ snake_case.
_protocol_converter = Converter()

_protocol_converter.register_structure_hook(
    TextDocumentContentChangePartial | TextDocumentContentChangeWhole,
    lambda d, _: (
        _protocol_converter.structure(d, TextDocumentContentChangePartial)
        if "range" in d
        else _protocol_converter.structure(d, TextDocumentContentChangeWhole)
    ),
)

for _cls, _renames in [
    (DidOpenTextDocumentParams, {"text_document": override(rename="textDocument")}),
    (DidCloseTextDocumentParams, {"text_document": override(rename="textDocument")}),
    (
        DidChangeTextDocumentParams,
        {
            "text_document": override(rename="textDocument"),
            "content_changes": override(rename="contentChanges"),
        },
    ),
]:
    _protocol_converter.register_structure_hook(
        _cls, make_dict_structure_fn(_cls, _protocol_converter, **_renames)
    )

_protocol_converter.register_unstructure_hook(
    TextEdit,
    make_dict_unstructure_fn(
        TextEdit, _protocol_converter, new_text=override(rename="newText")
    ),
)
_protocol_converter.register_unstructure_hook(
    TextDocumentEdit,
    make_dict_unstructure_fn(
        TextDocumentEdit,
        _protocol_converter,
        text_document=override(rename="textDocument"),
    ),
)
_protocol_converter.register_unstructure_hook(
    WorkspaceEdit,
    make_dict_unstructure_fn(
        WorkspaceEdit,
        _protocol_converter,
        document_changes=override(rename="documentChanges"),
    ),
)


# ---------------------------------------------------------------------------
# ErServer
# ---------------------------------------------------------------------------


async def _wait_for_any(*events: asyncio.Event) -> None:
    """Return as soon as any of *events* is set.

    The losing waiters are cancelled and awaited, so no task outlives the call.
    """
    waiters = [asyncio.create_task(event.wait()) for event in events]
    try:
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)


class ErServer:
    """Extension Runner JSON-RPC server.

    Backed by :class:`~finecode_jsonrpc.JsonRpcServerSession` and one of the
    server transports from :mod:`finecode_jsonrpc.server_transport`.
    """

    def __init__(self) -> None:
        self._session = finecode_jsonrpc_module.JsonRpcServerSession(
            tracing=er_telemetry.JsonRpcTracingHooks(),
            hop_observer=er_telemetry.hop_observer(),
        )
        self._telemetry_setup_result: dict[str, typing.Any] | None = None
        self._lag_monitor: er_lag_monitor.ErLagMonitor | None = None
        self._finecode_async_tasks: list[asyncio.Task] = []
        self._finecode_exit_stack = contextlib.AsyncExitStack()
        self._finecode_file_editor_session: ifileeditor.IFileEditorProviderSession
        # Held explicitly rather than parked in `_finecode_exit_stack`: a config
        # update replaces the session, and an exit stack cannot release one entry
        # out of order.
        self._finecode_file_editor_session_cm: (
            contextlib.AbstractAsyncContextManager | None
        ) = None
        self._finecode_file_operation_author = ifileeditor.FileOperationAuthor(
            id="FineCode_Extension_Runner_Server"
        )
        self._stop_event = threading.Event()
        self._async_exit_event = asyncio.Event()
        self._tcp_server: asyncio.Server | None = None
        self._runner_context: context.RunnerContext | None = None
        self._wal_writer: er_wal.ErWalWriter | None = None

    # ------------------------------------------------------------------
    # Server → client helpers
    # ------------------------------------------------------------------

    def send_progress_sync(self, token: int | str, value: str) -> None:
        """Send ``$/progress`` notification (thread-safe, fire-and-forget)."""
        self._session._transport.send(  # type: ignore[union-attr]
            {
                "jsonrpc": "2.0",
                "method": "$/progress",
                "params": {"token": token, "value": value},
            }
        )

    def send_user_message_notification(self, message: str, level: str) -> None:
        """Send ``er/userMessage`` notification (thread-safe, fire-and-forget)."""
        self._session._transport.send(  # type: ignore[union-attr]
            {
                "jsonrpc": "2.0",
                "method": "er/userMessage",
                "params": {"message": message, "type": level},
            }
        )

    def send_log_records_notification(self, records: list[dict]) -> None:
        """Send ``er/logRecords`` notification (thread-safe, fire-and-forget)."""
        self._session._transport.send(  # type: ignore[union-attr]
            {
                "jsonrpc": "2.0",
                "method": "er/logRecords",
                "params": {"records": records},
            }
        )

    async def workspace_apply_edit_async(
        self, params: ApplyWorkspaceEditParams
    ) -> dict:
        """Send ``workspace/applyEdit`` request to the WM and return result."""
        return await self._session.send_request(
            "workspace/applyEdit", _protocol_converter.unstructure(params)
        )

    async def send_request_to_wm(self, method: str, params: dict) -> typing.Any:
        """Send an arbitrary request to the WM (e.g. ``projects/getRawConfig``).

        Cancellation send modes, by method:

        - ``finecode/elicit`` is cancelled on the WM when the awaiting task is
          cancelled (``cancel_on_abandon``); the WM answers at once.
        - ``finecode/runActionInProject`` and ``finecode/runActionInWorkspace``
          are cancelled on the WM too, but the ER keeps waiting up to
          ``DELEGATED_STOP_WAIT_SECONDS`` for the child's reply, so the call
          ends with the subtree verdict instead of abandoning it.
        - every other request keeps being served by the WM.
        """
        if method == "finecode/elicit":
            return await self._session.send_request(
                method, params, cancel_on_abandon=True
            )
        if method in (
            "finecode/runActionInProject",
            "finecode/runActionInWorkspace",
        ):
            return await self._session.send_request(
                method,
                params,
                await_reply_after_cancel=finecode_jsonrpc_module.AwaitReplyAfterCancel(
                    timeout=_delegated_progress.DELEGATED_STOP_WAIT_SECONDS
                ),
            )
        return await self._session.send_request(method, params)

    def shutdown(self) -> None:
        """Signal the transport read loop to stop."""
        self._stop_event.set()

    # ------------------------------------------------------------------
    # Start methods
    # ------------------------------------------------------------------

    async def start_io_async(
        self,
        stdin_buf: io.BinaryIO | None = None,
        stdout_buf: io.BinaryIO | None = None,
    ) -> None:
        """Start the server on stdin/stdout."""
        logger.info("Starting ER server on stdio")
        owned_commands.get_owned_commands().bind_loop(asyncio.get_running_loop())
        transport = finecode_jsonrpc_module.ServerStdioTransport(
            readable_id="er_server"
        )
        self._session.attach(transport)
        await transport.start(
            stdin_buf=stdin_buf or sys.stdin.buffer,
            stdout_buf=stdout_buf or sys.stdout.buffer,
        )
        # Block until the transport read loop finishes
        try:
            await transport._stop_event.wait()
        finally:
            await _release_lag_monitor(self)
            await owned_commands.get_owned_commands().close_all()
        await self._finecode_exit_stack.aclose()
        logger.debug("ER server stdio loop finished")

    def start_tcp(self, host: str, port: int) -> None:
        """Start the server on a TCP port (blocking)."""
        try:
            asyncio.run(self._run_tcp(host, port))
        except asyncio.CancelledError:
            logger.debug("TCP server was cancelled")

    async def start_tcp_async(self, host: str, port: int) -> None:
        """Start the server on a TCP port from within an existing event loop."""
        await self._run_tcp(host, port)

    async def _run_tcp(self, host: str, port: int) -> None:
        logger.info(f"Starting ER server on TCP {host}:{port}")

        async def _handle_connection(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            logger.debug("TCP client connected")
            transport = finecode_jsonrpc_module.TcpServerTransport(
                reader, writer, readable_id="er_server_tcp"
            )
            self._session.attach(transport)
            await transport.start()
            # Wait until transport is done or exit was requested
            await _wait_for_any(transport._stop_event, self._async_exit_event)
            self.shutdown()
            writer.close()
            if self._tcp_server is not None:
                self._tcp_server.close()

        owned_commands.get_owned_commands().bind_loop(asyncio.get_running_loop())
        self._tcp_server = await asyncio.start_server(_handle_connection, host, port)
        addrs = ", ".join(str(sock.getsockname()) for sock in self._tcp_server.sockets)
        logger.info(f"Serving on {addrs}")

        try:
            async with self._tcp_server:
                await self._tcp_server.serve_forever()
        except asyncio.CancelledError:
            logger.debug("TCP server closed")
        finally:
            await _release_lag_monitor(self)
            await owned_commands.get_owned_commands().close_all()
            logger.debug("Close exit stack")
            await self._finecode_exit_stack.aclose()
            logger.debug("ER TCP server stopped")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def file_editor_file_change_to_text_edit(
    file_change: ifileeditor.FileChange,
) -> TextEdit:
    if isinstance(file_change, ifileeditor.FileChangeFull):
        # Temporary workaround: replace the whole document via a huge range
        range_start_line = 0
        range_start_char = 0
        range_end_line = 999999
        range_end_char = 999999
    else:
        range_start_line = file_change.range.start.line
        range_start_char = file_change.range.start.character
        range_end_line = file_change.range.end.line
        range_end_char = file_change.range.end.character

    return TextEdit(
        range=Range(
            start=Position(line=range_start_line, character=range_start_char),
            end=Position(line=range_end_line, character=range_end_char),
        ),
        new_text=file_change.text,
    )


def uri_to_path(uri: str) -> pathlib.Path:
    return pathlib.Path(uri.removeprefix("file://"))


def convert_path_keys(
    obj: dict[str | pathlib.Path, typing.Any] | list[typing.Any],
) -> dict[str, typing.Any] | list[typing.Any]:
    if isinstance(obj, dict):
        return {str(k): convert_path_keys(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [convert_path_keys(item) for item in obj]
    return obj


# ---------------------------------------------------------------------------
# Handler implementations
# ---------------------------------------------------------------------------


def _activate_er_diagnostics(server: ErServer, *, metrics_active: bool) -> None:
    """Arm the lag monitor, install the phase binding, emit the first summary.

    Each step is guarded and independent: a failing monitor, binding or
    emitter leaves the others and the `initialize` response untouched.
    """
    try:
        monitor = er_lag_monitor.ErLagMonitor()
        monitor.arm()
        monitor.start()
        server._lag_monitor = monitor
    except Exception:  # noqa: BLE001 - activation must not fail startup
        er_telemetry._health.set_availability(
            "lag_monitor", "unavailable", "monitor_start_failed"
        )
    try:
        before = get_phase_timing_binding()
    except Exception:  # noqa: BLE001 - lookup failure degrades to inactive
        before = None
    try:
        set_phase_timing_binding(OtelPhaseTimingBinding(health=er_telemetry._health))
    except Exception:  # noqa: BLE001 - activation must not fail startup
        er_telemetry._health.count("traces", "contained_failure")
        try:
            after = get_phase_timing_binding()
        except Exception:  # noqa: BLE001 - lookup failure degrades to inactive
            after = None
        if before is None and after is not None:
            with contextlib.suppress(Exception):
                set_phase_timing_binding(None)
    if metrics_active:
        try:
            from opentelemetry import metrics

            register_health_metrics(
                metrics.get_meter("finecode.telemetry"), er_telemetry._health
            )
        except Exception:  # noqa: BLE001 - activation must not fail startup
            er_telemetry._health.count("metrics", "contained_failure")
    try:
        emitter = HealthEmitter(er_telemetry._health)
        emitter.attach()
        er_telemetry._emitter = emitter
        emitter.emit_initial()
    except Exception:  # noqa: BLE001 - activation must not fail startup
        er_telemetry._health.count("logs", "contained_failure")


async def _on_initialize(_server: ErServer, params: dict | None) -> dict:
    if _server._telemetry_setup_result is not None:
        return _server._telemetry_setup_result
    init_options = (params or {}).get("initializationOptions") or {}
    telemetry_options = init_options.get("telemetry")
    if not isinstance(telemetry_options, dict):
        telemetry_options = {}
    client_name = ((params or {}).get("clientInfo") or {}).get("name")
    telemetry_mode = telemetry_options.get("mode") if telemetry_options else None
    logger.info(
        "initialize:"
        f" pid={os.getpid()}"
        f" client={client_name or 'unknown'}"
        f" telemetry={telemetry_mode or 'missing'}"
    )
    if telemetry_options and telemetry_options.get("mode") != "disabled":
        endpoint = telemetry_options.get("otlpEndpoint")
        if not isinstance(endpoint, str):
            endpoint = ""
        env_name = global_state.env_name
        service_name = f"finecode.er.{env_name}" if env_name else "finecode.er"
        setup = shared_providers.setup_providers(
            service_name=service_name,
            resource_attrs=er_telemetry._er_resource_attrs(
                service_name, global_state.project_dir_path
            ),
            endpoint=endpoint,
            health=er_telemetry._health,
        )
        telemetry_result = {
            "traces": setup.traces,
            "metrics": setup.metrics,
            "logs": setup.logs,
        }
        er_telemetry._telemetry_initialized = True
        _activate_er_diagnostics(_server, metrics_active=setup.metrics == "active")
    else:
        for signal in ("traces", "metrics", "logs"):
            er_telemetry._health.set_availability(signal, "disabled")
        telemetry_result = {
            "traces": "disabled",
            "metrics": "disabled",
            "logs": "disabled",
        }
    response = {
        "capabilities": {
            "textDocumentSync": 1,  # Full sync
        },
        "serverInfo": {
            "name": "FineCode_Extension_Runner_Server",
            "version": "v1",
        },
        "telemetry": telemetry_result,
    }
    _server._telemetry_setup_result = response
    return response


async def _on_initialized(_server: ErServer, params: dict | None) -> None:
    logger.info(f"initialized: {params}")


async def _release_lag_monitor(server: ErServer) -> None:
    """Stop the server-owned lag monitor, if any; idempotent."""
    monitor = server._lag_monitor
    server._lag_monitor = None
    if monitor is not None:
        await monitor.stop()


async def _on_shutdown(server: ErServer, _params: dict | None) -> None:
    logger.debug("Shutdown extension runner")
    if server._wal_writer is not None:
        server._wal_writer.close()
    await _release_lag_monitor(server)
    await services.shutdown_all_action_handlers(server._runner_context)

    logger.debug("Stop Finecode async tasks")
    for task in server._finecode_async_tasks:
        if not task.done():
            task.cancel()
    server._finecode_async_tasks = []

    session_cm = server._finecode_file_editor_session_cm
    if session_cm is not None:
        server._finecode_file_editor_session_cm = None
        try:
            await session_cm.__aexit__(None, None, None)
        except Exception as exception:
            logger.error(f"Failed to close file editor session: {exception}")

    logger.debug("Shutdown end")
    server.shutdown()


async def _on_exit(_server: ErServer, _params: dict | None) -> None:
    logger.debug("Exit extension runner")
    if _server._wal_writer is not None:
        _server._wal_writer.close()
    _server._async_exit_event.set()


async def _document_did_open(server: ErServer, params: dict | None) -> None:
    typed = _protocol_converter.structure(params, DidOpenTextDocumentParams)
    logger.info(f"document did open: {typed.text_document.uri}")
    file_path = uri_to_path(uri=typed.text_document.uri)
    # Seed from the client's buffer (`text`), never re-read from disk here: the
    # IDE may send `didOpen` for a file that no longer exists on disk (e.g. a
    # stale tab left open after the file was deleted), and the buffer is the
    # source of truth for "open" content regardless of what's on disk.
    await server._finecode_file_editor_session.open_file(
        file_path=file_path, content=typed.text_document.text
    )


async def _document_did_close(server: ErServer, params: dict | None) -> None:
    typed = _protocol_converter.structure(params, DidCloseTextDocumentParams)
    logger.info(f"document did close: {typed.text_document.uri}")
    file_path = uri_to_path(uri=typed.text_document.uri)
    await server._finecode_file_editor_session.close_file(file_path=file_path)


def _change_to_file_editor_change(
    change: TextDocumentContentChangePartial | TextDocumentContentChangeWhole,
) -> ifileeditor.FileChange:
    if isinstance(change, TextDocumentContentChangePartial):
        return ifileeditor.FileChangePartial(
            range=ifileeditor.Range(
                start=ifileeditor.Position(
                    line=change.range.start.line,
                    character=change.range.start.character,
                ),
                end=ifileeditor.Position(
                    line=change.range.end.line,
                    character=change.range.end.character,
                ),
            ),
            text=change.text,
        )
    else:
        return ifileeditor.FileChangeFull(text=change.text)


async def _document_did_change(server: ErServer, params: dict | None) -> None:
    typed = _protocol_converter.structure(params, DidChangeTextDocumentParams)
    logger.info(
        f"document did change: {typed.text_document.uri} {typed.text_document.version}"
    )
    file_path = uri_to_path(uri=typed.text_document.uri)
    for change in typed.content_changes:
        logger.trace(str(change))
        file_editor_change = _change_to_file_editor_change(change)
        await server._finecode_file_editor_session.change_file(
            file_path=file_path, change=file_editor_change
        )


async def get_project_raw_config(
    server: ErServer, project_def_path: str
) -> dict[str, typing.Any]:
    """Fetch raw project config from WM for the given project definition file.

    Raises:
        WmCommunicationError: WM did not respond within 10s, or returned an
            error response (e.g. the project path is not known to WM).
    """
    try:
        raw_config = await asyncio.wait_for(
            server.send_request_to_wm(
                "projects/getRawConfig", params={"projectDefPath": project_def_path}
            ),
            10,
        )
    except TimeoutError as exc:
        raise er_errors.WmCommunicationError(
            f"WM did not respond to getRawConfig for '{project_def_path}' within 10s. "
            + _WM_STARVATION_HINT
        ) from exc
    except finecode_jsonrpc_module.JsonRpcError as exc:
        raise er_errors.WmCommunicationError(
            f"WM returned error for getRawConfig '{project_def_path}': {exc.rpc_message}"
        ) from exc
    return raw_config["config"]


async def get_workspace_packages(
    server: ErServer,
) -> dict[str, iprojectinfoprovider.WorkspacePackage]:
    """Fetch workspace packages from WM.

    Raises:
        WmCommunicationError: WM did not respond within 10s, or returned an
            error response.
    """
    try:
        result = await asyncio.wait_for(
            server.send_request_to_wm("workspace/getWorkspacePackages", params={}),
            10,
        )
    except TimeoutError as exc:
        raise er_errors.WmCommunicationError(
            "WM did not respond to getWorkspacePackages within 10s. "
            + _WM_STARVATION_HINT
        ) from exc
    except finecode_jsonrpc_module.JsonRpcError as exc:
        raise er_errors.WmCommunicationError(
            f"WM returned error for getWorkspacePackages: {exc.rpc_message}"
        ) from exc
    return {
        name: iprojectinfoprovider.WorkspacePackage(
            dir=pathlib.Path(entry["dir"]),
            wheel=(
                pathlib.Path(entry["wheel"]) if entry.get("wheel") is not None else None
            ),
            editable=entry.get("editable", True),
        )
        for name, entry in result.get("packages", {}).items()
    }


async def get_workspace_extra_selection(
    server: ErServer,
) -> dict[str, list[str]]:
    """Fetch the workspace's extra selection from WM.

    Raises:
        WmCommunicationError: WM did not respond within 10s, or returned an
            error response.
    """
    try:
        result = await asyncio.wait_for(
            server.send_request_to_wm("workspace/getExtraSelection", params={}),
            10,
        )
    except TimeoutError as exc:
        raise er_errors.WmCommunicationError(
            "WM did not respond to getExtraSelection within 10s. " + _WM_STARVATION_HINT
        ) from exc
    except finecode_jsonrpc_module.JsonRpcError as exc:
        raise er_errors.WmCommunicationError(
            f"WM returned error for getExtraSelection: {exc.rpc_message}"
        ) from exc
    return dict(result.get("selection", {}))


async def _retire_runner_context(
    server: ErServer, previous_context: context.RunnerContext | None
) -> None:
    """Release everything the outgoing RunnerContext owned.

    Order matters: the file-change forwarder task uses the editor session, and
    the session comes from the registry being disposed.
    """
    for task in server._finecode_async_tasks:
        if not task.done():
            task.cancel()
    server._finecode_async_tasks = []

    session_cm = server._finecode_file_editor_session_cm
    if session_cm is not None:
        server._finecode_file_editor_session_cm = None
        try:
            await session_cm.__aexit__(None, None, None)
        except Exception as exception:
            logger.error(f"Failed to close previous file editor session: {exception}")

    if previous_context is None:
        return

    await services.shutdown_all_action_handlers(previous_context)
    await previous_context.di_registry.dispose_all()


def make_wm_request_sender(
    server: ErServer,
) -> typing.Callable[[str, dict], typing.Awaitable[typing.Any]]:
    """Build the guarded ER-to-WM request callable injected into DI."""

    async def _send_request_to_wm(method: str, req_params: dict) -> typing.Any:
        work_slots.ensure_outside_scope(f"WM request {method}")
        try:
            return await server.send_request_to_wm(method, req_params)
        except finecode_jsonrpc_module.RequestCancelledError as exc:
            reply = exc.reply
            if reply is None:
                stopped = False
            elif reply.kind is finecode_jsonrpc_module.ReplyAfterCancelKind.RESULT:
                stopped = delegation_ledger.subtree_stopped_of(reply.result)
            elif reply.kind is finecode_jsonrpc_module.ReplyAfterCancelKind.ERROR:
                stopped = delegation_ledger.subtree_stopped_of(reply.error_data)
            else:
                stopped = False
            raise er_errors.WmCallAbandoned(
                f"Abandoned WM request {method} after cancel",
                subtree_stopped=stopped,
            ) from exc
        except finecode_jsonrpc_module.JsonRpcError as exc:
            stopped = delegation_ledger.subtree_stopped_of(exc.data)
            if exc.code == finecode_jsonrpc_module.REQUEST_CANCELLED:
                raise er_errors.WmCommunicationCancelled(
                    str(exc), subtree_stopped=stopped
                ) from exc
            raise er_errors.WmCommunicationError(
                str(exc), subtree_stopped=stopped
            ) from exc

    return _send_request_to_wm


def attach_wm_budget(server: ErServer, slots: process_slots.ProcessSlots) -> None:
    """Wire per-unit WM leases into the ER-lifetime gate, once per process."""

    async def _lease() -> str:
        raw = await server.send_request_to_wm(
            "finecode/leaseProcessBudget",
            {
                "requested": 1,
                "nested": False,
                "runId": run_context.current_run_id(),
            },
        )
        lease_id = raw.get("leaseId") if isinstance(raw, dict) else None
        if not isinstance(lease_id, str):
            raise TypeError(f"Process budget lease response had no leaseId: {raw!r}")
        return lease_id

    async def _release(lease_id: str) -> None:
        await server.send_request_to_wm(
            "finecode/releaseProcessBudget", {"leaseId": lease_id}
        )

    slots.attach_budget(_lease, _release)


async def update_config(server: ErServer, params: dict | None) -> dict:
    """Handler for ``finecodeRunner/updateConfig``."""
    assert params is not None
    working_dir = pathlib.Path(params["workingDir"])
    project_name: str = params["projectName"]
    project_def_path = pathlib.Path(params["projectDefPath"])
    config: dict = params["config"]

    logger.trace(f"Update config: {working_dir} {project_name} {config}")
    try:
        actions = config["actions"]
        action_handler_configs = config["action_handler_configs"]

        request = schemas.UpdateConfigRequest(
            working_dir=working_dir,
            project_name=project_name,
            project_def_path=project_def_path,
            actions={
                action["name"]: schemas.Action(
                    name=action["name"],
                    handlers=[
                        schemas.ActionHandler(
                            name=handler["name"],
                            source=handler["source"],
                            config=handler["config"],
                            env=handler["env"],
                        )
                        for handler in action["handlers"]
                    ],
                    source=action["source"],
                    config=action["config"],
                )
                for action in actions
            },
            action_handler_configs=action_handler_configs,
            services=[
                schemas.ServiceDeclaration(
                    interface=svc["interface"],
                    source=svc.get("source"),
                    config=svc.get("config"),
                )
                for svc in config.get("services", [])
            ],
            service_config_overrides=config.get("service_config_overrides") or {},
            handlers_to_initialize=config.get("handlers_to_initialize"),
        )

        if logging_config := config.get("logging"):
            logs.apply_logging_config(logging_config)

        _send_request_to_wm = make_wm_request_sender(server)

        response, runner_context = await services.update_config(
            request=request,
            project_raw_config_getter=functools.partial(get_project_raw_config, server),
            workspace_packages_getter=functools.partial(get_workspace_packages, server),
            workspace_extra_selection_getter=functools.partial(
                get_workspace_extra_selection, server
            ),
            send_request_to_wm=_send_request_to_wm,
            send_user_message_notification=server.send_user_message_notification,
        )
        runner_context.wal_writer = server._wal_writer
        previous_context = server._runner_context
        server._runner_context = runner_context

        # `update_config` builds a whole new RunnerContext, DI registry included,
        # so everything the outgoing one owns has to be retired here. It is not
        # called only at startup any more -- a service-config override pushed to
        # a running runner lands on this path (ADR-0070) -- and without this the
        # previous registry's services (LSP server subprocesses among them) stay
        # alive with nothing referencing them, and its file-change forwarder
        # keeps running, duplicating every edit sent to the WM.
        await _retire_runner_context(server, previous_context)

        file_editor = await runner_context.di_registry.get_instance(
            ifileeditor.IFileEditor
        )
        session_cm = file_editor.session(author=server._finecode_file_operation_author)
        server._finecode_file_editor_session = await session_cm.__aenter__()
        server._finecode_file_editor_session_cm = session_cm

        async def send_changed_files_to_wm() -> None:
            async with (
                server._finecode_file_editor_session.subscribe_to_changes_of_opened_files() as file_change_events
            ):
                async for file_change_event in file_change_events:
                    if (
                        file_change_event.author
                        != server._finecode_file_operation_author
                    ):
                        edit_params = ApplyWorkspaceEditParams(
                            edit=WorkspaceEdit(
                                document_changes=[
                                    TextDocumentEdit(
                                        text_document=TextDocumentId(
                                            uri=f"file://{file_change_event.file_path.as_posix()}"
                                        ),
                                        edits=[
                                            file_editor_file_change_to_text_edit(
                                                file_change=file_change_event.change
                                            )
                                        ],
                                    ),
                                ]
                            )
                        )
                        await server.workspace_apply_edit_async(edit_params)

        task = asyncio.create_task(send_changed_files_to_wm())
        server._finecode_async_tasks.append(task)

        return response.to_dict()
    except di_bootstrap.StaleEntryPointsError as exc:
        logger.info(str(exc))
        raise finecode_jsonrpc_module.JsonRpcHandlerError(
            _ENV_REINSTALL_NEEDED_ERROR_CODE, str(exc)
        ) from exc
    except Exception as exc:
        logger.exception(f"Update config error: {exc}")
        raise


async def update_logging(server: ErServer, params: dict | None) -> dict:
    """Handler for ``finecodeRunner/updateLogging``. Toggles ER->WM log forwarding.

    Process-level only -- does NOT rebuild RunnerContext (contrast update_config).
    """
    p = params or {}
    logs.set_log_forwarding(
        enabled=bool(p.get("forward", False)), level=p.get("forwardLevel", "INFO")
    )
    return {}


def _subtree_stopped(ledger: delegation_ledger.DelegationLedger | None) -> bool:
    """Whether the run behind *ledger* ended with every delegated call stopped.

    No record (a reply sent before the run loop bound one) reads stopped,
    as an empty record does.
    """
    return (
        ledger is None
        or ledger.outcome() is delegation_ledger.DelegatedCallsOutcome.STOPPED
    )


def _verdict_of(
    ledgers: list[delegation_ledger.DelegationLedger],
) -> bool:
    """The top-level run's verdict at its close, or stopped when it bound none."""
    return _subtree_stopped(ledgers[0] if ledgers else None)


async def run_action(server: ErServer, params: dict | None) -> dict:
    """Handler for ``actions/run``."""
    assert params is not None
    action_name: str = params["actionName"]
    action_params: dict = params.get("params") or {}
    options: dict | None = params.get("options")

    logger.trace(f"Run action: {action_name}")
    wal_run_id = (options or {}).get("runId")
    if not isinstance(wal_run_id, str) or wal_run_id.strip() == "":
        return {
            "error": "Missing required runId in run options",
            "subtreeStopped": True,
        }

    meta = (options or {}).get("meta") or {}
    trigger = meta.get("trigger", "unknown")
    dev_env = meta.get("devEnv", "unknown")
    if server._runner_context is None:
        return {"error": "Extension runner not initialized", "subtreeStopped": True}

    project_path = server._runner_context.project.dir_path
    er_wal.emit_run_event(
        server._wal_writer,
        event_type=er_wal.ErWalEventType.RUN_ACCEPTED,
        wal_run_id=wal_run_id,
        action_name=action_name,
        project_path=project_path,
        trigger=trigger,
        dev_env=dev_env,
        payload={
            "partial_result_token": (options or {}).get("partialResultToken"),
            "progress_token": (options or {}).get("progressToken"),
        },
    )
    project_path = server._runner_context.project.dir_path
    er_wal.emit_run_event(
        server._wal_writer,
        event_type=er_wal.ErWalEventType.RUN_ACCEPTED,
        wal_run_id=wal_run_id,
        action_name=action_name,
        project_path=project_path,
        trigger=trigger,
        dev_env=dev_env,
        payload={
            "partial_result_token": (options or {}).get("partialResultToken"),
            "progress_token": (options or {}).get("progressToken"),
        },
    )

    request = schemas.RunActionRequest(action_name=action_name, params=action_params)
    options_schema = _converter.structure(
        options if options is not None else {}, schemas.RunActionOptions
    )
    status: str = "success"

    top_ledgers: list[delegation_ledger.DelegationLedger] = []
    try:
        # Everything this run starts is marked as belonging to it, so a
        # back-channel call made deep inside a handler can name the run it
        # speaks for without being handed it explicitly (ADR-0082 rule 1).
        with run_context.run(wal_run_id):
            response = await services.run_action_raw(
                request=request,
                options=options_schema,
                runner_context=server._runner_context,
                ledger_out=top_ledgers,
            )
    except asyncio.CancelledError as exc:
        raise finecode_jsonrpc_module.JsonRpcHandlerError(
            finecode_jsonrpc_module.REQUEST_CANCELLED,
            "Request cancelled",
            delegation_ledger.SubtreeStopData(subtreeStopped=_verdict_of(top_ledgers)),
        ) from exc
    except Exception as exception:
        if isinstance(exception, services.StopWithResponse):
            status = "stopped"
            response = exception.response
            er_wal.emit_run_event(
                server._wal_writer,
                event_type=er_wal.ErWalEventType.RUN_FAILED,
                wal_run_id=wal_run_id,
                action_name=action_name,
                project_path=project_path,
                trigger=trigger,
                dev_env=dev_env,
                payload={"error": "stopped"},
            )
        else:
            if isinstance(exception, services.ActionCancelledException):
                error_msg = exception.message
                logger.debug(f"Run action cancelled: {error_msg}")
                er_wal.emit_run_event(
                    server._wal_writer,
                    event_type=er_wal.ErWalEventType.RUN_FAILED,
                    wal_run_id=wal_run_id,
                    action_name=action_name,
                    project_path=project_path,
                    trigger=trigger,
                    dev_env=dev_env,
                    payload={"error": f"cancelled: {error_msg}"},
                )
                raise finecode_jsonrpc_module.JsonRpcHandlerError(
                    finecode_jsonrpc_module.REQUEST_CANCELLED,
                    error_msg,
                    delegation_ledger.SubtreeStopData(
                        subtreeStopped=_verdict_of(top_ledgers)
                    ),
                ) from exception
            elif isinstance(exception, services.ActionFailedException):
                logger.error(f"Run action failed: {exception.message}")
                error_msg = exception.message
            else:
                logger.error("Unhandled exception in action run:")
                logger.exception(exception)
                error_msg = f"{type(exception)}: {exception!s}"
            er_wal.emit_run_event(
                server._wal_writer,
                event_type=er_wal.ErWalEventType.RUN_FAILED,
                wal_run_id=wal_run_id,
                action_name=action_name,
                project_path=project_path,
                trigger=trigger,
                dev_env=dev_env,
                payload={"error": error_msg},
            )
            return {
                "error": error_msg,
                "subtreeStopped": _verdict_of(top_ledgers),
            }

    result_by_format = response.to_dict()["result_by_format"]
    extra: dict[str, typing.Any] = {}
    if response.separate_partial_type:
        # A stop is final here, not a stream; "none" is decided by the WM.
        # Never "streamed" for these runs.
        status = "stopped" if response.final_outcome == "stop" else "success"
        extra = {
            "separatePartialType": True,
            "finalOutcome": response.final_outcome,
        }
    elif not result_by_format and options_schema.partial_result_token is not None:
        status = "streamed"
    converted_result_by_format = {
        fmt: convert_path_keys(result) if isinstance(result, dict) else result
        for fmt, result in result_by_format.items()
    }
    er_wal.emit_run_event(
        server._wal_writer,
        event_type=er_wal.ErWalEventType.RUN_COMPLETED,
        wal_run_id=wal_run_id,
        action_name=action_name,
        project_path=project_path,
        trigger=trigger,
        dev_env=dev_env,
        payload={"status": status, "return_code": response.return_code},
    )
    return {
        "status": status,
        "resultByFormat": converted_result_by_format,
        "returnCode": response.return_code,
        "subtreeStopped": _verdict_of(top_ledgers),
        **extra,
    }


async def run_handlers(server: ErServer, params: dict | None) -> dict:
    """Handler for ``actions/runHandlers``."""
    assert params is not None
    action_name: str = params["actionName"]
    handler_names: list[str] = params.get("handlerNames", [])
    action_params: dict = params.get("params") or {}
    previous_result: dict | None = params.get("previousResult")
    previous_context: dict | None = params.get("previousContext")
    caller_kwargs: dict | None = params.get("callerKwargs")  # NEW
    options: dict | None = params.get("options")

    logger.trace(
        f"Run handlers: action={action_name}, handlers={handler_names}, "
        f"has_previous_result={previous_result is not None}"
    )

    wal_run_id = (options or {}).get("runId")
    if not isinstance(wal_run_id, str) or wal_run_id.strip() == "":
        return {
            "error": "Missing required runId in run options",
            "subtreeStopped": True,
        }

    meta = (options or {}).get("meta") or {}
    trigger = meta.get("trigger", "unknown")
    dev_env = meta.get("devEnv", "unknown")
    if server._runner_context is None:
        return {"error": "Extension runner not initialized", "subtreeStopped": True}
    project_path = server._runner_context.project.dir_path
    er_wal.emit_run_event(
        server._wal_writer,
        event_type=er_wal.ErWalEventType.RUN_ACCEPTED,
        wal_run_id=wal_run_id,
        action_name=action_name,
        project_path=project_path,
        trigger=trigger,
        dev_env=dev_env,
        payload={"handler_names": handler_names},
    )

    request = schemas.RunHandlersRequest(
        action_name=action_name,
        handler_names=handler_names,
        params=action_params,
        previous_result=previous_result,
        previous_context=previous_context,
        caller_kwargs=caller_kwargs,
    )
    options_schema = _converter.structure(
        options if options is not None else {}, schemas.RunActionOptions
    )
    status: str = "success"

    top_ledgers: list[delegation_ledger.DelegationLedger] = []
    try:
        with run_context.run(wal_run_id):
            response = await services.run_handlers_raw(
                request=request,
                options=options_schema,
                runner_context=server._runner_context,
                ledger_out=top_ledgers,
            )
    except asyncio.CancelledError as exc:
        raise finecode_jsonrpc_module.JsonRpcHandlerError(
            finecode_jsonrpc_module.REQUEST_CANCELLED,
            "Request cancelled",
            delegation_ledger.SubtreeStopData(subtreeStopped=_verdict_of(top_ledgers)),
        ) from exc
    except Exception as exception:
        if isinstance(exception, services.ActionCancelledException):
            error_msg = exception.message
            logger.debug(f"Run handlers cancelled: {error_msg}")
            er_wal.emit_run_event(
                server._wal_writer,
                event_type=er_wal.ErWalEventType.RUN_FAILED,
                wal_run_id=wal_run_id,
                action_name=action_name,
                project_path=project_path,
                trigger=trigger,
                dev_env=dev_env,
                payload={"error": f"cancelled: {error_msg}"},
            )
            raise finecode_jsonrpc_module.JsonRpcHandlerError(
                finecode_jsonrpc_module.REQUEST_CANCELLED,
                error_msg,
                delegation_ledger.SubtreeStopData(
                    subtreeStopped=_verdict_of(top_ledgers)
                ),
            ) from exception
        elif isinstance(exception, services.ActionFailedException):
            logger.error(f"Run handlers failed: {exception.message}")
            error_msg = exception.message
        else:
            logger.error("Unhandled exception in run_handlers:")
            logger.exception(exception)
            error_msg = f"{type(exception)}: {exception!s}"
        er_wal.emit_run_event(
            server._wal_writer,
            event_type=er_wal.ErWalEventType.RUN_FAILED,
            wal_run_id=wal_run_id,
            action_name=action_name,
            project_path=project_path,
            trigger=trigger,
            dev_env=dev_env,
            payload={"error": error_msg},
        )
        return {
            "error": error_msg,
            "subtreeStopped": _verdict_of(top_ledgers),
        }

    result_by_format = response.result_by_format
    extra: dict[str, typing.Any] = {}
    if response.separate_partial_type:
        status = "stopped" if response.final_outcome == "stop" else "success"
        extra = {
            "separatePartialType": True,
            "finalOutcome": response.final_outcome,
        }
    elif not result_by_format and options_schema.partial_result_token is not None:
        status = "streamed"
    converted_result_by_format = {
        fmt: convert_path_keys(result) if isinstance(result, dict) else result
        for fmt, result in result_by_format.items()
    }
    er_wal.emit_run_event(
        server._wal_writer,
        event_type=er_wal.ErWalEventType.RUN_COMPLETED,
        wal_run_id=wal_run_id,
        action_name=action_name,
        project_path=project_path,
        trigger=trigger,
        dev_env=dev_env,
        payload={"status": status, "return_code": response.return_code},
    )
    return {
        "status": status,
        "result": convert_path_keys(response.result) if response.result else {},
        "resultByFormat": converted_result_by_format,
        "returnCode": response.return_code,
        "context": response.context,
        "subtreeStopped": _verdict_of(top_ledgers),
        **extra,
    }


async def reload_action(server: ErServer, params: dict | None) -> dict:
    assert params is not None
    action_name: str = params["actionName"]
    logger.trace(f"Reload action: {action_name}")
    if server._runner_context is None:
        return {}
    await services.reload_action(action_name, server._runner_context)
    return {}


async def resolve_package_path(_server: ErServer, params: dict | None) -> dict:
    assert params is not None
    package_name: str = params["packageName"]
    logger.trace(f"Resolve package path: {package_name}")
    result = services.resolve_package_path(package_name)
    logger.trace(f"Resolved {package_name} to {result}")
    return {"packagePath": result}


async def get_payload_schemas_cmd(server: ErServer, _params: dict | None) -> dict:
    logger.trace("Get payload schemas")
    if server._runner_context is None:
        return {}
    return services.get_payload_schemas(server._runner_context)


def _render_merged(
    result_formats: list[typing.Literal["json", "string"]],
    merged: code_action.RunActionResult | None,
) -> dict[str, typing.Any]:
    result_by_format: dict[str, typing.Any] = {}
    if merged is not None:
        if "json" in result_formats:
            result_by_format["json"] = dataclasses.asdict(merged)
        if "string" in result_formats:
            rendered = run_action_service.action_result_to_run_action_response(
                merged, ["string"]
            )
            assert rendered.result_by_format is not None
            result_by_format.update(rendered.result_by_format)
    return result_by_format


async def merge_results_cmd(
    server: ErServer, params: dict[str, typing.Any] | None
) -> dict[str, typing.Any]:
    assert params is not None
    action_name: str = params["actionName"]
    results: list[dict[str, typing.Any]] = params["results"]
    logger.trace(f"Merge results: action={action_name}, count={len(results)}")
    if server._runner_context is None:
        return {"error": "Extension runner not initialized"}
    try:
        merged = await merge_results_service.merge_results(
            action_name=action_name,
            results=results,
            runner_context=server._runner_context,
        )
        result_formats: list[typing.Literal["json", "string"]] = params.get(
            "resultFormats", ["json"]
        )
        return {"resultByFormat": _render_merged(result_formats, merged)}
    except Exception as exception:
        logger.exception(f"Merge results error: {exception}")
        return {"error": str(exception)}


async def resolve_source(_server: ErServer, params: dict | None) -> dict:
    """Handler for ``actions/resolveSource``.

    Resolves an arbitrary import-path alias to the canonical class path.
    The canonical path is ``cls.__module__ + "." + cls.__qualname__`` and is
    globally unique regardless of how many re-export aliases point to the class.

    Raises ``ValueError`` when the alias cannot be imported or resolved.
    """
    assert params is not None
    source: str = params["source"]
    logger.trace(f"Resolve source: {source}")
    last_dot = source.rfind(".")
    if last_dot == -1:
        raise ValueError(f"Invalid source path (no module separator): {source!r}")

    module_path = source[:last_dot]
    attr_name = source[last_dot + 1 :]
    try:
        mod = importlib.import_module(module_path)
        cls = getattr(mod, attr_name)
    except (ImportError, AttributeError) as exc:
        raise ValueError(f"Cannot resolve source '{source}': {exc}") from exc
    canonical = f"{cls.__module__}.{cls.__qualname__}"
    return {"canonicalSource": canonical}


async def resolve_action_meta(server: ErServer, _params: dict | None) -> dict:
    """Handler for ``finecodeRunner/resolveActionMeta``."""
    if server._runner_context is None:
        return {}
    return await services.resolve_action_meta(server._runner_context)


async def get_runner_info(_server: ErServer, _params: dict | None) -> dict:
    log_path = global_state.log_file_path
    return {"logFilePath": str(log_path) if log_path is not None else None}


# ---------------------------------------------------------------------------
# Server factory
# ---------------------------------------------------------------------------


def create_er_server(wal_writer: er_wal.ErWalWriter | None = None) -> ErServer:
    """Create and wire the ER server with all handlers registered."""
    server = ErServer()
    server._wal_writer = wal_writer
    session = server._session

    # The gate outlives every RunnerContext rebuild, so the backend is wired
    # once here and never re-attached or dropped by a later updateConfig.
    attach_wm_budget(server, process_slots.get_process_slots())

    logs.set_forward_sender(
        lambda records: server.send_log_records_notification(records)
    )

    def _wrap(handler):
        """Wrap a handler that takes (server, params) for use with the session."""

        async def _wrapped(params: dict | None) -> typing.Any:
            return await handler(server, params)

        return _wrapped

    # Lifecycle (requests)
    session.on_request("initialize", _wrap(_on_initialize))
    session.on_request("shutdown", _wrap(_on_shutdown))

    # Lifecycle (notifications)
    session.on_notification("initialized", _wrap(_on_initialized))
    session.on_notification("exit", _wrap(_on_exit))

    # Text document sync (notifications)
    session.on_notification("textDocument/didOpen", _wrap(_document_did_open))
    session.on_notification("textDocument/didClose", _wrap(_document_did_close))
    session.on_notification("textDocument/didChange", _wrap(_document_did_change))

    # Partial results forwarded from WM to ER (for run_action_iter cross-env path)
    async def _on_progress_from_wm(params: dict | None) -> None:
        if params is None:
            return
        token = params.get("token")
        value = params.get("value")
        if token is None or value is None:
            logger.debug("$/progress from WM: missing token or value")
            return
        try:
            value_dict = json.loads(value)
        except (json.JSONDecodeError, TypeError) as exc:
            logger.warning(f"$/progress from WM: failed to decode value: {exc}")
            return
        logger.trace(
            f"$/progress from WM: token={token}, preview={str(value_dict)[:200]}"
        )
        project_action_runner_module.dispatch_partial_result_from_wm(token, value_dict)

    session.on_notification("$/progress", _on_progress_from_wm)

    # ER-specific commands (direct JSON-RPC methods, previously workspace/executeCommand)
    session.on_request("finecodeRunner/updateConfig", _wrap(update_config))
    session.on_request("finecodeRunner/updateLogging", _wrap(update_logging))
    session.on_request("finecodeRunner/resolveActionMeta", _wrap(resolve_action_meta))
    session.on_request(
        "actions/run",
        _wrap(run_action),
        not_started_cancel_data={"subtreeStopped": True},
    )
    session.on_request(
        "actions/runHandlers",
        _wrap(run_handlers),
        not_started_cancel_data={"subtreeStopped": True},
    )
    session.on_request("actions/resolveSource", _wrap(resolve_source))
    session.on_request("actions/reload", _wrap(reload_action))
    session.on_request("packages/resolvePath", _wrap(resolve_package_path))
    session.on_request("actions/mergeResults", _wrap(merge_results_cmd))
    session.on_request("actions/getPayloadSchemas", _wrap(get_payload_schemas_cmd))
    session.on_request("finecodeRunner/getInfo", _wrap(get_runner_info))

    def on_process_exit() -> None:
        logger.info("Exit extension runner (atexit)")
        if server._wal_writer is not None:
            server._wal_writer.close()
        # atexit cannot await; drive the disposal to completion on a fresh loop
        # so a language-server child is still reaped on this path.
        asyncio.run(services.shutdown_all_action_handlers(server._runner_context))
        services.exit_all_action_handlers(server._runner_context)

    atexit.register(on_process_exit)

    def send_partial_result(
        token: int | str,
        partial_result: code_action.RunActionResult
        | code_action.RunActionPartialResult,
        result_formats: list[str] | None = None,
    ) -> None:
        _formats = result_formats or ["json"]
        result_by_format: dict = {}
        if "json" in _formats:
            result_by_format["json"] = dataclasses.asdict(partial_result)
        if "string" in _formats:
            text = partial_result.to_text()
            # Separate-type partials carry no coverage, so there is no
            # unhandled block to render for them.
            unhandled_block = (
                coverage_sink.render_unhandled_block(partial_result.unhandled)
                if isinstance(partial_result, code_action.RunActionResult)
                else ""
            )
            # The streamed-partial twin of the final-result render in
            # action_result_to_run_action_response — bounded, omitted when clean.
            if isinstance(text, _textstyler.StyledText):
                if unhandled_block:
                    text.append(unhandled_block)
                result_by_format["styled_text_json"] = text.to_json()
            else:
                result_by_format["string"] = (
                    text + unhandled_block if unhandled_block else text
                )
        partial_result_json = json.dumps(result_by_format)
        logger.trace(
            f"send_partial_result: token={token}, formats={_formats}, "
            f"length={len(partial_result_json)}, preview={partial_result_json[:200]}"
        )
        server.send_progress_sync(token, partial_result_json)

    run_action_service.set_partial_result_sender(send_partial_result)

    def send_progress(token: int | str, value_dict: dict) -> None:
        value_json = json.dumps(value_dict)
        logger.trace(
            f"send_progress: token={token}, type={value_dict.get('type')}, "
            f"preview={value_json[:200]}"
        )
        server.send_progress_sync(token, value_json)

    run_action_service.set_progress_sender(send_progress)

    return server
