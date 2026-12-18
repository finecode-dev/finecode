"""The product operations served by the Hub."""

from __future__ import annotations

import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict

import psutil  # type: ignore[import-untyped]
from finecode_jsonrpc import JsonObject
from packaging.specifiers import InvalidSpecifier, SpecifierSet

from finecode_hub import model, wire
from finecode_hub.api_types import OperationScope, OperationStatus
from finecode_hub.boundaries.engine import (
    ContainerEngine,
    EngineAbsent,
    EngineUnavailable,
)
from finecode_hub.boundaries.observe import BoundaryState, observe, state_of
from finecode_hub.boundaries.records import WorkspaceRecord, list_workspace_records
from finecode_hub.boundaries.services import ProductServices, observe_services
from finecode_hub.boundaries.telemetry import delete_retired, retire_copy
from finecode_hub.engine import OperationContext, OperationSpec
from finecode_hub.errors import Concerns, HubRefusal, ReasonName
from finecode_hub.gitsafe.runner import HubGit
from finecode_hub.paths import HubPaths
from finecode_hub.products import api, pipeline, proposals
from finecode_hub.products.credential_refs import check_all
from finecode_hub.products.records import (
    CredentialRef,
    ProductData,
    delete_product_data,
    install_wire,
    read_product_data,
    write_product_data,
)
from finecode_hub.products.staging import (
    StagedPathRole,
    read_staging_list,
    remove_staging_list,
)
from finecode_hub.records import (
    ForeignEntry,
    IfServerDies,
    Operations,
    ProductEntry,
    Registry,
    StateLock,
    read_operations,
    read_registry,
    update_registry,
)


class SetOtelParamsJson(TypedDict):
    on: bool


class SetOtelResultJson(TypedDict):
    on: bool
    changed: bool


def _never_clear(_state: model.OperationState) -> bool:
    return False


def _now() -> str:
    """The server clock, UTC ISO-8601, for record timestamps."""
    return datetime.now(UTC).isoformat()


def _unknown_product(operation: str, product: str) -> HubRefusal:
    return HubRefusal(
        ReasonName.UNKNOWN_PRODUCT,
        f"Unknown product: {product}",
        operation=operation,
        product=product,
    )


def _not_owner(
    operation: str, product: str, registry: Registry, owner: str
) -> HubRefusal:
    return HubRefusal(
        ReasonName.NOT_OWNER,
        f"Product {product} is owned by another install",
        operation=operation,
        product=product,
        install=install_wire(registry, owner),
    )


def propose_registration_spec(
    paths: HubPaths, git: HubGit, home: Path
) -> OperationSpec:
    """The registration proposal query: shows, records nothing."""

    async def run(context: OperationContext, params: JsonObject) -> JsonObject:
        _ = context
        source, layout_root, credentials = api.parse_propose_registration(params)
        proposal = await proposals.propose_registration(
            paths, git, home, source, layout_root, credentials
        )
        return wire.as_json(api.proposal_to_json(proposal))

    return OperationSpec(
        name="propose_registration",
        scope=OperationScope.QUERY,
        time_bound_s=1800.0,
        if_server_dies=IfServerDies.DISCARDED,
        may_clear=_never_clear,
        requires_registered_product=False,
        exempt_from_ownership=True,
        allowed_outside_version_range=True,
        initial_workspace_exclusion=False,
        run=run,
    )


def register_product_spec(paths: HubPaths, git: HubGit) -> OperationSpec:
    """The registration product operation: place, record and own."""

    async def run(context: OperationContext, params: JsonObject) -> JsonObject:
        confirmed = api.parse_confirmed_registration(params)
        product = context.target.product
        assert product is not None
        outcome = await pipeline.run_registration(
            paths, git, product, confirmed, context=context
        )
        return wire.as_json(outcome)

    return OperationSpec(
        name="register_product",
        scope=OperationScope.PRODUCT,
        time_bound_s=1800.0,
        if_server_dies=IfServerDies.DISCARDED,
        may_clear=_never_clear,
        requires_registered_product=False,
        exempt_from_ownership=False,
        allowed_outside_version_range=False,
        initial_workspace_exclusion=False,
        run=run,
    )


