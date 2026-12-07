"""Workspace Manager LSP server."""

from __future__ import annotations

import asyncio
import sys
import typing
from pathlib import Path

from loguru import logger
from lsprotocol import converters as lsp_converters
from lsprotocol import types

import finecode_jsonrpc as finecode_jsonrpc_module
from finecode import telemetry
from finecode._converter import converter as _converter
from finecode.lsp_server import global_state
from finecode.lsp_server.endpoints import action_tree as action_tree_endpoints
from finecode.lsp_server.endpoints import call_hierarchy as call_hierarchy_endpoints
from finecode.lsp_server.endpoints import code_actions as code_actions_endpoints
from finecode.lsp_server.endpoints import code_lens as code_lens_endpoints
from finecode.lsp_server.endpoints import diagnostics as diagnostics_endpoints
from finecode.lsp_server.endpoints import document_sync as document_sync_endpoints
from finecode.lsp_server.endpoints import formatting as formatting_endpoints
from finecode.lsp_server.endpoints import inlay_hints as inlay_hints_endpoints
from finecode.lsp_server.endpoints import navigation as navigation_endpoints
from finecode.lsp_server.endpoints import semantic_tokens as semantic_tokens_endpoints
from finecode.lsp_server.endpoints import type_hierarchy as type_hierarchy_endpoints
from finecode.wm_client import ApiClient, ApiServerError, ReconnectPolicy
from finecode.wm_server import wm_lifecycle
from finecode.wm_server.runner.apply_workspace_edit_bridge import (
    ResourceOperationKind,
)
from finecode_common import env_layout, workspace_environment

_lsp_converter = lsp_converters.get_converter()

# ---------------------------------------------------------------------------
# LspServer
# ---------------------------------------------------------------------------

_EXECUTE_COMMANDS = [
    "finecode.getActions",
    "finecode.getActionsForPosition",
    "finecode.listProjects",
    "finecode.runBatch",
    "finecode.runAction",
    "finecode.runActionOnFile",
    "finecode.runActionOnProject",
    "finecode.reloadAction",
    "finecode.restartExtensionRunner",
    "finecode.restartAndDebugExtensionRunner",
    "finecode.reloadConfig",
    "finecode.restartWm",
]


