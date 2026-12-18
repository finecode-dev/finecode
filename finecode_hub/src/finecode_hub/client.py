"""Client library for the Hub API (Part 1)."""

from __future__ import annotations

import asyncio
import collections.abc
import contextlib
import os
import sys
import typing

from finecode_jsonrpc import (
    ConnectionClosed,
    JsonObject,
    JsonRpcError,
    JsonRpcStreamConnection,
    JsonValue,
    connect_unix,
)
from loguru import logger

from . import model, wire
from .api_types import OutcomeStatus, Target
from .boundaries.ops import RecreateResultJson, StartResultJson, StopResultJson
from .boundaries.remote_migration import MigrateRemoteResultJson
from .boundaries.services import ServicesResultJson
from .errors import HubRefusal, ReasonName
from .model import API_VERSION
from .paths import HubPaths, server_environment
from .products import api as products_api
from .products.api import (
    ConfirmedRegistration,
    LayoutProposalJson,
    ProposalJson,
    RegistrationResultJson,
    UnregisterResultJson,
)
from .products.credential_refs import refs_to_json
from .products.ops import SetOtelResultJson
from .products.records import CredentialRef, Source
from .records import RecordLoaded, read_record

_HANDSHAKE_TIMEOUT = 10.0
_REQUEST_TIMEOUT = 30.0


class ServerReleaseMismatch(Exception):
    """The live server runs another release and is busy."""

    def __init__(
        self,
        server_release: str,
        client_release: str,
        operation: str | None = None,
        operation_id: str | None = None,
    ) -> None:
        super().__init__(f"Server runs {server_release}, client wants {client_release}")
        self.server_release = server_release
        self.client_release = client_release
        self.operation = operation
        self.operation_id = operation_id


def _refusal_from_data(data: typing.Any) -> HubRefusal | None:
    return HubRefusal.from_wire(typing.cast(JsonValue, data))


def _bad_result(operation: str) -> HubRefusal:
    return HubRefusal(
        ReasonName.INVALID_REQUEST, f"Bad {operation} result from the server"
    )


def _checked_result(
    result: JsonValue, operation: str, keys: collections.abc.Collection[str]
) -> JsonObject:
    """A result naming every key the release reads, or a typed refusal."""
    if not isinstance(result, dict):
        raise _bad_result(operation)
    for key in keys:
        if key not in result:
            raise _bad_result(operation)
    return result