def reconfirm_product_spec(paths: HubPaths, git: HubGit) -> OperationSpec:
    """The re-confirmation product operation: retry, place and merge."""

    async def run(context: OperationContext, params: JsonObject) -> JsonObject:
        product = context.target.product
        assert product is not None
        existing = read_product_data(paths, product)
        if existing is None:
            raise HubRefusal(
                ReasonName.UNKNOWN_PRODUCT,
                f"Unknown product: {product}",
                operation="reconfirm_product",
                product=product,
            )
        confirmed = api.parse_confirmed_registration(
            params, layout_root=os.fspath(existing.layout_root)
        )
        outcome = await pipeline.run_reconfirmation(
            paths, git, product, confirmed, context=context
        )
        return wire.as_json(outcome)

    return OperationSpec(
        name="reconfirm_product",
        scope=OperationScope.PRODUCT,
        time_bound_s=1800.0,
        if_server_dies=IfServerDies.DISCARDED,
        may_clear=_never_clear,
        requires_registered_product=True,
        exempt_from_ownership=False,
        allowed_outside_version_range=False,
        initial_workspace_exclusion=False,
        run=run,
    )


async def replace_credentials(
    paths: HubPaths, product: str, refs: tuple[CredentialRef, ...]
) -> None:
    """Validate and atomically replace one product's credential references."""
    existing = read_product_data(paths, product)
    if existing is None:
        raise _unknown_product("set_credentials", product)
    check_all(refs, forbidden_roots=[existing.layout_root])
    write_product_data(
        paths,
        product,
        ProductData(
            format=existing.format,
            product=existing.product,
            layout_root=existing.layout_root,
            source=existing.source,
            commit=existing.commit,
            definition_digest=existing.definition_digest,
            definition=existing.definition,
            credentials=tuple(refs),
            templates_host_dir=existing.templates_host_dir,
            stores=existing.stores,
            registered_at=existing.registered_at,
            updated_at=_now(),
        ),
    )


def set_credentials_spec(paths: HubPaths) -> OperationSpec:
    """The credential-edit product operation: validate and replace."""

    async def run(context: OperationContext, params: JsonObject) -> JsonObject:
        refs = api.parse_set_credentials(params)
        product = context.target.product
        assert product is not None
        await replace_credentials(paths, product, refs)
        return wire.as_json({})

    return OperationSpec(
        name="set_credentials",
        scope=OperationScope.PRODUCT,
        time_bound_s=60.0,
        if_server_dies=IfServerDies.DISCARDED,
        may_clear=_never_clear,
        requires_registered_product=True,
        exempt_from_ownership=False,
        allowed_outside_version_range=False,
        initial_workspace_exclusion=True,
        run=run,
    )


def record_supported_range_spec(paths: HubPaths) -> OperationSpec:
    """The range-record product operation: validate and write the registry."""

    async def run(context: OperationContext, params: JsonObject) -> JsonObject:
        specifier = api.parse_record_range(params)
        product = context.target.product
        assert product is not None
        try:
            _ = SpecifierSet(specifier)
        except InvalidSpecifier as exc:
            raise HubRefusal(
                ReasonName.INVALID_REQUEST,
                f"Supported Hub versions is not a specifier set: {specifier!r}",
                operation="record_supported_range",
                key="supportedHubVersions",
                range=specifier,
            ) from exc
        with StateLock(paths).hold():

            def _set(registry: Registry) -> None:
                entry = registry.products.get(product)
                if entry is None:
                    raise _unknown_product("record_supported_range", product)
                registry.products[product] = ProductEntry(
                    owner=entry.owner,
                    supported_hub_versions=specifier,
                    otel_on=entry.otel_on,
                    extra=entry.extra,
                )

            update_registry(paths.registry_path, _set)
        return wire.as_json({})

    return OperationSpec(
        name="record_supported_range",
        scope=OperationScope.PRODUCT,
        time_bound_s=60.0,
        if_server_dies=IfServerDies.DISCARDED,
        may_clear=_never_clear,
        requires_registered_product=True,
        exempt_from_ownership=False,
        allowed_outside_version_range=True,
        initial_workspace_exclusion=True,
        run=run,
    )