class LspServer:
    """Workspace Manager LSP server.

    Backed by :class:`~finecode_jsonrpc.JsonRpcServerSession` and one of the
    server transports from :mod:`finecode_jsonrpc.server_transport`.
    """

    def __init__(self) -> None:
        self._session = finecode_jsonrpc_module.JsonRpcServerSession()
        self._workspace_folders: list[dict] = []  # [{uri, name}, ...]
        self._client_capabilities: dict = {}
        self._tcp_server: asyncio.Server | None = None

    # ------------------------------------------------------------------
    # Server → client helpers
    # ------------------------------------------------------------------

    def send_notification_sync(self, method: str, params: dict) -> None:
        """Send a notification to the IDE client (fire-and-forget, thread-safe)."""
        self._session._transport.send(  # type: ignore[union-attr]
            {"jsonrpc": "2.0", "method": method, "params": params}
        )

    async def send_request_to_client(self, method: str, params: dict) -> typing.Any:
        """Send a request to the IDE client and return the result."""
        return await self._session.send_request(method, params)

    def log_message(self, message: str, msg_type: int) -> None:
        """Send ``window/logMessage`` notification."""
        self.send_notification_sync(
            "window/logMessage", {"type": msg_type, "message": message}
        )

    def show_message(self, message: str, msg_type: int) -> None:
        """Send ``window/showMessage`` notification."""
        self.send_notification_sync(
            "window/showMessage", {"type": msg_type, "message": message}
        )

    def notify_client(self, method: str, params: dict) -> None:
        """Send an arbitrary notification to the IDE client."""
        self.send_notification_sync(method, params)

    def send_progress(self, token: int | str, value: dict) -> None:
        """Send ``$/progress`` notification."""
        self.send_notification_sync("$/progress", {"token": token, "value": value})

    def shutdown(self) -> None:
        if self._tcp_server is not None:
            self._tcp_server.close()

    def supports_document_changes(self) -> bool:
        """Whether the client can read a ``WorkspaceEdit.documentChanges``.

        Missing or partial capabilities mean unsupported, never assumed.
        """
        workspace_edit = self._client_capabilities.get("workspace", {}).get(
            "workspaceEdit", {}
        )
        return bool(workspace_edit.get("documentChanges"))

    def supported_resource_operations(self) -> frozenset[ResourceOperationKind]:
        """The resource operations the client can perform, or empty when it
        declared none (the spec's default when the client is silent)."""
        workspace_edit = self._client_capabilities.get("workspace", {}).get(
            "workspaceEdit", {}
        )
        declared = workspace_edit.get("resourceOperations") or []
        supported: set[ResourceOperationKind] = set()
        for operation in declared:
            try:
                supported.add(ResourceOperationKind(operation))
            except ValueError:
                # Outside the three kinds the spec defines, so nothing this
                # server could ever put in a WorkspaceEdit anyway.
                logger.warning(
                    f"Client declared an unknown resource operation: {operation!r}"
                )
        return frozenset(supported)

    # ------------------------------------------------------------------
    # Start methods
    # ------------------------------------------------------------------

    async def start_io_async(self) -> None:
        """Start the server on stdin/stdout."""
        logger.info("Starting LSP server on stdio")
        transport = finecode_jsonrpc_module.ServerStdioTransport(
            readable_id="lsp_server"
        )
        self._session.attach(transport)
        await transport.start()
        while not transport._stop_event.is_set():
            await asyncio.sleep(0.05)
        logger.debug("LSP server stdio loop finished")

    async def start_tcp_async(self, host: str, port: int) -> None:
        """Start the server on a TCP port."""
        logger.info("Starting LSP server on TCP %s:%s", host, port)

        async def _handle_connection(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            logger.debug("TCP client connected")
            transport = finecode_jsonrpc_module.TcpServerTransport(
                reader, writer, readable_id="lsp_server_tcp"
            )
            self._session.attach(transport)
            await transport.start()
            while not transport._stop_event.is_set():
                await asyncio.sleep(0.05)
            self.shutdown()
            writer.close()
            if self._tcp_server is not None:
                self._tcp_server.close()

        self._tcp_server = await asyncio.start_server(_handle_connection, host, port)
        addrs = ", ".join(str(sock.getsockname()) for sock in self._tcp_server.sockets)
        logger.info(f"Serving on {addrs}")
        try:
            async with self._tcp_server:
                await self._tcp_server.serve_forever()
        except asyncio.CancelledError:
            logger.debug("TCP server closed")


# ---------------------------------------------------------------------------
# Server factory
# ---------------------------------------------------------------------------


def create_lsp_server() -> LspServer:
    """Create and wire the LSP server with all handlers registered."""
    server = LspServer()
    session = server._session

    def _wrap(method: str, handler):
        """Wrap a handler that takes (server, params) for use with the session."""

        async def _wrapped(params: dict | None) -> typing.Any:
            with telemetry.lsp_request_span(method):
                return await handler(server, params)

        return _wrapped

    # LSP lifecycle
    session.on_request("initialize", _wrap("initialize", _on_initialize))
    session.on_request("shutdown", _wrap("shutdown", _on_shutdown))
    session.on_notification("initialized", _wrap("initialized", _on_initialized))
    session.on_notification("exit", _wrap("exit", _on_exit))

    # Workspace
    session.on_notification(
        "workspace/didChangeWorkspaceFolders",
        _wrap(
            "workspace/didChangeWorkspaceFolders",
            _workspace_did_change_workspace_folders,
        ),
    )
    session.on_request(
        "workspace/executeCommand",
        _wrap("workspace/executeCommand", _on_execute_command),
    )
    session.on_request(
        "server/shutdown", _wrap("server/shutdown", _lsp_server_shutdown)
    )

    # Text document sync
    session.on_notification(
        "textDocument/didOpen", _wrap("textDocument/didOpen", _document_did_open)
    )
    session.on_notification(
        "textDocument/didClose", _wrap("textDocument/didClose", _document_did_close)
    )
    session.on_notification(
        "textDocument/didSave", _wrap("textDocument/didSave", _document_did_save)
    )
    session.on_notification(
        "textDocument/didChange", _wrap("textDocument/didChange", _document_did_change)
    )

    # Formatting
    session.on_request(
        "textDocument/formatting", _wrap("textDocument/formatting", _on_formatting)
    )
    session.on_request(
        "textDocument/rangeFormatting",
        _wrap("textDocument/rangeFormatting", _on_range_formatting),
    )
    session.on_request(
        "textDocument/rangesFormatting",
        _wrap("textDocument/rangesFormatting", _on_ranges_formatting),
    )

    # Code actions
    session.on_request(
        "textDocument/codeAction", _wrap("textDocument/codeAction", _on_code_action)
    )
    session.on_request(
        "codeAction/resolve", _wrap("codeAction/resolve", _on_code_action_resolve)
    )

    # Code lens
    session.on_request(
        "textDocument/codeLens", _wrap("textDocument/codeLens", _on_code_lens)
    )
    session.on_request(
        "codeLens/resolve", _wrap("codeLens/resolve", _on_code_lens_resolve)
    )

    # Diagnostics
    session.on_request(
        "textDocument/diagnostic",
        _wrap("textDocument/diagnostic", _on_document_diagnostic),
    )
    session.on_request(
        "workspace/diagnostic", _wrap("workspace/diagnostic", _on_workspace_diagnostic)
    )

    # Inlay hints
    session.on_request(
        "textDocument/inlayHint", _wrap("textDocument/inlayHint", _on_inlay_hint)
    )
    session.on_request(
        "inlayHint/resolve", _wrap("inlayHint/resolve", _on_inlay_hint_resolve)
    )

    # Semantic tokens
    session.on_request(
        "textDocument/semanticTokens/full",
        _wrap(
            "textDocument/semanticTokens/full",
            semantic_tokens_endpoints.document_semantic_tokens_full,
        ),
    )
    session.on_request(
        "textDocument/semanticTokens/range",
        _wrap(
            "textDocument/semanticTokens/range",
            semantic_tokens_endpoints.document_semantic_tokens_range,
        ),
    )
    session.on_request(
        "textDocument/semanticTokens/full/delta",
        _wrap(
            "textDocument/semanticTokens/full/delta",
            semantic_tokens_endpoints.document_semantic_tokens_full_delta,
        ),
    )

    # Navigation (hover, definition, references, …)
    session.on_request(
        "textDocument/hover",
        _wrap("textDocument/hover", navigation_endpoints.hover),
    )
    session.on_request(
        "textDocument/definition",
        _wrap("textDocument/definition", navigation_endpoints.definition),
    )
    session.on_request(
        "textDocument/references",
        _wrap("textDocument/references", navigation_endpoints.references),
    )
    session.on_request(
        "textDocument/typeDefinition",
        _wrap("textDocument/typeDefinition", navigation_endpoints.type_definition),
    )
    session.on_request(
        "textDocument/implementation",
        _wrap("textDocument/implementation", navigation_endpoints.implementation),
    )
    session.on_request(
        "textDocument/documentHighlight",
        _wrap(
            "textDocument/documentHighlight", navigation_endpoints.document_highlight
        ),
    )

    # Call hierarchy
    session.on_request(
        "textDocument/prepareCallHierarchy",
        _wrap(
            "textDocument/prepareCallHierarchy",
            call_hierarchy_endpoints.prepare_call_hierarchy,
        ),
    )
    session.on_request(
        "callHierarchy/incomingCalls",
        _wrap(
            "callHierarchy/incomingCalls",
            call_hierarchy_endpoints.call_hierarchy_incoming_calls,
        ),
    )
    session.on_request(
        "callHierarchy/outgoingCalls",
        _wrap(
            "callHierarchy/outgoingCalls",
            call_hierarchy_endpoints.call_hierarchy_outgoing_calls,
        ),
    )

    # Type hierarchy
    session.on_request(
        "textDocument/prepareTypeHierarchy",
        _wrap(
            "textDocument/prepareTypeHierarchy",
            type_hierarchy_endpoints.prepare_type_hierarchy,
        ),
    )
    session.on_request(
        "typeHierarchy/supertypes",
        _wrap(
            "typeHierarchy/supertypes",
            type_hierarchy_endpoints.type_hierarchy_supertypes,
        ),
    )
    session.on_request(
        "typeHierarchy/subtypes",
        _wrap(
            "typeHierarchy/subtypes", type_hierarchy_endpoints.type_hierarchy_subtypes
        ),
    )

    return server


# ---------------------------------------------------------------------------
# LSP lifecycle handlers
# ---------------------------------------------------------------------------


async def _on_initialize(server: LspServer, params: dict | None) -> dict:
    logger.info("initialize")
    if params:
        wf = params.get("workspaceFolders") or []
        server._workspace_folders = [{"uri": f["uri"], "name": f["name"]} for f in wf]
        server._client_capabilities = params.get("capabilities") or {}
    return {
        "capabilities": {
            "textDocumentSync": {
                "openClose": True,
                "change": 2,  # Incremental
                "save": True,
            },
            "documentFormattingProvider": True,
            "documentRangeFormattingProvider": True,
            "documentRangesFormattingProvider": True,
            "codeActionProvider": {"resolveProvider": True},
            "codeLensProvider": {"resolveProvider": True},
            "diagnosticProvider": {
                "interFileDependencies": False,
                "workspaceDiagnostics": True,
            },
            "inlayHintProvider": {"resolveProvider": True},
            "semanticTokensProvider": {
                "legend": {
                    "tokenTypes": semantic_tokens_endpoints.SEMANTIC_TOKEN_TYPES,
                    "tokenModifiers": semantic_tokens_endpoints.SEMANTIC_TOKEN_MODIFIERS,
                },
                "full": {"delta": True},
                "range": True,
            },
            "hoverProvider": True,
            "definitionProvider": True,
            "referencesProvider": True,
            "typeDefinitionProvider": True,
            "implementationProvider": True,
            "documentHighlightProvider": True,
            "callHierarchyProvider": True,
            "typeHierarchyProvider": True,
            "executeCommandProvider": {"commands": _EXECUTE_COMMANDS},
            "workspace": {
                "workspaceFolders": {
                    "supported": True,
                    "changeNotifications": True,
                }
            },
        },
        "serverInfo": {
            "name": "FineCode_Workspace_Manager_Server",
            "version": "v1",
        },
    }


def _report_wm_start_failure(server: LspServer) -> None:
    """Forward WM-server failure to the LSP client with stderr output and log path."""
    stderr_path = wm_lifecycle.startup_stderr_log_path()
    try:
        stderr_content = stderr_path.read_text().strip()
    except OSError:
        stderr_content = ""

    if stderr_content:
        server.log_message(
            f"FineCode WM Server stderr:\n{stderr_content}",
            types.MessageType.Error.value,
        )
    else:
        if global_state.lsp_log_file_path is not None:
            expected_wm_log = (
                global_state.lsp_log_file_path.parent.parent
                / "wm_server"
                / "wm_server.log"
            )
            server.log_message(
                f"FineCode WM Server log: {expected_wm_log}",
                types.MessageType.Error.value,
            )
        server.log_message(
            "FineCode WM Server failed to start. See log file above for details.",
            types.MessageType.Error.value,
        )


async def _on_initialized(server: LspServer, _params: dict | None) -> None:
    logger.info("initialized, adding workspace directories")

    workdir = Path.cwd()
    if server._workspace_folders:
        # Serve the first folder this workspace is allowed to serve: a
        # folder of another workspace of the same layout never starts this
        # process's WM. With no initialize folders the working directory is
        # served unchecked, as before.
        refused: list[env_layout.DeclarationRefused] = []
        served: Path | None = None
        for folder in server._workspace_folders:
            candidate = Path(folder["uri"].replace("file://", ""))
            try:
                env_layout.refuse_other_workspace(candidate, Path(sys.prefix))
            except env_layout.DeclarationRefused as exc:
                refused.append(exc)
                continue
            served = candidate
            break
        if served is None:
            for exc in refused:
                server.show_message(
                    f"FineCode: {exc.case}: {exc.message}",
                    types.MessageType.Error.value,
                )
            logger.warning("All workspace folders refused; starting no WM server")
            return
        workdir = served

    # The log file starts here, after classification: an all-refused startup
    # above returns before any log file or WM exists. Until now output goes
    # to stderr only.
    from finecode import logger_utils
    from finecode.wm_server.config import read_configs

    wm_telemetry = read_configs.read_wm_telemetry_config(workdir)
    global_state.lsp_log_file_path = logger_utils.init_logger(
        log_name="lsp_server",
        log_level=global_state.wm_log_level,
        workspace_path=workdir,
        otlp_endpoint=wm_telemetry.otlp_endpoint,
    )

    try:
        wm_lifecycle.ensure_running(workdir, log_level=global_state.wm_log_level)
    except workspace_environment.WorkspaceEnvironmentRefused as exc:
        server.show_message(
            f"FineCode: workspace-environment: {exc.variable}: {exc.reason}",
            types.MessageType.Error.value,
        )
        logger.warning(f"Workspace environment refused: {exc.variable}: {exc.reason}")
        return
    try:
        port = await wm_lifecycle.wait_until_ready()
    except TimeoutError as exc:
        logger.warning(f"FineCode WM server did not start: {exc}")
        port = None

    if global_state.lsp_log_file_path:
        server.log_message(
            f"FineCode LSP Server log: {global_state.lsp_log_file_path}",
            types.MessageType.Info.value,
        )

    if port is None:
        logger.error("Cannot connect to FineCode WM server — no port available")
        _report_wm_start_failure(server)
        return

    # The client object is created before connecting so the notification handlers
    # below can be registered first: connecting re-attaches the session, and
    # notifications the WM sends during that must not fall on the floor.
    global_state.wm_client = ApiClient()
    global_state.wm_client.configure_reconnect(
        ReconnectPolicy(may_start_server=True, workdir=workdir),
        on_reattach=lambda *, first_connect: _attach_session(
            server, first_connect=first_connect
        ),
        on_session_lost=lambda recoverable: _on_session_lost(server, recoverable),
    )

    # Register notification handlers for server→client push messages.
    async def on_tree_changed(push_params: dict) -> None:
        node = push_params.get("node")
        if isinstance(node, dict):
            server.notify_client("actionsNodes/changed", node)

    async def on_user_message(push_params: dict) -> None:
        await send_user_message_notification(
            server, push_params["message"], push_params["type"]
        )

    global_state.wm_client.on_notification("actions/treeChanged", on_tree_changed)
    global_state.wm_client.on_notification("server/userMessage", on_user_message)

    # Forward progress notifications to the IDE progress reporter.
    from fine_inspect_code import inspect_code_action

    from finecode.lsp_server.endpoints.diagnostics import (
        map_lint_message_to_diagnostic,
    )

    def _map_lint_to_document_diagnostic_partial(
        lint_result: inspect_code_action.InspectCodeRunResult,
    ) -> dict:
        related_documents = {}
        for file_path_str, lint_messages in lint_result.messages.items():
            file_report = types.FullDocumentDiagnosticReport(
                items=[map_lint_message_to_diagnostic(m) for m in lint_messages]
            )
            # file_path_str is a ResourceUri (already a file:// URI) — use directly
            related_documents[file_path_str] = file_report
        partial = types.DocumentDiagnosticReportPartialResult(
            related_documents=related_documents
        )
        return _lsp_converter.unstructure(partial)

    def _map_lint_to_workspace_diagnostic_partial(
        lint_result: inspect_code_action.InspectCodeRunResult,
    ) -> dict:
        items = [
            types.WorkspaceFullDocumentDiagnosticReport(
                # file_path_str is a ResourceUri (already a file:// URI) — use directly
                uri=file_path_str,
                items=[map_lint_message_to_diagnostic(m) for m in lint_messages],
            )
            for file_path_str, lint_messages in lint_result.messages.items()
        ]
        partial = types.WorkspaceDiagnosticReportPartialResult(items=items)
        return _lsp_converter.unstructure(partial)

    async def on_partial_result(push_params: dict) -> None:
        token = push_params.get("token")
        value = push_params.get("value")
        if token is None or value is None:
            logger.error("Invalid partial result notification: missing token or value")
            return

        action, endpoint_type = global_state.partial_result_tokens.get(
            token, (None, None)
        )
        if not action or not endpoint_type:
            logger.error(f"No mapping found for partial result token {token}")
            return

        if action == "fine_inspect_code.InspectCodeAction":
            result_by_format = value.get("resultByFormat") or {}
            json_result = result_by_format.get("json")
            if json_result is None:
                logger.error(f"No json result in partial result for token {token}")
                return
            lint_result = _converter.structure(
                json_result, inspect_code_action.InspectCodeRunResult
            )

            if endpoint_type == "document_diagnostic":
                partial_dict = _map_lint_to_document_diagnostic_partial(lint_result)
            elif endpoint_type == "workspace_diagnostic":
                partial_dict = _map_lint_to_workspace_diagnostic_partial(lint_result)
            else:
                logger.error(
                    f"Unknown endpoint_type {endpoint_type} for action {action}"
                )
                return
            server.send_progress(token, partial_dict)
        else:
            logger.warning(f"Unsupported action for partial results: {action}")

    global_state.wm_client.on_notification("actions/partialResult", on_partial_result)

    async def on_progress_notification(push_params: dict) -> None:
        token = push_params.get("token")
        value = push_params.get("value")
        if token is None or value is None:
            logger.error("Invalid progress notification: missing token or value")
            return

        progress_type = value.get("type")
        if progress_type == "begin":
            lsp_value = types.WorkDoneProgressBegin(
                title=value.get("title", ""),
                message=value.get("message"),
                percentage=value.get("percentage"),
                cancellable=value.get("cancellable", False),
            )
        elif progress_type == "report":
            lsp_value = types.WorkDoneProgressReport(
                message=value.get("message"),
                percentage=value.get("percentage"),
            )
        elif progress_type == "end":
            lsp_value = types.WorkDoneProgressEnd(message=value.get("message"))
        else:
            logger.error(f"Unknown progress type: {progress_type}")
            return

        server.send_progress(token, _lsp_converter.unstructure(lsp_value))

    global_state.wm_client.on_notification("actions/progress", on_progress_notification)

    try:
        await global_state.wm_client.connect("127.0.0.1", port, client_id="lsp")
    except (ConnectionRefusedError, OSError) as exc:
        logger.error(f"Could not connect to FineCode WM server: {exc}")
        global_state.wm_client = None
        _report_wm_start_failure(server)
        return
    except ExceptionGroup as error:
        # Raised by the re-attach TaskGroup: the socket is up but the session is
        # not, so FineCode features stay disabled rather than half-working.
        logger.error(
            f"Workspace initialization failed, FineCode features are disabled: {error}"
        )
        return

    log_path = global_state.wm_client.server_info.get("logFilePath")
    if log_path:
        server.log_message(
            f"FineCode WM Server log: {log_path}",
            types.MessageType.Info.value,
        )

    logger.trace("End of initialized handler")


def _on_session_lost(server: LspServer, recoverable: bool) -> None:
    """Close the gate every endpoint waits on, for as long as it can reopen.

    ``server_initialized`` is what each endpoint awaits before it talks to the
    WM, and ``_attach_session`` only clears it once a replacement socket already
    exists.  Between the drop and that point the gate would stand open over a
    client that is not connected, so requests arriving in the reconnect window
    — the window ``restart_wm`` deliberately opens for every other client —
    would dispatch into it instead of waiting for the session to come back.

    Once the client gives up, the gate is reopened rather than left shut: no
    re-attach is coming, and an editor request that blocks forever is worse than
    one that fails saying the WM is not connected.
    """
    if recoverable:
        global_state.server_initialized.clear()
        return

    global_state.server_initialized.set()
    logger.error("Lost the FineCode WM server session and could not reconnect")
    server.log_message(
        "FineCode: lost the connection to the workspace server and could not "
        "reconnect. Restart the editor's FineCode extension to try again.",
        types.MessageType.Error.value,
    )


async def _add_workspace_dir(server: LspServer, dir_path: Path) -> bool:
    """Add one folder, showing an `other-workspace` refusal instead of raising.

    Returns whether the folder is served. Only the named refusal is handled
    per-folder; any other exception propagates on today's failure path.
    """
    assert global_state.wm_client is not None
    try:
        await global_state.wm_client.add_dir(dir_path, start_runners=False)
    except ApiServerError as exc:
        if "other-workspace" not in str(exc):
            raise
        server.show_message(f"FineCode: {exc}", types.MessageType.Error.value)
        return False
    return True


async def _attach_session(server: LspServer, *, first_connect: bool) -> None:
    """Establish everything the WM holds on this client's behalf.

    Awaited by ``ApiClient`` on first connect and again after every reconnect,
    so the two paths cannot drift (ADR-0074 rule 3). The notification handlers
    are deliberately not re-registered here: they live on the client object and
    survive, unlike the workspace directories and open documents, which a
    restarted WM has never heard of.
    """
    if global_state.wm_client is None:
        return

    global_state.server_initialized.clear()
    served: list[bool] = []

    async def _add_one(folder: dict) -> None:
        if await _add_workspace_dir(server, Path(folder["uri"].replace("file://", ""))):
            served.append(True)

    async with asyncio.TaskGroup() as tg:
        for folder in server._workspace_folders:
            tg.create_task(_add_one(folder))

    if not first_connect:
        # The editor will not re-send these, and without them the WM answers
        # from what is on disk while the buffer says something else.
        for document in list(global_state.opened_documents.values()):
            await global_state.wm_client.notify_document_opened(
                uri=document["uri"],
                version=document["version"],
                text=document["text"],
            )
        logger.info(
            f"Reconnected to the FineCode WM server: workspace re-added and "
            f"{len(global_state.opened_documents)} open document(s) re-supplied. "
            f"Any action that was running was lost."
        )

    if served or not server._workspace_folders:
        global_state.server_initialized.set()


async def _on_shutdown(_server: LspServer, _params: dict | None) -> None:
    logger.info("on shutdown handler")
    if global_state.wm_client is not None:
        asyncio.ensure_future(global_state.wm_client.close())
        global_state.wm_client = None


async def _on_exit(_server: LspServer, _params: dict | None) -> None:
    logger.info("exit handler")


async def _workspace_did_change_workspace_folders(
    _server: LspServer, params: dict | None
) -> None:
    if params is None:
        return
    typed = _lsp_converter.structure(params, types.DidChangeWorkspaceFoldersParams)
    logger.trace(f"Workspace dirs were changed: {typed}")
    if global_state.wm_client is None:
        logger.warning("WM client not connected, ignoring workspace folder change")
        return

    for ws_folder in typed.event.removed:
        await global_state.wm_client.remove_dir(
            Path(ws_folder.uri.removeprefix("file://"))
        )
    for ws_folder in typed.event.added:
        await _add_workspace_dir(_server, Path(ws_folder.uri.removeprefix("file://")))


async def _lsp_server_shutdown(_server: LspServer, _params: dict | None) -> dict:
    """Handle ``server/shutdown`` — explicitly stop the WM server."""
    logger.info("server/shutdown request received, stopping WM server")
    if global_state.wm_client is not None:
        try:
            await global_state.wm_client.request("server/shutdown", {})
        except Exception:
            logger.warning("WM server did not respond to shutdown request")
        await global_state.wm_client.close()
        global_state.wm_client = None
    return {}


# ---------------------------------------------------------------------------
# workspace/executeCommand dispatcher
# ---------------------------------------------------------------------------


async def _on_execute_command(server: LspServer, params: dict | None) -> typing.Any:
    if params is None:
        return None
    command = params.get("command", "")
    arguments: list = params.get("arguments") or []

    logger.info(f"execute command: {command}")
    await global_state.server_initialized.wait()

    if command == "finecode.getActions":
        return await action_tree_endpoints.list_actions(server, *arguments)
    elif command == "finecode.getActionsForPosition":
        return await action_tree_endpoints.list_actions_for_position(server, *arguments)
    elif command == "finecode.listProjects":
        return await action_tree_endpoints.list_projects(server)
    elif command == "finecode.runBatch":
        return await action_tree_endpoints.run_batch(server, *arguments)
    elif command == "finecode.runAction":
        return await action_tree_endpoints.run_action(server, *arguments)
    elif command == "finecode.runActionOnFile":
        return await action_tree_endpoints.run_action_on_file(server, *arguments)
    elif command == "finecode.runActionOnProject":
        return await action_tree_endpoints.run_action_on_project(server, *arguments)
    elif command == "finecode.reloadAction":
        return await action_tree_endpoints.reload_action(server, *arguments)
    elif command == "finecode.restartExtensionRunner":
        return await restart_extension_runner(server, *arguments)
    elif command == "finecode.restartAndDebugExtensionRunner":
        return await restart_and_debug_extension_runner(server, *arguments)
    elif command == "finecode.reloadConfig":
        return await reload_config(server, *arguments)
    elif command == "finecode.restartWm":
        return await restart_wm(server)
    else:
        logger.warning(f"Unknown command: {command}")
        return None


# ---------------------------------------------------------------------------
# Text document sync handlers
# ---------------------------------------------------------------------------


async def _document_did_open(server: LspServer, params: dict | None) -> None:
    typed = _lsp_converter.structure(params, types.DidOpenTextDocumentParams)
    await document_sync_endpoints.document_did_open(server, typed)


async def _document_did_close(server: LspServer, params: dict | None) -> None:
    typed = _lsp_converter.structure(params, types.DidCloseTextDocumentParams)
    await document_sync_endpoints.document_did_close(server, typed)


async def _document_did_save(server: LspServer, params: dict | None) -> None:
    typed = _lsp_converter.structure(params, types.DidSaveTextDocumentParams)
    await document_sync_endpoints.document_did_save(server, typed)


async def _document_did_change(server: LspServer, params: dict | None) -> None:
    typed = _lsp_converter.structure(params, types.DidChangeTextDocumentParams)
    await document_sync_endpoints.document_did_change(server, typed)


# ---------------------------------------------------------------------------
# Formatting handlers
# ---------------------------------------------------------------------------


async def _on_formatting(server: LspServer, params: dict | None) -> list | None:
    typed = _lsp_converter.structure(params, types.DocumentFormattingParams)
    result = await formatting_endpoints.format_document(server, typed)
    return _lsp_converter.unstructure(result) if result is not None else result


async def _on_range_formatting(server: LspServer, params: dict | None) -> list | None:
    typed = _lsp_converter.structure(params, types.DocumentRangeFormattingParams)
    result = await formatting_endpoints.format_range(server, typed)
    return _lsp_converter.unstructure(result) if result else result


async def _on_ranges_formatting(server: LspServer, params: dict | None) -> list | None:
    typed = _lsp_converter.structure(params, types.DocumentRangesFormattingParams)
    result = await formatting_endpoints.format_ranges(server, typed)
    return _lsp_converter.unstructure(result) if result else result


# ---------------------------------------------------------------------------
# Code actions / lens handlers
# ---------------------------------------------------------------------------


async def _on_code_action(server: LspServer, params: dict | None) -> list | None:
    typed = _lsp_converter.structure(params, types.CodeActionParams)
    result = await code_actions_endpoints.document_code_action(server, typed)
    return _lsp_converter.unstructure(result) if result else result


async def _on_code_action_resolve(
    server: LspServer, params: dict | None
) -> dict | None:
    typed = _lsp_converter.structure(params, types.CodeAction)
    result = await code_actions_endpoints.code_action_resolve(server, typed)
    return _lsp_converter.unstructure(result) if result else result


async def _on_code_lens(server: LspServer, params: dict | None) -> list | None:
    typed = _lsp_converter.structure(params, types.CodeLensParams)
    result = await code_lens_endpoints.document_code_lens(server, typed)
    return _lsp_converter.unstructure(result) if result else result


async def _on_code_lens_resolve(server: LspServer, params: dict | None) -> dict | None:
    typed = _lsp_converter.structure(params, types.CodeLens)
    result = await code_lens_endpoints.code_lens_resolve(server, typed)
    return _lsp_converter.unstructure(result) if result else result


# ---------------------------------------------------------------------------
# Diagnostics handlers
# ---------------------------------------------------------------------------


async def _on_document_diagnostic(
    server: LspServer, params: dict | None
) -> dict | None:
    typed = _lsp_converter.structure(params, types.DocumentDiagnosticParams)
    result = await diagnostics_endpoints.document_diagnostic(server, typed)
    return _lsp_converter.unstructure(result) if result is not None else None


async def _on_workspace_diagnostic(
    server: LspServer, params: dict | None
) -> dict | None:
    typed = _lsp_converter.structure(params, types.WorkspaceDiagnosticParams)
    result = await diagnostics_endpoints.workspace_diagnostic(server, typed)
    return _lsp_converter.unstructure(result) if result is not None else None


# ---------------------------------------------------------------------------
# Inlay hints handlers
# ---------------------------------------------------------------------------


async def _on_inlay_hint(server: LspServer, params: dict | None) -> list | None:
    typed = _lsp_converter.structure(params, types.InlayHintParams)
    result = await inlay_hints_endpoints.document_inlay_hint(server, typed)
    return _lsp_converter.unstructure(result) if result else result


async def _on_inlay_hint_resolve(server: LspServer, params: dict | None) -> dict | None:
    typed = _lsp_converter.structure(params, types.InlayHint)
    result = await inlay_hints_endpoints.inlay_hint_resolve(server, typed)
    return _lsp_converter.unstructure(result) if result else result


# ---------------------------------------------------------------------------
# Command implementations (finecode.* commands)
# ---------------------------------------------------------------------------


async def reload_config(
    _server: LspServer, tree_node: dict | None = None, _param2: typing.Any = None
) -> dict | None:
    """Make the configuration on disk take effect for a project.

    ``tree_node`` carries the project in ``projectPath``; ``{"allProjects": true}``
    recovers the whole workspace. Workspace width is asked for, never reached by
    omitting the project (ADR-0078).
    """
    logger.info(f"reload config {tree_node}")
    await global_state.server_initialized.wait()

    if global_state.wm_client is None:
        logger.error("Config recovery requested but WM client not connected")
        return None

    node = tree_node or {}
    all_projects = bool(node.get("allProjects", False))
    project = None
    if not all_projects:
        node_id = node.get("projectPath")
        if not node_id:
            logger.error(
                "Config recovery needs a projectPath, or allProjects to recover "
                "the whole workspace"
            )
            return None
        project = node_id.split("::")[0]

    projects = await global_state.wm_client.reload_config(
        project=project, all_projects=all_projects
    )
    return {"projects": projects}


async def restart_wm(_server: LspServer) -> dict | None:
    """Replace the WM server process, so an edit to FineCode's own code takes effect.

    Every other connected client is disconnected and reconnects on its own
    (ADR-0074); they are reported here so the caller knows whom it disturbed.
    """
    logger.info("restart WM server")
    await global_state.server_initialized.wait()

    if global_state.wm_client is None:
        logger.error("WM replacement requested but WM client not connected")
        return None

    info = await global_state.wm_client.get_info()
    other_clients = [label for label in info.get("clients", []) if label != "lsp"]
    workdir = Path.cwd()
    if _server._workspace_folders:
        workdir = Path(_server._workspace_folders[0]["uri"].replace("file://", ""))

    replacement = await wm_lifecycle.replace_running_server(
        global_state.wm_client, workdir
    )
    return {
        "restarted": True,
        "previousPid": info.get("pid"),
        "port": replacement["port"],
        "otherClientsDisconnected": other_clients,
    }


async def restart_extension_runner(
    _server: LspServer, tree_node: dict, _param2: typing.Any = None
) -> None:
    logger.info(f"restart extension runner {tree_node}")
    await global_state.server_initialized.wait()

    if global_state.wm_client is None:
        logger.error("Restart runner requested but WM client not connected")
        return

    runner_id = tree_node["projectPath"]
    parts = runner_id.split("::")
    await global_state.wm_client.restart_runner(project=parts[0], env=parts[-1])


async def restart_and_debug_extension_runner(
    _server: LspServer, tree_node: dict, _params2: typing.Any = None
) -> None:
    logger.info(f"restart and debug extension runner {tree_node}")
    await global_state.server_initialized.wait()

    if global_state.wm_client is None:
        logger.error("Restart+debug runner requested but WM client not connected")
        return

    runner_id = tree_node["projectPath"]
    parts = runner_id.split("::")
    await global_state.wm_client.restart_runner(
        project=parts[0], env=parts[-1], debug=True
    )


# ---------------------------------------------------------------------------
# Notification / request helpers
# ---------------------------------------------------------------------------


async def send_user_message_notification(
    server: LspServer, message: str, message_type: str
) -> None:
    message_type_pascal = message_type[0] + message_type[1:].lower()
    server.show_message(message, types.MessageType[message_type_pascal].value)


async def send_user_message_request(
    server: LspServer, message: str, message_type: str
) -> None:
    message_type_pascal = message_type[0] + message_type[1:].lower()
    await server.send_request_to_client(
        "window/showMessageRequest",
        {
            "type": types.MessageType[message_type_pascal].value,
            "message": message,
        },
    )


async def start_debug_session(server: LspServer, params: dict) -> None:
    res = await server.send_request_to_client("ide/startDebugging", params)
    logger.info(f"started debugging: {res}")


__all__ = ["LspServer", "create_lsp_server"]