class HubClient:
    """One connection to the Hub server, with progress demultiplexing."""

    def __init__(
        self,
        connection: JsonRpcStreamConnection,
        *,
        install: model.InstallRef,
        release: str,
        server_pid: int | None = None,
    ) -> None:
        self._connection = connection
        self._install = install
        self._release = release
        self._server_pid = server_pid
        self._progress_cbs: dict[
            str, list[collections.abc.Callable[[model.ProgressEvent], typing.Any]]
        ] = {}
        self._finished_cbs: dict[
            str, list[collections.abc.Callable[[model.FinishedEvent], typing.Any]]
        ] = {}
        self._finished_results: dict[str, model.FinishedEvent] = {}
        self._finished_waiters: dict[
            str, list[asyncio.Future[model.FinishedEvent]]
        ] = {}
        self._disconnect_reason: str | None = None
        connection.on_notification("hub/progress", self._on_progress)
        connection.on_notification("hub/finished", self._on_finished)
        connection.on_notification("hub/disconnected", self._on_disconnected)

    @property
    def release(self) -> str:
        return self._release

    @property
    def install(self) -> model.InstallRef:
        return self._install

    @property
    def server_pid(self) -> int | None:
        return self._server_pid

    async def _on_progress(self, params: JsonObject | None) -> None:
        if not isinstance(params, dict):
            return
        try:
            event = wire.parse_progress_event(params)
        except wire.WireError:
            logger.debug("Dropping an unparseable hub/progress notification")
            return
        for callback in list(self._progress_cbs.get(event.operation_id, [])):
            try:
                result = callback(event)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:  # noqa: BLE001
                logger.debug(
                    f"Dropping a failing progress callback for {event.operation_id}"
                )
                continue

    async def _on_finished(self, params: JsonObject | None) -> None:
        if not isinstance(params, dict):
            return
        try:
            event = wire.parse_finished_event(params)
        except wire.WireError:
            logger.debug("Dropping an unparseable hub/finished notification")
            return
        operation_id = event.operation_id
        self._finished_results[operation_id] = event
        for callback in list(self._finished_cbs.get(operation_id, [])):
            try:
                result = callback(event)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:  # noqa: BLE001
                logger.debug(f"Dropping a failing finished callback for {operation_id}")
                continue
        for waiter in self._finished_waiters.pop(operation_id, []):
            if not waiter.done():
                waiter.set_result(event)

    async def _on_disconnected(self, params: JsonObject | None) -> None:
        reason = params.get("reason") if isinstance(params, dict) else None
        self._disconnect_reason = reason if isinstance(reason, str) else "eof"

    def on_progress(
        self,
        operation_id: str,
        callback: collections.abc.Callable[[model.ProgressEvent], typing.Any],
    ) -> None:
        self._progress_cbs.setdefault(operation_id, []).append(callback)

    def on_finished(
        self,
        operation_id: str,
        callback: collections.abc.Callable[[model.FinishedEvent], typing.Any],
    ) -> None:
        existing = self._finished_results.get(operation_id)
        if existing is not None:
            try:
                result = callback(existing)
                if asyncio.iscoroutine(result):
                    _ = asyncio.get_running_loop().create_task(result)
            except Exception:  # noqa: BLE001
                logger.debug(f"Dropping a failing finished callback for {operation_id}")
            return
        self._finished_cbs.setdefault(operation_id, []).append(callback)

    async def wait_finished(
        self, operation_id: str, timeout: float | None = None
    ) -> model.FinishedEvent:
        existing = self._finished_results.get(operation_id)
        if existing is not None:
            return existing
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[model.FinishedEvent] = loop.create_future()
        self._finished_waiters.setdefault(operation_id, []).append(waiter)
        closed = asyncio.ensure_future(self._connection.wait_closed())
        try:
            _ = await asyncio.wait(
                {waiter, closed}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            _ = closed.cancel()
        if waiter.done():
            return waiter.result()
        waiters = self._finished_waiters.get(operation_id, [])
        if waiter in waiters:
            waiters.remove(waiter)
        _ = waiter.cancel()
        if closed.done() and not closed.cancelled():
            raise ConnectionClosed(closed.result())
        raise TimeoutError

    async def request_raw(
        self, method: str, params: JsonObject | None, *, timeout: float | None = None
    ) -> JsonValue:
        try:
            return await self._connection.request(
                method, params, timeout=timeout or _REQUEST_TIMEOUT
            )
        except JsonRpcError as exc:
            if exc.code == -32001:
                refusal = _refusal_from_data(exc.data)
                if refusal is not None:
                    raise refusal from None
            raise

    async def _request(
        self, method: str, params: JsonObject | None, *, timeout: float | None = None
    ) -> JsonValue:
        return await self.request_raw(method, params, timeout=timeout)

    async def call(
        self,
        operation: str,
        target: Target,
        params: JsonObject,
        subscribe: bool = False,
        *,
        timeout: float | None = None,
    ) -> model.CallResult:
        result = await self._request(
            "hub/call",
            typing.cast(
                JsonObject,
                {
                    "operation": operation,
                    "target": dict(target),
                    "params": dict(params),
                    "subscribe": subscribe,
                },
            ),
            timeout=timeout,
        )
        if not isinstance(result, dict):
            raise HubRefusal(
                ReasonName.INVALID_REQUEST, "Bad call result from the server"
            )
        try:
            return wire.parse_call_result(typing.cast(JsonObject, result))
        except wire.WireError:
            raise HubRefusal(
                ReasonName.INVALID_REQUEST, "Bad call result from the server"
            ) from None

    async def subscribe(
        self,
        operation_id: str,
        on_progress: collections.abc.Callable[[model.ProgressEvent], typing.Any]
        | None = None,
        on_finished: collections.abc.Callable[[model.FinishedEvent], typing.Any]
        | None = None,
        *,
        timeout: float | None = None,
    ) -> model.OperationState:
        if on_progress is not None:
            self.on_progress(operation_id, on_progress)
        if on_finished is not None:
            self.on_finished(operation_id, on_finished)
        result = await self._request(
            "hub/subscribe",
            typing.cast(JsonObject, {"operationId": operation_id}),
            timeout=timeout,
        )
        if not isinstance(result, dict):
            raise HubRefusal(
                ReasonName.INVALID_REQUEST, "Bad subscribe result from the server"
            )
        try:
            return wire.parse_operation_state(typing.cast(JsonObject, result))
        except wire.WireError:
            raise HubRefusal(
                ReasonName.INVALID_REQUEST, "Bad subscribe result from the server"
            ) from None

    async def cancel(self, operation_id: str, *, timeout: float | None = None) -> None:
        await self._request(
            "hub/cancel",
            typing.cast(JsonObject, {"operationId": operation_id}),
            timeout=timeout,
        )

    async def replace(self, release: str, *, timeout: float | None = None) -> None:
        await self._request(
            "hub/replace",
            typing.cast(JsonObject, {"release": release}),
            timeout=timeout,
        )

    async def list_operations(
        self, *, timeout: float | None = None
    ) -> tuple[model.OperationInfo, ...]:
        result = await self._request("hub/listOperations", None, timeout=timeout)
        if not isinstance(result, dict):
            raise HubRefusal(ReasonName.INVALID_REQUEST, "Bad listOperations result")
        try:
            return wire.parse_operation_list(typing.cast(JsonObject, result))
        except wire.WireError:
            raise HubRefusal(
                ReasonName.INVALID_REQUEST, "Bad listOperations result"
            ) from None

    async def overview(self, *, timeout: float | None = None) -> model.Overview:
        answered = await self.call(
            "status",
            {"product": None, "workspace": None},
            {},
            timeout=timeout,
        )
        if not isinstance(answered, model.Answered):
            raise HubRefusal(ReasonName.INVALID_REQUEST, "Bad status result")
        try:
            return wire.parse_overview(answered.result)
        except wire.WireError:
            raise HubRefusal(ReasonName.INVALID_REQUEST, "Bad status result") from None

    async def _query(
        self, operation: str, params: JsonObject, *, timeout: float | None = None
    ) -> JsonObject:
        answered = await self.call(
            operation, {"product": None, "workspace": None}, params, timeout=timeout
        )
        if not isinstance(answered, model.Answered):
            raise _bad_result(operation)
        return answered.result

    async def _change(
        self,
        operation: str,
        product: str,
        params: JsonObject,
        *,
        timeout: float | None = None,
    ) -> JsonObject:
        """Run a product operation to its outcome, refusing on failure.

        The subscribe registers the connection for the finished event;
        the server replays a recorded outcome when the operation already
        finished between the call and the subscribe.
        """
        started = await self.call(
            operation,
            {"product": product, "workspace": None},
            params,
            timeout=timeout,
        )
        if isinstance(started, model.Answered):
            return started.result
        await self.subscribe(started.operation_id, timeout=timeout)
        outcome = (
            await self.wait_finished(started.operation_id, timeout=timeout)
        ).outcome
        if outcome.status is OutcomeStatus.DONE:
            return outcome.result if outcome.result is not None else {}
        try:
            reason = ReasonName(outcome.reason or "operation-failed")
        except ValueError:
            reason = ReasonName.OPERATION_FAILED
        raise HubRefusal(
            reason,
            f"Operation {operation} failed: {outcome.reason or 'unknown'}",
            **outcome.concerns,
        )

    async def propose_registration(
        self,
        source: Source,
        layout_root: str,
        credentials: collections.abc.Sequence[CredentialRef] = (),
        *,
        timeout: float | None = None,
    ) -> ProposalJson:
        """Propose a registration; records nothing."""
        result = await self._query(
            "propose_registration",
            typing.cast(
                JsonObject,
                {
                    "source": products_api.source_to_json(source),
                    "layoutRoot": layout_root,
                    "credentials": refs_to_json(credentials),
                },
            ),
            timeout=timeout,
        )
        return typing.cast(
            ProposalJson,
            _checked_result(
                result,
                "propose_registration",
                (
                    "source",
                    "commit",
                    "definition",
                    "definitionDigest",
                    "unknownKeys",
                    "credentials",
                    "existingStores",
                    "layoutRootExists",
                ),
            ),
        )

    async def propose_layout(
        self, layout_root: str, product: str, *, timeout: float | None = None
    ) -> LayoutProposalJson:
        """Propose registering existing wrappers; registers nothing."""
        result = await self._query(
            "propose_layout",
            {"layoutRoot": layout_root, "product": product},
            timeout=timeout,
        )
        return typing.cast(
            LayoutProposalJson,
            _checked_result(
                result,
                "propose_layout",
                ("wrappersWithoutRecord", "completeness", "ownership"),
            ),
        )

    async def register_product(
        self,
        product: str,
        confirmed: ConfirmedRegistration,
        *,
        timeout: float | None = None,
    ) -> RegistrationResultJson:
        """Register a product from its confirmation, following it to completion."""
        result = await self._change(
            "register_product",
            product,
            typing.cast(
                JsonObject,
                products_api.confirmed_registration_to_json(confirmed),
            ),
            timeout=timeout,
        )
        return typing.cast(
            RegistrationResultJson,
            _checked_result(
                result, "register_product", ("layoutRoot", "commit", "stores")
            ),
        )

    async def reconfirm_product(
        self,
        product: str,
        confirmed: ConfirmedRegistration,
        *,
        timeout: float | None = None,
    ) -> RegistrationResultJson:
        """Re-confirm a product, following it to completion.

        The confirmation's layout root is not sent: the server uses the
        recorded one and refuses when they differ.
        """
        result = await self._change(
            "reconfirm_product",
            product,
            typing.cast(
                JsonObject,
                products_api.confirmed_registration_to_json(
                    confirmed, include_layout_root=False
                ),
            ),
            timeout=timeout,
        )
        return typing.cast(
            RegistrationResultJson,
            _checked_result(
                result, "reconfirm_product", ("layoutRoot", "commit", "stores")
            ),
        )

    async def set_credentials(
        self,
        product: str,
        credentials: collections.abc.Sequence[CredentialRef],
        *,
        timeout: float | None = None,
    ) -> None:
        """Replace one product's credential references atomically."""
        _ = await self._change(
            "set_credentials",
            product,
            typing.cast(JsonObject, {"credentials": refs_to_json(credentials)}),
            timeout=timeout,
        )

    async def record_supported_range(
        self, product: str, specifier: str, *, timeout: float | None = None
    ) -> None:
        """Write one product's supported Hub versions to the registry."""
        _ = await self._change(
            "record_supported_range",
            product,
            {"supportedHubVersions": specifier},
            timeout=timeout,
        )

    async def set_otel(
        self, product: str, on: bool, *, timeout: float | None = None
    ) -> SetOtelResultJson:
        """Write one product's otel setting; starts and stops nothing."""
        result = await self._change("set_otel", product, {"on": on}, timeout=timeout)
        return typing.cast(
            SetOtelResultJson, _checked_result(result, "set_otel", ("on", "changed"))
        )

    async def move_ownership(
        self, product: str, *, timeout: float | None = None
    ) -> None:
        """Move a product's ownership to this install."""
        _ = await self._change("move_ownership", product, {}, timeout=timeout)

    async def _change_workspace(
        self,
        operation: str,
        product: str,
        workspace: str,
        params: JsonObject,
        *,
        timeout: float | None = None,
    ) -> JsonObject:
        started = await self.call(
            operation,
            {"product": product, "workspace": workspace},
            params,
            timeout=timeout,
        )
        if isinstance(started, model.Answered):
            return started.result
        await self.subscribe(started.operation_id, timeout=timeout)
        outcome = (
            await self.wait_finished(started.operation_id, timeout=timeout)
        ).outcome
        if outcome.status is OutcomeStatus.DONE:
            return outcome.result if outcome.result is not None else {}
        try:
            reason = ReasonName(outcome.reason or "operation-failed")
        except ValueError:
            reason = ReasonName.OPERATION_FAILED
        raise HubRefusal(
            reason,
            f"Operation {operation} failed: {outcome.reason or 'unknown'}",
            **outcome.concerns,
        )

    async def start(
        self, product: str, workspace: str, *, timeout: float | None = None
    ) -> StartResultJson:
        """Start one workspace's container."""
        result = await self._change_workspace(
            "start", product, workspace, {}, timeout=timeout
        )
        return typing.cast(
            StartResultJson,
            _checked_result(
                result,
                "start",
                (
                    "boundaryState",
                    "container",
                    "created",
                    "prepared",
                    "startCommands",
                    "repeated",
                ),
            ),
        )

    async def stop(
        self, product: str, workspace: str, *, timeout: float | None = None
    ) -> StopResultJson:
        """Stop one workspace's container."""
        result = await self._change_workspace(
            "stop", product, workspace, {}, timeout=timeout
        )
        return typing.cast(
            StopResultJson,
            _checked_result(result, "stop", ("boundaryState",)),
        )

    async def recreate(
        self,
        product: str,
        workspace: str,
        *,
        layer_loss_acknowledged: bool,
        timeout: float | None = None,
    ) -> RecreateResultJson:
        """Recreate one workspace's container, acknowledging the layer loss."""
        result = await self._change_workspace(
            "recreate",
            product,
            workspace,
            typing.cast(JsonObject, {"layerLossAcknowledged": layer_loss_acknowledged}),
            timeout=timeout,
        )
        return typing.cast(
            RecreateResultJson,
            _checked_result(
                result,
                "recreate",
                (
                    "boundaryState",
                    "container",
                    "imageId",
                    "repoDigest",
                    "prepareCommands",
                ),
            ),
        )

    async def migrate_remote(
        self, product: str, workspace: str, *, timeout: float | None = None
    ) -> MigrateRemoteResultJson:
        """Rename one workspace's clones' hub remote to store."""
        result = await self._change_workspace(
            "migrate_remote", product, workspace, {}, timeout=timeout
        )
        return typing.cast(
            MigrateRemoteResultJson,
            _checked_result(result, "migrate_remote", ("clones",)),
        )

    async def start_services(
        self,
        product: str,
        services: collections.abc.Sequence[str] | None = None,
        *,
        timeout: float | None = None,
    ) -> ServicesResultJson:
        """Start a product's services."""
        params: dict[str, typing.Any] = {}
        if services is not None:
            params["services"] = list(services)
        result = await self._change(
            "start_services", product, typing.cast(JsonObject, params), timeout=timeout
        )
        return typing.cast(
            ServicesResultJson, _checked_result(result, "start_services", ("services",))
        )

    async def stop_services(
        self,
        product: str,
        services: collections.abc.Sequence[str] | None = None,
        *,
        timeout: float | None = None,
    ) -> ServicesResultJson:
        """Stop a product's services."""
        params: dict[str, typing.Any] = {}
        if services is not None:
            params["services"] = list(services)
        result = await self._change(
            "stop_services", product, typing.cast(JsonObject, params), timeout=timeout
        )
        return typing.cast(
            ServicesResultJson, _checked_result(result, "stop_services", ("services",))
        )

    async def unregister_product(
        self, product: str, *, timeout: float | None = None
    ) -> UnregisterResultJson:
        """Unregister a product, deleting the state this part owns."""
        result = await self._change("unregister_product", product, {}, timeout=timeout)
        return typing.cast(
            UnregisterResultJson,
            _checked_result(result, "unregister_product", ("removed",)),
        )

    async def close(self) -> None:
        await self._connection.close()

    async def wait_closed(self) -> str:
        if self._disconnect_reason is not None:
            return self._disconnect_reason
        try:
            reason = await self._connection.wait_closed()
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Wait for close ended: {exc}")
            return self._disconnect_reason or "eof"
        return self._disconnect_reason or reason


async def _handshake(
    connection: JsonRpcStreamConnection, client_release: str
) -> tuple[str, model.InstallRef]:
    try:
        result = await connection.request(
            "hub/handshake",
            typing.cast(
                JsonObject,
                {
                    "apiVersion": {
                        "major": API_VERSION.major,
                        "minor": API_VERSION.minor,
                    },
                    "client": "finecode-hub",
                    "clientRelease": client_release,
                },
            ),
            timeout=_HANDSHAKE_TIMEOUT,
        )
    except JsonRpcError as exc:
        if exc.code == -32001:
            refusal = _refusal_from_data(exc.data)
            if refusal is not None:
                raise refusal from None
        raise
    if not isinstance(result, dict):
        raise HubRefusal(ReasonName.INVALID_REQUEST, "Bad handshake result")
    try:
        reply = wire.parse_handshake_reply(typing.cast(JsonObject, result))
    except wire.WireError:
        raise HubRefusal(ReasonName.INVALID_REQUEST, "Bad handshake result") from None
    return reply.release, reply.install


async def _try_connect(
    paths: HubPaths, client_release: str, *, timeout: float = 2.0
) -> HubClient | None:
    try:
        connection = await connect_unix(paths.socket_path, timeout=timeout)
    except Exception:  # noqa: BLE001
        return None
    try:
        release, install = await _handshake(connection, client_release)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"No live server at {paths.socket_path}: {exc}")
        with contextlib.suppress(Exception):
            await connection.close()
        return None
    return HubClient(connection, install=install, release=release)


