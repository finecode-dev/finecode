"""Parse wire JSON into in-process values and serialize them back."""

from __future__ import annotations

import collections.abc
import typing

from finecode_jsonrpc import JsonObject, JsonValue

from . import model
from .api_types import (
    AnsweredCallResult,
    ApiVersion,
    CallParams,
    FinishedEvent,
    HandshakeParams,
    HandshakeResult,
    InstallRef,
    MadePathViewWire,
    OperationInfo,
    OperationScope,
    OperationState,
    OperationStatus,
    Outcome,
    OutcomeStatus,
    Overview,
    ProductView,
    ProgressEvent,
    ServiceViewWire,
    StartedCallResult,
    Target,
    WorkspaceViewWire,
    WrapperRefWire,
)
from .errors import Concerns, HubRefusal


class WireError(Exception):
    """A received message does not parse; the text names the field."""


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_object(value: object, field: str) -> JsonObject:
    if not isinstance(value, dict):
        raise WireError(f"Bad {field}: expected an object")
    return typing.cast(JsonObject, value)


def _require_str(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise WireError(f"Bad {field}: expected a string")
    return value


def _require_bool(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise WireError(f"Bad {field}: expected a boolean")
    return value


def _require_int(value: object, field: str) -> int:
    if not _is_int(value):
        raise WireError(f"Bad {field}: expected an integer")
    return typing.cast(int, value)


def _optional_str(value: object, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise WireError(f"Bad {field}: expected a string or null")
    return value


def _parse_api_version(value: object, field: str) -> model.ApiVersion:
    data = _require_object(value, field)
    major = data.get("major")
    minor = data.get("minor")
    if not _is_int(major):
        raise WireError(f"Bad {field}.major: expected an integer")
    if not _is_int(minor):
        raise WireError(f"Bad {field}.minor: expected an integer")
    return model.ApiVersion(
        major=typing.cast(int, major), minor=typing.cast(int, minor)
    )


def _api_version_to_wire(version: model.ApiVersion) -> ApiVersion:
    return {"major": version.major, "minor": version.minor}


def _parse_install_ref(value: object, field: str) -> model.InstallRef:
    data = _require_object(value, field)
    ident = data.get("id")
    prefix = data.get("prefix")
    command = data.get("command")
    socket = data.get("socket")
    if not isinstance(ident, str):
        raise WireError(f"Bad {field}.id: expected a string")
    if prefix is not None and not isinstance(prefix, str):
        raise WireError(f"Bad {field}.prefix: expected a string or null")
    if command is not None and not isinstance(command, str):
        raise WireError(f"Bad {field}.command: expected a string or null")
    if socket is not None and not isinstance(socket, str):
        raise WireError(f"Bad {field}.socket: expected a string or null")
    return model.InstallRef(
        id=ident,
        prefix=prefix,
        command=command,
        socket=socket,
    )


def _install_ref_to_wire(ref: model.InstallRef) -> InstallRef:
    return {
        "id": ref.id,
        "prefix": ref.prefix,
        "command": ref.command,
        "socket": ref.socket,
    }


def _parse_concerns(value: object, field: str) -> Concerns:
    data = _require_object(value, field)
    parsed = HubRefusal.from_wire(
        {"reason": "record-unreadable", "message": "m", "concerns": data}
    )
    if parsed is None:
        raise WireError(f"Bad {field}: expected a concerns object")
    return parsed.concerns


def _parse_target(value: object, field: str) -> model.Target:
    data = _require_object(value, field)
    if "product" not in data or "workspace" not in data:
        raise WireError(f"Bad {field}: expected product and workspace")
    product = data.get("product")
    workspace = data.get("workspace")
    if product is not None and not isinstance(product, str):
        raise WireError(f"Bad {field}.product: expected a string or null")
    if workspace is not None and not isinstance(workspace, str):
        raise WireError(f"Bad {field}.workspace: expected a string or null")
    return model.Target(
        product=product,
        workspace=workspace,
    )


def _target_to_wire(target: model.Target) -> Target:
    return {"product": target.product, "workspace": target.workspace}


def parse_handshake(data: JsonObject) -> model.Handshake:
    if not isinstance(data, dict):
        raise WireError("Bad handshake params: expected an object")
    if "apiVersion" not in data or "client" not in data or "clientRelease" not in data:
        raise WireError("Bad handshake params: missing a required key")
    api_version = _parse_api_version(data.get("apiVersion"), "apiVersion")
    client = _require_str(data.get("client"), "client")
    client_release = _require_str(data.get("clientRelease"), "clientRelease")
    return model.Handshake(
        api_version=api_version, client=client, client_release=client_release
    )


def parse_call_request(data: JsonObject) -> model.CallRequest:
    if not isinstance(data, dict):
        raise WireError("Bad call params: expected an object")
    if "operation" not in data or "target" not in data:
        raise WireError("Bad call params: missing a required key")
    operation = _require_str(data.get("operation"), "operation")
    target_raw = data.get("target")
    if not isinstance(target_raw, dict):
        raise WireError("Bad call params: target is not an object")
    params_raw = data.get("params", {})
    if not isinstance(params_raw, dict):
        raise WireError("Bad call params: params is not an object")
    subscribe_raw = data.get("subscribe", False)
    if not isinstance(subscribe_raw, bool):
        raise WireError("Bad call params: subscribe is not a boolean")
    return model.CallRequest(
        operation=operation,
        target=typing.cast(JsonObject, dict(target_raw)),
        params=typing.cast(JsonObject, dict(params_raw)),
        subscribe=subscribe_raw,
    )


def parse_operation_ref(data: JsonObject) -> str:
    if not isinstance(data, dict):
        raise WireError("Bad subscribe params: expected an object")
    if "operationId" not in data:
        raise WireError("Bad subscribe params: missing operationId")
    return _require_str(data.get("operationId"), "operationId")


def parse_replace(data: JsonObject) -> str:
    if not isinstance(data, dict):
        raise WireError("Bad replace params: expected an object")
    if "release" not in data:
        raise WireError("Bad replace params: missing release")
    return _require_str(data.get("release"), "release")


def parse_handshake_reply(data: JsonObject) -> model.HandshakeReply:
    if not isinstance(data, dict):
        raise WireError("Bad handshake result: expected an object")
    if "apiVersion" not in data or "release" not in data or "install" not in data:
        raise WireError("Bad handshake result: missing a required key")
    api_version = _parse_api_version(data.get("apiVersion"), "apiVersion")
    release = _require_str(data.get("release"), "release")
    install = _parse_install_ref(data.get("install"), "install")
    return model.HandshakeReply(
        api_version=api_version, release=release, install=install
    )


def parse_call_result(data: JsonObject) -> model.CallResult:
    if not isinstance(data, dict):
        raise WireError("Bad call result: expected an object")
    kind = data.get("kind")
    if kind == "started":
        if "operationId" not in data:
            raise WireError("Bad call result: missing operationId")
        return model.Started(
            operation_id=_require_str(data.get("operationId"), "operationId")
        )
    if kind == "answered":
        if "result" not in data:
            raise WireError("Bad call result: missing result")
        result = data.get("result")
        if not isinstance(result, dict):
            raise WireError("Bad call result: result is not an object")
        return model.Answered(result=typing.cast(JsonObject, result))
    raise WireError("Bad call result: unknown kind")


def _parse_scope(value: object, field: str) -> OperationScope:
    if not isinstance(value, str):
        raise WireError(f"Bad {field}: expected a string")
    try:
        return OperationScope(value)
    except ValueError:
        raise WireError(f"Bad {field}: unknown scope") from None


def _parse_operation_status(value: object, field: str) -> OperationStatus:
    if not isinstance(value, str):
        raise WireError(f"Bad {field}: expected a string")
    try:
        return OperationStatus(value)
    except ValueError:
        raise WireError(f"Bad {field}: unknown status") from None


def _parse_outcome_status(value: object, field: str) -> OutcomeStatus:
    if not isinstance(value, str):
        raise WireError(f"Bad {field}: expected a string")
    try:
        return OutcomeStatus(value)
    except ValueError:
        raise WireError(f"Bad {field}: unknown status") from None


def parse_progress_event(data: JsonObject) -> model.ProgressEvent:
    if not isinstance(data, dict):
        raise WireError("Bad progress event: expected an object")
    for key in ("operationId", "seq", "message", "data"):
        if key not in data:
            raise WireError(f"Bad progress event: missing {key}")
    operation_id = _require_str(data.get("operationId"), "operationId")
    seq = _require_int(data.get("seq"), "seq")
    message = _require_str(data.get("message"), "message")
    raw_data = data.get("data")
    if raw_data is not None and not isinstance(raw_data, dict):
        raise WireError("Bad progress event: data is not an object or null")
    return model.ProgressEvent(
        operation_id=operation_id,
        seq=seq,
        message=message,
        data=typing.cast(JsonObject | None, raw_data),
    )


def _parse_outcome(data: object, field: str) -> model.Outcome:
    item = _require_object(data, field)
    for key in (
        "operationId",
        "operation",
        "target",
        "status",
        "reason",
        "concerns",
        "result",
        "startedAt",
        "endedAt",
    ):
        if key not in item:
            raise WireError(f"Bad {field}: missing {key}")
    operation_id = _require_str(item.get("operationId"), f"{field}.operationId")
    operation = _require_str(item.get("operation"), f"{field}.operation")
    target = _parse_target(item.get("target"), f"{field}.target")
    status = _parse_outcome_status(item.get("status"), f"{field}.status")
    reason = _optional_str(item.get("reason"), f"{field}.reason")
    concerns = _parse_concerns(item.get("concerns"), f"{field}.concerns")
    result_raw = item.get("result")
    if result_raw is not None and not isinstance(result_raw, dict):
        raise WireError(f"Bad {field}.result: expected an object or null")
    started_at = _require_str(item.get("startedAt"), f"{field}.startedAt")
    ended_at = _require_str(item.get("endedAt"), f"{field}.endedAt")
    return model.Outcome(
        operation_id=operation_id,
        operation=operation,
        target=target,
        status=status,
        reason=reason,
        concerns=concerns,
        result=typing.cast(JsonObject | None, result_raw),
        started_at=started_at,
        ended_at=ended_at,
    )


def parse_operation_state(data: JsonObject) -> model.OperationState:
    if not isinstance(data, dict):
        raise WireError("Bad operation state: expected an object")
    for key in (
        "operationId",
        "operation",
        "target",
        "install",
        "release",
        "status",
        "startedAt",
        "lastProgress",
        "interruptedReason",
    ):
        if key not in data:
            raise WireError(f"Bad operation state: missing {key}")
    operation_id = _require_str(data.get("operationId"), "operationId")
    operation = _require_str(data.get("operation"), "operation")
    target = _parse_target(data.get("target"), "target")
    install = _require_str(data.get("install"), "install")
    release = _require_str(data.get("release"), "release")
    status = _parse_operation_status(data.get("status"), "status")
    started_at = _require_str(data.get("startedAt"), "startedAt")
    raw_progress = data.get("lastProgress")
    last_progress: model.ProgressEvent | None = None
    if raw_progress is not None:
        if not isinstance(raw_progress, dict):
            raise WireError("Bad operation state: lastProgress is not an object")
        last_progress = parse_progress_event(typing.cast(JsonObject, raw_progress))
    interrupted_reason = _optional_str(
        data.get("interruptedReason"), "interruptedReason"
    )
    return model.OperationState(
        operation_id=operation_id,
        operation=operation,
        target=target,
        install=install,
        release=release,
        status=status,
        started_at=started_at,
        last_progress=last_progress,
        interrupted_reason=interrupted_reason,
    )


def parse_finished_event(data: JsonObject) -> model.FinishedEvent:
    if not isinstance(data, dict):
        raise WireError("Bad finished event: expected an object")
    if "operationId" not in data or "outcome" not in data:
        raise WireError("Bad finished event: missing a required key")
    operation_id = _require_str(data.get("operationId"), "operationId")
    outcome = _parse_outcome(data.get("outcome"), "outcome")
    return model.FinishedEvent(operation_id=operation_id, outcome=outcome)


def parse_operation_list(data: JsonObject) -> tuple[model.OperationInfo, ...]:
    if not isinstance(data, dict):
        raise WireError("Bad operation list: expected an object")
    raw = data.get("operations")
    if not isinstance(raw, list):
        raise WireError("Bad operation list: operations is not a list")
    infos: list[model.OperationInfo] = []
    for entry in raw:
        try:
            if not isinstance(entry, dict):
                continue
            if "name" not in entry or "scope" not in entry:
                continue
            name = entry.get("name")
            if not isinstance(name, str):
                continue
            scope = _parse_scope(entry.get("scope"), "scope")
        except WireError:
            continue
        infos.append(model.OperationInfo(name=name, scope=scope))
    return tuple(infos)


def _parse_product_view(data: object) -> model.ProductView:
    item = _require_object(data, "product")
    if "name" not in item or "owner" not in item or "ownedHere" not in item:
        raise WireError("Bad product: missing a required key")
    name = _require_str(item.get("name"), "product.name")
    owner = _parse_install_ref(item.get("owner"), "product.owner")
    owned_here = item.get("ownedHere")
    if not isinstance(owned_here, bool):
        raise WireError("Bad product: ownedHere is not a boolean")
    supported: str | None = None
    if "supportedHubVersions" in item:
        supported_raw = item.get("supportedHubVersions")
        if supported_raw is not None and not isinstance(supported_raw, str):
            raise WireError("Bad product: supportedHubVersions is not a string")
        supported = supported_raw
    otel_on = False
    if "otelOn" in item:
        otel_raw = item.get("otelOn")
        if not isinstance(otel_raw, bool):
            raise WireError("Bad product: otelOn is not a boolean")
        otel_on = otel_raw
    return model.ProductView(
        name=name,
        owner=owner,
        owned_here=owned_here,
        supported_hub_versions=supported,
        otel_on=otel_on,
    )


def _parse_wrapper_ref(entry: object) -> model.WrapperRef | None:
    if (
        isinstance(entry, dict)
        and isinstance(entry.get("product"), str)
        and isinstance(entry.get("path"), str)
    ):
        return model.WrapperRef(product=entry["product"], path=entry["path"])
    return None


def _parse_made_path_view(entry: object) -> model.MadePathView | None:
    if isinstance(entry, dict) and all(
        isinstance(entry.get(k), str)
        for k in ("path", "product", "workspace", "operationId", "phase")
    ):
        return model.MadePathView(
            path=typing.cast(str, entry.get("path")),
            product=typing.cast(str, entry.get("product")),
            workspace=typing.cast(str, entry.get("workspace")),
            operation_id=typing.cast(str, entry.get("operationId")),
            phase=typing.cast(str, entry.get("phase")),
        )
    return None


def parse_overview(data: JsonObject) -> model.Overview:
    if not isinstance(data, dict):
        raise WireError("Bad status result: expected an object")
    for key in (
        "install",
        "release",
        "apiVersion",
        "products",
        "operations",
        "outcomes",
        "recordProblems",
    ):
        if key not in data:
            raise WireError(f"Bad status result: missing {key}")
    install = _parse_install_ref(data.get("install"), "install")
    release = _require_str(data.get("release"), "release")
    api_version = _parse_api_version(data.get("apiVersion"), "apiVersion")
    raw_products = data.get("products")
    raw_operations = data.get("operations")
    raw_outcomes = data.get("outcomes")
    raw_problems = data.get("recordProblems")
    if not isinstance(raw_products, list):
        raise WireError("Bad status result: products is not a list")
    if not isinstance(raw_operations, list):
        raise WireError("Bad status result: operations is not a list")
    if not isinstance(raw_outcomes, list):
        raise WireError("Bad status result: outcomes is not a list")
    if not isinstance(raw_problems, list):
        raise WireError("Bad status result: recordProblems is not a list")
    products: list[model.ProductView] = []
    for entry in raw_products:
        try:
            products.append(_parse_product_view(entry))
        except WireError:
            continue
    operations: list[model.OperationState] = []
    for entry in raw_operations:
        try:
            if not isinstance(entry, dict):
                continue
            operations.append(parse_operation_state(typing.cast(JsonObject, entry)))
        except WireError:
            continue
    outcomes: list[model.Outcome] = []
    for entry in raw_outcomes:
        try:
            outcomes.append(_parse_outcome(entry, "outcome"))
        except WireError:
            continue
    problems: list[HubRefusal] = []
    for entry in raw_problems:
        refusal = HubRefusal.from_wire(typing.cast(JsonValue, entry))
        if refusal is None:
            continue
        problems.append(refusal)
    workspaces: list[model.WorkspaceView] = []
    raw_workspaces = data.get("workspaces")
    if isinstance(raw_workspaces, list):
        for entry in raw_workspaces:
            try:
                workspaces.append(_parse_workspace_view(entry))
            except WireError:
                continue
    wrappers: list[model.WrapperRef] = []
    raw_wrappers = data.get("unregisteredWrappers")
    if isinstance(raw_wrappers, list):
        wrappers.extend(
            parsed
            for entry in raw_wrappers
            if (parsed := _parse_wrapper_ref(entry)) is not None
        )
    made_paths: list[model.MadePathView] = []
    raw_made = data.get("madePaths")
    if isinstance(raw_made, list):
        made_paths.extend(
            parsed
            for entry in raw_made
            if (parsed := _parse_made_path_view(entry)) is not None
        )
    services: list[model.ServiceView] = []
    raw_services = data.get("services")
    if isinstance(raw_services, list):
        for entry in raw_services:
            try:
                services.append(_parse_service_view(entry))
            except WireError:
                continue
    return model.Overview(
        install=install,
        release=release,
        api_version=api_version,
        products=tuple(products),
        operations=tuple(operations),
        outcomes=tuple(outcomes),
        record_problems=tuple(problems),
        workspaces=tuple(workspaces),
        unregistered_wrappers=tuple(wrappers),
        made_paths=tuple(made_paths),
        services=tuple(services),
    )


def _parse_workspace_view(entry: object) -> model.WorkspaceView:
    if not isinstance(entry, dict):
        raise WireError("Bad workspace view: expected an object")
    foreign_raw = entry.get("foreign")
    if not isinstance(foreign_raw, list) or any(
        not isinstance(item, str) for item in foreign_raw
    ):
        raise WireError("Bad workspace view: foreign is not a list of strings")
    container = entry.get("container")
    image_id = entry.get("imageId")
    repo_digest = entry.get("repoDigest")
    prepared = entry.get("preparedUnderDefinition")
    disagrees = entry.get("recordDisagrees")
    for value in (container, image_id, repo_digest, prepared):
        if value is not None and not isinstance(value, str):
            raise WireError("Bad workspace view: optional field is not a string")
    if not isinstance(disagrees, bool):
        raise WireError("Bad workspace view: recordDisagrees is not a boolean")
    migration_raw = entry.get("remoteMigration", [])
    if not isinstance(migration_raw, list):
        raise WireError("Bad workspace view: remoteMigration is not a list")
    migration: list[model.CloneMigrationView] = []
    for item in migration_raw:
        if not isinstance(item, dict):
            raise WireError(
                "Bad workspace view: remoteMigration entry is not an object"
            )
        optional: dict[str, str | None] = {}
        for key in ("reason", "cause", "boundaryState", "container", "path"):
            value = item.get(key)
            if value is not None and not isinstance(value, str):
                raise WireError(
                    f"Bad workspace view: remoteMigration {key} is not a string"
                )
            optional[key] = value
        migration.append(
            model.CloneMigrationView(
                repository=_require_str(item.get("repository"), "repository"),
                state=_require_str(item.get("state"), "state"),
                reason=optional["reason"],
                cause=optional["cause"],
                boundary_state=optional["boundaryState"],
                container=optional["container"],
                path=optional["path"],
            )
        )
    return model.WorkspaceView(
        product=_require_str(entry.get("product"), "product"),
        workspace=_require_str(entry.get("workspace"), "workspace"),
        phase=_require_str(entry.get("phase"), "phase"),
        boundary_state=_require_str(entry.get("boundaryState"), "boundaryState"),
        container=container,
        foreign=tuple(foreign_raw),
        record_disagrees=disagrees,
        image_id=image_id,
        repo_digest=repo_digest,
        prepared_under_definition=prepared,
        remote_migration=tuple(migration),
    )


def _parse_service_view(entry: object) -> model.ServiceView:
    if not isinstance(entry, dict):
        raise WireError("Bad service view: expected an object")
    container = entry.get("container")
    if container is not None and not isinstance(container, str):
        raise WireError("Bad service view: container is not a string")
    url = entry.get("url")
    if url is not None and not isinstance(url, str):
        raise WireError("Bad service view: url is not a string")
    return model.ServiceView(
        product=_require_str(entry.get("product"), "product"),
        service=_require_str(entry.get("service"), "service"),
        state=_require_str(entry.get("state"), "state"),
        container=container,
        url=url,
    )


def handshake_to_wire(value: model.Handshake) -> HandshakeParams:
    return {
        "apiVersion": _api_version_to_wire(value.api_version),
        "client": value.client,
        "clientRelease": value.client_release,
    }


def handshake_reply_to_wire(value: model.HandshakeReply) -> HandshakeResult:
    return {
        "apiVersion": _api_version_to_wire(value.api_version),
        "release": value.release,
        "install": _install_ref_to_wire(value.install),
    }


def call_request_to_wire(value: model.CallRequest) -> CallParams:
    return {
        "operation": value.operation,
        # The target stays unchecked JSON until the server looks up the operation;
        # the server refuses a mistyped one with invalid-target.
        "target": typing.cast(Target, value.target),
        "params": value.params,
        "subscribe": value.subscribe,
    }


def call_result_to_wire(
    value: model.CallResult,
) -> StartedCallResult | AnsweredCallResult:
    if isinstance(value, model.Started):
        return {"kind": "started", "operationId": value.operation_id}
    return {"kind": "answered", "result": value.result}


def operation_info_to_wire(value: model.OperationInfo) -> OperationInfo:
    return {"name": value.name, "scope": value.scope}


def progress_event_to_wire(value: model.ProgressEvent) -> ProgressEvent:
    return {
        "operationId": value.operation_id,
        "seq": value.seq,
        "message": value.message,
        "data": value.data,
    }


def operation_state_to_wire(value: model.OperationState) -> OperationState:
    last: ProgressEvent | None = None
    if value.last_progress is not None:
        last = progress_event_to_wire(value.last_progress)
    return {
        "operationId": value.operation_id,
        "operation": value.operation,
        "target": _target_to_wire(value.target),
        "install": value.install,
        "release": value.release,
        "status": value.status,
        "startedAt": value.started_at,
        "lastProgress": last,
        "interruptedReason": value.interrupted_reason,
    }


def outcome_to_wire(value: model.Outcome) -> Outcome:
    return {
        "operationId": value.operation_id,
        "operation": value.operation,
        "target": _target_to_wire(value.target),
        "status": value.status,
        "reason": value.reason,
        "concerns": value.concerns,
        "result": value.result,
        "startedAt": value.started_at,
        "endedAt": value.ended_at,
    }


def finished_event_to_wire(value: model.FinishedEvent) -> FinishedEvent:
    return {
        "operationId": value.operation_id,
        "outcome": outcome_to_wire(value.outcome),
    }


def overview_to_wire(value: model.Overview) -> Overview:
    products: list[ProductView] = []
    for entry in value.products:
        view: ProductView = {
            "name": entry.name,
            "owner": _install_ref_to_wire(entry.owner),
            "ownedHere": entry.owned_here,
            "otelOn": entry.otel_on,
        }
        if entry.owned_here:
            view["supportedHubVersions"] = entry.supported_hub_versions
        products.append(view)
    workspace_views: list[WorkspaceViewWire] = []
    for item in value.workspaces:
        workspace_view: WorkspaceViewWire = {
            "product": item.product,
            "workspace": item.workspace,
            "phase": item.phase,
            "boundaryState": item.boundary_state,
            "container": item.container,
            "foreign": list(item.foreign),
            "recordDisagrees": item.record_disagrees,
            "imageId": item.image_id,
            "repoDigest": item.repo_digest,
            "preparedUnderDefinition": item.prepared_under_definition,
        }
        if item.remote_migration:
            workspace_view["remoteMigration"] = [
                {
                    "repository": migration.repository,
                    "state": migration.state,
                    "reason": migration.reason,
                    "cause": migration.cause,
                    "boundaryState": migration.boundary_state,
                    "container": migration.container,
                    "path": migration.path,
                }
                for migration in item.remote_migration
            ]
        workspace_views.append(workspace_view)
    wrapper_views: list[WrapperRefWire] = [
        {"product": item.product, "path": item.path}
        for item in value.unregistered_wrappers
    ]
    made_views: list[MadePathViewWire] = [
        {
            "path": item.path,
            "product": item.product,
            "workspace": item.workspace,
            "operationId": item.operation_id,
            "phase": item.phase,
        }
        for item in value.made_paths
    ]
    service_views: list[ServiceViewWire] = []
    for item in value.services:
        service_view: ServiceViewWire = {
            "product": item.product,
            "service": item.service,
            "state": item.state,
            "container": item.container,
        }
        if item.url is not None:
            service_view["url"] = item.url
        service_views.append(service_view)
    return {
        "install": _install_ref_to_wire(value.install),
        "release": value.release,
        "apiVersion": _api_version_to_wire(value.api_version),
        "products": products,
        "operations": [operation_state_to_wire(item) for item in value.operations],
        "outcomes": [outcome_to_wire(item) for item in value.outcomes],
        "recordProblems": [item.to_wire() for item in value.record_problems],
        "workspaces": workspace_views,
        "unregisteredWrappers": wrapper_views,
        "madePaths": made_views,
        "services": service_views,
    }


def as_json(message: collections.abc.Mapping[str, object]) -> JsonObject:
    """Hand a wire TypedDict to `finecode_jsonrpc` as a JSON object."""
    return typing.cast(JsonObject, message)