def set_otel_spec(paths: HubPaths) -> OperationSpec:
    """The otel setting product operation: writes the registry entry only."""

    async def run(context: OperationContext, params: JsonObject) -> JsonObject:
        raw_on = params.get("on") if isinstance(params, dict) else None
        if not isinstance(raw_on, bool):
            raise HubRefusal(
                ReasonName.INVALID_REQUEST,
                "The otel setting needs a boolean 'on'",
                operation="set_otel",
                key="on",
            )
        on = raw_on
        product = context.target.product
        assert product is not None
        with StateLock(paths).hold():

            def _set(registry: Registry) -> bool:
                entry = registry.products.get(product)
                if entry is None:
                    raise _unknown_product("set_otel", product)
                changed = entry.otel_on != on
                registry.products[product] = ProductEntry(
                    owner=entry.owner,
                    supported_hub_versions=entry.supported_hub_versions,
                    otel_on=on,
                    extra=entry.extra,
                )
                return changed

            changed = update_registry(paths.registry_path, _set)
        result: SetOtelResultJson = {"on": on, "changed": changed}
        return wire.as_json(result)

    return OperationSpec(
        name="set_otel",
        scope=OperationScope.PRODUCT,
        time_bound_s=60.0,
        if_server_dies=IfServerDies.DISCARDED,
        may_clear=_never_clear,
        requires_registered_product=True,
        exempt_from_ownership=False,
        allowed_outside_version_range=False,
        initial_workspace_exclusion=True,
        run=run,
    )


def move_ownership_spec(paths: HubPaths) -> OperationSpec:
    """The ownership-move product operation: the new install takes over."""

    async def run(context: OperationContext, params: JsonObject) -> JsonObject:
        _ = params
        product = context.target.product
        assert product is not None
        with StateLock(paths).hold():

            def _set(registry: Registry) -> None:
                entry = registry.products.get(product)
                if entry is None:
                    raise _unknown_product("move_ownership", product)
                registry.products[product] = ProductEntry(
                    owner=paths.install.id,
                    supported_hub_versions=entry.supported_hub_versions,
                    otel_on=entry.otel_on,
                    extra=entry.extra,
                )

            update_registry(paths.registry_path, _set)
        return wire.as_json({})

    return OperationSpec(
        name="move_ownership",
        scope=OperationScope.PRODUCT,
        time_bound_s=60.0,
        if_server_dies=IfServerDies.DISCARDED,
        may_clear=_never_clear,
        requires_registered_product=True,
        exempt_from_ownership=True,
        allowed_outside_version_range=False,
        initial_workspace_exclusion=True,
        run=run,
    )


def _process_alive(pid: int | None, started: float | None) -> bool:
    """Whether the recorded server process is still the running one."""
    if not isinstance(pid, int) or isinstance(pid, bool):
        return False
    if not isinstance(started, (int, float)) or isinstance(started, bool):
        return False
    try:
        return bool(psutil.Process(pid).create_time() == float(started))
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