async def _wait_socket_accepts(
    paths: HubPaths,
    child: asyncio.subprocess.Process,
    *,
    timeout: float,
) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if child.returncode is not None:
            return False
        try:
            _, writer = await asyncio.open_unix_connection(str(paths.socket_path))
        except (FileNotFoundError, ConnectionRefusedError, OSError):
            await asyncio.sleep(0.05)
            continue
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        return True
    return child.returncode is None


async def _wait_socket_gone(paths: HubPaths, *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if not paths.socket_path.exists():
            return
        await asyncio.sleep(0.05)


def _start_failure_refusal(paths: HubPaths) -> HubRefusal | None:
    loaded = read_record(paths.start_failure_path)
    if not isinstance(loaded, RecordLoaded):
        return None
    refusal = loaded.data.get("refusal")
    if not isinstance(refusal, dict):
        return None
    parsed = _refusal_from_data(refusal)
    return parsed


async def _spawn_and_connect(
    paths: HubPaths,
    release: str,
    command_base: collections.abc.Sequence[str],
    start_timeout_s: float,
) -> HubClient:
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(paths.state_dir, 0o700)
    command = [
        *command_base,
        "--state-dir",
        str(paths.state_dir),
        "--install-prefix",
        str(paths.install.prefix),
    ]
    child = await asyncio.create_subprocess_exec(
        *command,
        env=server_environment(paths),
        cwd=str(paths.state_dir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    ok = await _wait_socket_accepts(paths, child, timeout=start_timeout_s)
    if not ok or child.returncode is not None:
        with contextlib.suppress(Exception):
            if child.returncode is None:
                child.terminate()
                await asyncio.wait_for(child.wait(), timeout=5.0)
            else:
                await child.wait()
        refusal = _start_failure_refusal(paths)
        if refusal is not None:
            raise refusal
        raise HubRefusal(
            ReasonName.SERVER_START_FAILED,
            f"The Hub server did not start: see {paths.server_log_path}",
            path=str(paths.server_log_path),
        )
    try:
        connection = await connect_unix(paths.socket_path, timeout=start_timeout_s)
    except Exception as exc:
        raise HubRefusal(
            ReasonName.SERVER_START_FAILED,
            f"The Hub server did not start: see {paths.server_log_path}",
            path=str(paths.server_log_path),
        ) from exc
    try:
        server_release, install = await _handshake(connection, release)
    except Exception:
        with contextlib.suppress(Exception):
            await connection.close()
        raise
    return HubClient(
        connection, install=install, release=server_release, server_pid=child.pid
    )


async def ensure_server(
    paths: HubPaths,
    *,
    release: str,
    server_command: collections.abc.Sequence[str] | None = None,
    start_timeout_s: float = 10.0,
) -> HubClient:
    """Connect to the live server, spawning or replacing it as needed."""
    command_base = (
        list(server_command)
        if server_command is not None
        else [sys.executable, "-m", "finecode_hub.server"]
    )
    existing = await _try_connect(paths, release)
    if existing is not None:
        if existing.release == release:
            return existing
        try:
            await existing.replace(release)
        except HubRefusal as exc:
            if exc.reason == ReasonName.OPERATION_RUNNING:
                concerns = exc.concerns
                await existing.close()
                raise ServerReleaseMismatch(
                    concerns.get("serverRelease", existing.release),
                    concerns.get("clientRelease", release),
                    concerns.get("operation"),
                    concerns.get("operationId"),
                ) from None
            await existing.close()
            raise
        await existing.close()
        await _wait_socket_gone(paths)
        return await _spawn_and_connect(paths, release, command_base, start_timeout_s)
    return await _spawn_and_connect(paths, release, command_base, start_timeout_s)