def _unregister_blocker(
    registry: Registry, operations: Operations, product: str, self_id: str
) -> HubRefusal | None:
    """The entry refusing an unregistration, if any entry of it is not gone.

    A live entry refuses `operation-running`; an interrupted or foreign
    one refuses `operation-interrupted`, a foreign one naming the format
    its record carries. The operation's own entry never blocks it.
    """
    for entry in operations.entries:
        if entry.id == self_id:
            continue
        if entry.product != product:
            continue
        concerns: Concerns = {"product": product}
        concerns["install"] = install_wire(registry, entry.install or "")
        if entry.operation is not None:
            concerns["operation"] = entry.operation
        if entry.id is not None:
            concerns["operationId"] = entry.id
        if isinstance(entry, ForeignEntry):
            if "format" in entry.raw:
                concerns["format"] = entry.raw["format"]
            alive = _process_alive(entry.server_pid, entry.server_started)
            if alive:
                return HubRefusal(
                    ReasonName.OPERATION_RUNNING,
                    f"Operation {entry.operation or 'unknown'} is already running",
                    **concerns,
                )
            return HubRefusal(
                ReasonName.OPERATION_INTERRUPTED,
                f"Operation {entry.operation or 'unknown'} was interrupted",
                **concerns,
            )
        alive = _process_alive(entry.server_pid, entry.server_started)
        if entry.status is OperationStatus.RUNNING and alive:
            return HubRefusal(
                ReasonName.OPERATION_RUNNING,
                f"Operation {entry.operation} is already running",
                **concerns,
            )
        if (
            entry.status is OperationStatus.INTERRUPTED
            or entry.if_server_dies is IfServerDies.INTERRUPTED
        ):
            return HubRefusal(
                ReasonName.OPERATION_INTERRUPTED,
                f"Operation {entry.operation} was interrupted",
                **concerns,
            )
    return None


def _deletable_dir(path: Path) -> bool:
    """A real directory the Hub may remove: present, owned here, no symlink."""
    try:
        if os.path.islink(path) or not os.path.isdir(path):
            return False
    except OSError:
        return False
    return True


def unregister_product_spec(
    paths: HubPaths,
    engine: ContainerEngine,
    services: ProductServices | None = None,
) -> OperationSpec:
    """The unregistration product operation: refuse, commit, then delete."""

    async def run(context: OperationContext, params: JsonObject) -> JsonObject:
        _ = params
        product = context.target.product
        assert product is not None
        product_data = read_product_data(paths, product)
        if product_data is not None:
            blockers: list[str] = []
            unobservable = False
            for item in list_workspace_records(paths):
                if not isinstance(item, WorkspaceRecord):
                    continue
                if item.product != product or item.container is None:
                    continue
                observation = await observe(
                    engine, paths, item, product_data.layout_root
                )
                if observation.own_state is BoundaryState.UNOBSERVABLE:
                    unobservable = True
                    blockers.append(item.workspace)
                elif observation.own_state in (
                    BoundaryState.RUNNING,
                    BoundaryState.PARTLY_STOPPED,
                ):
                    blockers.append(item.workspace)
            if blockers:
                commands = "; ".join(
                    f"finecode-hub stop {product} {workspace}" for workspace in blockers
                )
                if unobservable:
                    raise HubRefusal(
                        ReasonName.ENGINE_UNOBSERVABLE,
                        f"Boundary state is unobservable; stop each running boundary first: {commands}",
                        product=product,
                        workspaces=blockers,
                    )
                raise HubRefusal(
                    ReasonName.BOUNDARY_NOT_STOPPED,
                    f"Boundaries are still running; stop each first: {commands}",
                    product=product,
                    workspaces=blockers,
                )
        engine_listed = False
        try:
            containers = await engine.list_containers()
        except EngineAbsent:
            containers = ()
        except EngineUnavailable as exc:
            raise HubRefusal(
                ReasonName.ENGINE_UNOBSERVABLE,
                f"Engine is unobservable: {exc.cause}",
                product=product,
            ) from exc
        else:
            engine_listed = True
            services_obs = observe_services(containers, product)
            running_services = [
                item
                for item in services_obs.services
                if state_of(item.container.status)
                in (BoundaryState.RUNNING, BoundaryState.PARTLY_STOPPED)
            ]
            if running_services:
                detail = "; ".join(
                    f"{item.service} ({item.container.id}): "
                    f"finecode-hub services stop {product} --service {item.service}"
                    for item in running_services
                )
                first = running_services[0]
                raise HubRefusal(
                    ReasonName.SERVICE_RUNNING,
                    f"Services are still running; stop each first: {detail}",
                    product=product,
                    services=[
                        item.service for item in running_services if item.service
                    ],
                    container=first.container.id,
                )
            running_forwarder_workspaces = sorted(
                {
                    workspace
                    for workspace, container in services_obs.forwarders
                    if state_of(container.status)
                    in (BoundaryState.RUNNING, BoundaryState.PARTLY_STOPPED)
                }
            )
            if running_forwarder_workspaces:
                commands = "; ".join(
                    f"finecode-hub stop {product} {workspace}"
                    for workspace in running_forwarder_workspaces
                )
                raise HubRefusal(
                    ReasonName.BOUNDARY_NOT_STOPPED,
                    f"Forwarders are still running; stop each first: {commands}",
                    product=product,
                    workspaces=running_forwarder_workspaces,
                )
        stack_removed: tuple[str, ...] = ()
        if engine_listed:
            stack_services = (
                services if services is not None else ProductServices(paths, engine)
            )
            stack_removed = await stack_services.remove_stopped_otel_stack(product)
        retired_copy: Path | None = None
        with StateLock(paths).hold():
            registry = read_registry(paths.registry_path)
            owned = registry.products.get(product)
            if owned is None:
                raise _unknown_product("unregister_product", product)
            if owned.owner != paths.install.id:
                raise _not_owner("unregister_product", product, registry, owned.owner)
            operations = read_operations(paths.operations_path)
            blocker = _unregister_blocker(
                registry, operations, product, context.operation_id
            )
            if blocker is not None:
                raise blocker
            staged = read_staging_list(paths, product)
            staged_dirs = [
                item.path
                for item in (staged.paths if staged is not None else ())
                if item.role is StagedPathRole.STAGED_STORE
                and _deletable_dir(item.path)
            ]
            record_gone = read_product_data(paths, product) is not None
            staging_gone = staged is not None
            repositories = paths.repositories_dir / product
            repositories_gone = _deletable_dir(repositories)

            def _pop(registry: Registry) -> None:
                del registry.products[product]

            update_registry(paths.registry_path, _pop)
            retired_copy = retire_copy(paths, product, context.operation_id)
        removed: list[str] = ["otel-stack"] if stack_removed else []
        if record_gone:
            delete_product_data(paths, product)
            removed.append("product-record")
        if staging_gone:
            remove_staging_list(paths, product)
            removed.append("staging-list")
        for directory in staged_dirs:
            shutil.rmtree(directory)
        if repositories_gone:
            shutil.rmtree(repositories)
            removed.append("repositories")
        if retired_copy is not None and delete_retired(retired_copy):
            removed.append("telemetry-copy")
        return wire.as_json(api.unregister_result_to_json(removed))

    return OperationSpec(
        name="unregister_product",
        scope=OperationScope.PRODUCT,
        time_bound_s=120.0,
        if_server_dies=IfServerDies.DISCARDED,
        may_clear=_never_clear,
        requires_registered_product=True,
        exempt_from_ownership=False,
        allowed_outside_version_range=True,
        initial_workspace_exclusion=True,
        run=run,
    )


def propose_layout_spec(paths: HubPaths) -> OperationSpec:
    """The layout proposal query: lists wrappers without a record."""

    async def run(context: OperationContext, params: JsonObject) -> JsonObject:
        _ = context
        layout_root, product = api.parse_propose_layout(params)
        proposal = await proposals.propose_layout(paths, layout_root, product)
        return wire.as_json(api.layout_proposal_to_json(proposal))

    return OperationSpec(
        name="propose_layout",
        scope=OperationScope.QUERY,
        time_bound_s=1800.0,
        if_server_dies=IfServerDies.DISCARDED,
        may_clear=_never_clear,
        requires_registered_product=False,
        exempt_from_ownership=True,
        allowed_outside_version_range=True,
        initial_workspace_exclusion=False,
        run=run,
    )
