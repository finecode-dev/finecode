"""Product services: FalkorDB per product and a forwarder per workspace."""

from __future__ import annotations

import asyncio
import contextlib
import enum
import os
import typing
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, TypedDict

from finecode_jsonrpc import JsonObject

from finecode_hub.api_types import OperationScope
from finecode_hub.engine import OperationContext, OperationSpec
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.paths import HubPaths
from finecode_hub.products.records import read_product_data
from finecode_hub.records import IfServerDies, read_registry, write_record_atomic

from .engine import (
    ContainerEngine,
    ContainerInfo,
    ContainerStatus,
    EngineAbsent,
    EngineCommandFailed,
    EngineUnavailable,
    label_of,
)
from .observe import BoundaryState, combine_states, observe, state_of
from .records import WorkspaceRecord, list_workspace_records
from .service_templates import (
    FORWARDER_IMAGE,
    FORWARDER_PRODUCT_LABEL,
    FORWARDER_TEMPLATE_LABEL,
    FORWARDER_TEMPLATE_VERSION,
    FORWARDER_WORKSPACE_LABEL,
    KNOWN_SERVICES,
    OTEL_STACK,
    SERVICE_LABEL,
    SERVICE_PRODUCT_LABEL,
    SERVICE_TEMPLATE_LABEL,
    GeneratedService,
    KnownService,
    ServiceTemplate,
    forwarder_definition,
    forwarder_project,
    service_config_files,
    service_definition,
    service_volume_names,
    services_network,
)

_FAILURES = (EngineUnavailable, EngineCommandFailed, HubRefusal, OSError)
SERVICES_STOP_GRACE_S = 30.0
FORWARDER_STOP_GRACE_S = 10.0


class ServiceOutcome(enum.StrEnum):
    ALREADY_RUNNING = "already-running"
    STARTED = "started"
    STOPPED = "stopped"
    NOT_RUNNING = "not-running"
    FAILED = "failed"


@dataclass(frozen=True)
class ServiceReport:
    service: str
    outcome: ServiceOutcome
    container: str | None
    state: BoundaryState
    detail: str | None


class ServiceReportJson(TypedDict):
    service: str
    outcome: ServiceOutcome
    container: str | None
    state: BoundaryState
    detail: str | None


def report_json(report: ServiceReport) -> ServiceReportJson:
    return {
        "service": report.service,
        "outcome": report.outcome,
        "container": report.container,
        "state": report.state,
        "detail": report.detail,
    }


@dataclass(frozen=True)
class ServiceContainer:
    service: str
    container: ContainerInfo


@dataclass(frozen=True)
class ServicesObservation:
    services: tuple[ServiceContainer, ...]
    forwarders: tuple[tuple[str, ContainerInfo], ...]


def observe_services(
    containers: tuple[ContainerInfo, ...], product: str
) -> ServicesObservation:
    services: list[ServiceContainer] = []
    forwarders: list[tuple[str, ContainerInfo]] = []
    for container in containers:
        if label_of(container, SERVICE_PRODUCT_LABEL) == product:
            name = label_of(container, SERVICE_LABEL) or ""
            services.append(ServiceContainer(service=name, container=container))
        if label_of(container, FORWARDER_PRODUCT_LABEL) == product:
            workspace = label_of(container, FORWARDER_WORKSPACE_LABEL) or ""
            forwarders.append((workspace, container))
    services.sort(key=lambda item: (item.service, item.container.id))
    forwarders.sort(key=lambda item: (item[0], item[1].id))
    return ServicesObservation(services=tuple(services), forwarders=tuple(forwarders))


@dataclass(frozen=True)
class WorkspaceServices:
    services: tuple[ServiceReport, ...]
    forwarder: ServiceReport


class ServicesParamsJson(TypedDict):
    services: NotRequired[list[str]]


class ServicesForwarderReportJson(TypedDict):
    workspace: str
    outcome: ServiceOutcome
    container: str | None
    state: BoundaryState
    detail: str | None


class ServicesResultJson(TypedDict):
    services: list[ServiceReportJson]
    forwarders: NotRequired[list[ServicesForwarderReportJson]]


def _failed(
    service: str, container: str | None, state: BoundaryState, detail: str
) -> ServiceReport:
    return ServiceReport(
        service=service,
        outcome=ServiceOutcome.FAILED,
        container=container,
        state=state,
        detail=detail,
    )


def _message(exc: Exception) -> str:
    text = str(exc).strip()
    return text or exc.__class__.__name__


def _write_generated(generated: GeneratedService) -> None:
    write_record_atomic(
        generated.project.file,
        typing.cast(JsonObject, generated.compose),
    )


async def remove_forwarder(engine: ContainerEngine, workspace_project: str) -> None:
    """Stop and remove the forwarder of a workspace project; never raises."""
    try:
        containers = await engine.list_containers()
    except _FAILURES:
        return
    project = forwarder_project(workspace_project)
    for container in containers:
        if container.project != project:
            continue
        if container.status is ContainerStatus.RUNNING:
            with contextlib.suppress(*_FAILURES):
                await engine.stop(container.id, FORWARDER_STOP_GRACE_S)
        with contextlib.suppress(*_FAILURES):
            await engine.remove(container.id)


class ProductServices:
    def __init__(self, paths: HubPaths, engine: ContainerEngine) -> None:
        self._paths = paths
        self._engine = engine
        self._locks: dict[str, asyncio.Lock] = {}

    def otel_on(self, product: str) -> bool:
        """Whether the product's otel setting is on; absent reads as off.

        Registry writes are atomic renames, so this read takes no lock.
        """
        entry = read_registry(self._paths.registry_path).products.get(product)
        return entry.otel_on if entry is not None else False

    def _lock_for(self, product: str) -> asyncio.Lock:
        lock = self._locks.get(product)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[product] = lock
        return lock

    async def _list(self) -> tuple[ContainerInfo, ...]:
        return await self._engine.list_containers()

    async def _state_after(self, container_id: str | None) -> BoundaryState:
        if container_id is None:
            return BoundaryState.NOT_STARTED
        try:
            containers = await self._list()
        except _FAILURES:
            return BoundaryState.UNOBSERVABLE
        found = next((c for c in containers if c.id == container_id), None)
        return state_of(found.status if found is not None else None)

    async def _ensure_network(self, product: str) -> None:
        await self._engine.ensure_network(
            services_network(product), {SERVICE_PRODUCT_LABEL: product}
        )

    def _ensure_telemetry_dir(self, product: str) -> None:
        path = self._paths.telemetry_dir(product)
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise HubRefusal(
                ReasonName.SERVICE_FAILED,
                f"telemetry copy path is not a directory: {path}",
                product=product,
                path=str(path),
            )
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)
            os.chmod(path, 0o755)

    @staticmethod
    def _write_config(source: Path, content: str) -> None:
        _ = source.write_text(content, encoding="utf-8")

    async def _create_service(
        self, product: str, template: ServiceTemplate
    ) -> tuple[str | None, Exception | None]:
        container_id: str | None = None
        try:
            if template.telemetry_mount:
                self._ensure_telemetry_dir(product)
            generated = service_definition(self._paths, product, template)
            _write_generated(generated)
            _ = await self._engine.pull(template.image)
            container_id = await self._engine.create(generated.project)
            for content, target in service_config_files(template):
                source = generated.project.directory / Path(target).name
                self._write_config(source, content)
                await self._engine.copy_in(container_id, source, target)
            await self._engine.start(container_id)
        except _FAILURES as exc:
            return container_id, exc
        return container_id, None

    async def _ensure_stack_match(
        self,
        product: str,
        template: ServiceTemplate,
        container: ContainerInfo,
        state: BoundaryState,
    ) -> ServiceReport:
        name = template.service.value
        outdated = (
            label_of(container, SERVICE_TEMPLATE_LABEL)
            != str(template.template_version)
            or container.status is ContainerStatus.CREATED
        )
        if not outdated and state is BoundaryState.RUNNING:
            return ServiceReport(
                name, ServiceOutcome.ALREADY_RUNNING, container.id, state, None
            )
        if not outdated and state is BoundaryState.STOPPED:
            try:
                await self._engine.start(container.id)
            except _FAILURES as exc:
                return _failed(
                    name,
                    container.id,
                    await self._state_after(container.id),
                    _message(exc),
                )
            return ServiceReport(
                name,
                ServiceOutcome.STARTED,
                container.id,
                await self._state_after(container.id),
                None,
            )
        try:
            if state is BoundaryState.RUNNING:
                await self._engine.stop(container.id, SERVICES_STOP_GRACE_S)
            await self._engine.remove(container.id)
        except _FAILURES as exc:
            return _failed(
                name,
                container.id,
                await self._state_after(container.id),
                _message(exc),
            )
        container_id, error = await self._create_service(product, template)
        if error is not None:
            return _failed(
                name,
                container_id,
                await self._state_after(container_id),
                _message(error),
            )
        return ServiceReport(
            name,
            ServiceOutcome.STARTED,
            container_id,
            await self._state_after(container_id),
            None,
        )

    async def _ensure_one_service(
        self, product: str, template: ServiceTemplate
    ) -> ServiceReport:
        name = template.service.value
        try:
            containers = await self._list()
        except _FAILURES as exc:
            return _failed(name, None, BoundaryState.UNOBSERVABLE, _message(exc))
        observation = observe_services(containers, product)
        matches = [
            item.container for item in observation.services if item.service == name
        ]
        if len(matches) > 1:
            ids = ", ".join(sorted(c.id for c in matches))
            state = combine_states([state_of(c.status) for c in matches])
            return _failed(
                name, matches[0].id, state, f"several containers labelled {name}: {ids}"
            )
        if len(matches) == 1:
            container = matches[0]
            state = state_of(container.status)
            if template.template_version is not None:
                return await self._ensure_stack_match(
                    product, template, container, state
                )
            if state is BoundaryState.RUNNING:
                return ServiceReport(
                    name, ServiceOutcome.ALREADY_RUNNING, container.id, state, None
                )
            if state is BoundaryState.PARTLY_STOPPED:
                return _failed(
                    name, container.id, state, f"service {name} is partly stopped"
                )
            if state is BoundaryState.STOPPED:
                try:
                    await self._engine.start(container.id)
                except _FAILURES as exc:
                    return _failed(
                        name,
                        container.id,
                        await self._state_after(container.id),
                        _message(exc),
                    )
                return ServiceReport(
                    name,
                    ServiceOutcome.STARTED,
                    container.id,
                    await self._state_after(container.id),
                    None,
                )
            return _failed(
                name, container.id, state, f"service {name} is {state.value}"
            )
        container_id, error = await self._create_service(product, template)
        if error is not None:
            return _failed(
                name,
                container_id,
                await self._state_after(container_id),
                _message(error),
            )
        return ServiceReport(
            name,
            ServiceOutcome.STARTED,
            container_id,
            await self._state_after(container_id),
            None,
        )

    async def _create_forwarder(
        self, product: str, workspace: str, workspace_project: str
    ) -> tuple[str | None, Exception | None, bool]:
        """Pull, create and start a forwarder; return (id, error, start_failed_of_existing)."""
        generated = forwarder_definition(
            self._paths, product, workspace, workspace_project
        )
        _write_generated(generated)
        _ = await self._engine.pull(FORWARDER_IMAGE)
        container_id = await self._engine.create(generated.project)
        try:
            await self._engine.start(container_id)
        except _FAILURES as exc:
            return container_id, exc, True
        return container_id, None, False

    async def _ensure_forwarder(
        self, product: str, workspace: str, workspace_project: str
    ) -> ServiceReport:
        name = "forwarder"
        try:
            containers = await self._list()
        except _FAILURES as exc:
            return _failed(name, None, BoundaryState.UNOBSERVABLE, _message(exc))
        observation = observe_services(containers, product)
        matches = [c for ws, c in observation.forwarders if ws == workspace]
        if len(matches) > 1:
            ids = ", ".join(sorted(c.id for c in matches))
            state = combine_states([state_of(c.status) for c in matches])
            return _failed(
                name, matches[0].id, state, f"several forwarders for {workspace}: {ids}"
            )
        retried = False
        if len(matches) == 1:
            existing = matches[0]
            state = state_of(existing.status)
            template_ok = label_of(existing, FORWARDER_TEMPLATE_LABEL) == str(
                FORWARDER_TEMPLATE_VERSION
            )
            if state is BoundaryState.RUNNING and template_ok:
                return ServiceReport(
                    name, ServiceOutcome.ALREADY_RUNNING, existing.id, state, None
                )
            if state is BoundaryState.RUNNING and not template_ok:
                try:
                    await self._engine.remove(existing.id)
                except _FAILURES as exc:
                    return _failed(
                        name,
                        existing.id,
                        await self._state_after(existing.id),
                        _message(exc),
                    )
                # fall through to create
            elif state is BoundaryState.STOPPED:
                try:
                    await self._engine.start(existing.id)
                    return ServiceReport(
                        name,
                        ServiceOutcome.STARTED,
                        existing.id,
                        await self._state_after(existing.id),
                        None,
                    )
                except _FAILURES:
                    # remove and recreate once
                    retried = True
                    with contextlib.suppress(*_FAILURES):
                        await self._engine.remove(existing.id)
                    (
                        container_id,
                        error,
                        _start_failed,
                    ) = await self._create_forwarder_safely(
                        product, workspace, workspace_project
                    )
                    if error is not None:
                        return _failed(
                            name,
                            container_id,
                            await self._state_after(container_id),
                            _message(error),
                        )
                    return ServiceReport(
                        name,
                        ServiceOutcome.STARTED,
                        container_id,
                        await self._state_after(container_id),
                        None,
                    )
            else:
                # partly stopped / unobservable: remove and recreate once
                retried = True
                with contextlib.suppress(*_FAILURES):
                    await self._engine.remove(existing.id)
        # absent, old template removed, or partly stopped removed: create
        container_id, error, start_failed = await self._create_forwarder_safely(
            product, workspace, workspace_project
        )
        if error is not None and start_failed and not retried:
            # a newly created forwarder whose start failed: remove and create once more
            if container_id is not None:
                with contextlib.suppress(*_FAILURES):
                    await self._engine.remove(container_id)
            container_id2, error2, _sf = await self._create_forwarder_safely(
                product, workspace, workspace_project
            )
            if error2 is not None:
                return _failed(
                    name,
                    container_id2,
                    await self._state_after(container_id2),
                    _message(error2),
                )
            return ServiceReport(
                name,
                ServiceOutcome.STARTED,
                container_id2,
                await self._state_after(container_id2),
                None,
            )
        if error is not None:
            return _failed(
                name,
                container_id,
                await self._state_after(container_id),
                _message(error),
            )
        return ServiceReport(
            name,
            ServiceOutcome.STARTED,
            container_id,
            await self._state_after(container_id),
            None,
        )

    async def _create_forwarder_safely(
        self, product: str, workspace: str, workspace_project: str
    ) -> tuple[str | None, Exception | None, bool]:
        try:
            return await self._create_forwarder(product, workspace, workspace_project)
        except _FAILURES as exc:
            return None, exc, False

    async def ensure_for_workspace(
        self, product: str, workspace: str, workspace_project: str
    ) -> WorkspaceServices:
        async with self._lock_for(product):
            reports: list[ServiceReport] = []
            network_error: Exception | None = None
            try:
                await self._ensure_network(product)
            except _FAILURES as exc:
                network_error = exc
            otel_on = self.otel_on(product)
            for template in KNOWN_SERVICES:
                if template.service in OTEL_STACK and not otel_on:
                    continue
                if network_error is not None:
                    reports.append(
                        _failed(
                            template.service.value,
                            None,
                            BoundaryState.UNOBSERVABLE,
                            _message(network_error),
                        )
                    )
                else:
                    reports.append(await self._ensure_one_service(product, template))
            forwarder = await self._ensure_forwarder(
                product, workspace, workspace_project
            )
            return WorkspaceServices(services=tuple(reports), forwarder=forwarder)

    async def stop_forwarder(
        self, product: str, workspace: str
    ) -> ServiceReport | None:
        async with self._lock_for(product):
            try:
                containers = await self._list()
            except _FAILURES as exc:
                return _failed(
                    "forwarder", None, BoundaryState.UNOBSERVABLE, _message(exc)
                )
            observation = observe_services(containers, product)
            matches = [c for ws, c in observation.forwarders if ws == workspace]
            if not matches:
                return None
            container = matches[0]
            state = state_of(container.status)
            if state is not BoundaryState.RUNNING:
                return ServiceReport(
                    "forwarder", ServiceOutcome.NOT_RUNNING, container.id, state, None
                )
            try:
                await self._engine.stop(container.id, FORWARDER_STOP_GRACE_S)
            except _FAILURES as exc:
                return _failed(
                    "forwarder",
                    container.id,
                    await self._state_after(container.id),
                    _message(exc),
                )
            after = await self._state_after(container.id)
            if after not in (BoundaryState.STOPPED, BoundaryState.NOT_STARTED):
                return _failed(
                    "forwarder",
                    container.id,
                    after,
                    f"forwarder is still {after.value}",
                )
            return ServiceReport(
                "forwarder", ServiceOutcome.STOPPED, container.id, after, None
            )

    async def refresh_forwarders(
        self, product: str, running: tuple[tuple[str, str], ...]
    ) -> tuple[tuple[str, ServiceReport], ...]:
        async with self._lock_for(product):
            reports: list[tuple[str, ServiceReport]] = []
            for workspace, workspace_project in running:
                report = await self._ensure_forwarder(
                    product, workspace, workspace_project
                )
                reports.append((workspace, report))
            return tuple(reports)

    async def start_services(
        self, product: str, names: tuple[KnownService, ...]
    ) -> tuple[ServiceReport, ...]:
        async with self._lock_for(product):
            try:
                await self._ensure_network(product)
            except _FAILURES as exc:
                return tuple(
                    _failed(n.value, None, BoundaryState.UNOBSERVABLE, _message(exc))
                    for n in names
                )
            by_value = {t.service: t for t in KNOWN_SERVICES}
            ensured = [
                await self._ensure_one_service(product, by_value[name])
                for name in names
            ]
            return tuple(ensured)

    async def stop_services(
        self, product: str, names: tuple[str, ...] | None
    ) -> tuple[ServiceReport, ...]:
        async with self._lock_for(product):
            containers = await self._list()
            observation = observe_services(containers, product)
            wanted = set(names) if names is not None else None
            reports: list[ServiceReport] = []
            seen: set[str] = set()
            for item in observation.services:
                if wanted is not None and item.service not in wanted:
                    continue
                seen.add(item.service)
                container = item.container
                state = state_of(container.status)
                if (
                    state is BoundaryState.RUNNING
                    or state is BoundaryState.PARTLY_STOPPED
                ):
                    try:
                        await self._engine.stop(container.id, SERVICES_STOP_GRACE_S)
                    except _FAILURES as exc:
                        reports.append(
                            _failed(
                                item.service,
                                container.id,
                                await self._state_after(container.id),
                                _message(exc),
                            )
                        )
                        continue
                    after = await self._state_after(container.id)
                    if (
                        after is BoundaryState.STOPPED
                        or after is BoundaryState.NOT_STARTED
                    ):
                        reports.append(
                            ServiceReport(
                                item.service,
                                ServiceOutcome.STOPPED,
                                container.id,
                                after,
                                None,
                            )
                        )
                    else:
                        reports.append(
                            _failed(
                                item.service,
                                container.id,
                                after,
                                f"service {item.service} is still {after.value}",
                            )
                        )
                else:
                    reports.append(
                        ServiceReport(
                            item.service,
                            ServiceOutcome.NOT_RUNNING,
                            container.id,
                            state,
                            None,
                        )
                    )
            if wanted is not None:
                reports.extend(
                    ServiceReport(
                        missing,
                        ServiceOutcome.NOT_RUNNING,
                        None,
                        BoundaryState.NOT_STARTED,
                        None,
                    )
                    for missing in sorted(wanted - seen)
                )
            return tuple(reports)

    async def remove_stopped_otel_stack(self, product: str) -> tuple[str, ...]:
        """Remove stopped otel-stack containers and their volumes."""
        async with self._lock_for(product):
            removed: list[str] = []
            current = "otel-stack"
            removed_services: set[str] = set()
            try:
                containers = await self._list()
                observation = observe_services(containers, product)
                stack_values = {service.value for service in OTEL_STACK}
                for item in observation.services:
                    if item.service not in stack_values:
                        continue
                    if state_of(item.container.status) in (
                        BoundaryState.RUNNING,
                        BoundaryState.PARTLY_STOPPED,
                    ):
                        continue
                    current = item.container.name
                    await self._engine.remove(item.container.id)
                    removed.append(item.container.name)
                    removed_services.add(item.service)
                for template in KNOWN_SERVICES:
                    if template.service not in OTEL_STACK:
                        continue
                    for volume in service_volume_names(product, template):
                        current = volume
                        await self._engine.remove_volume(volume)
                        if template.service.value in removed_services:
                            removed.append(volume)
            except EngineAbsent:
                return ()
            except _FAILURES as exc:
                raise HubRefusal(
                    ReasonName.SERVICE_FAILED,
                    f"removing the otel stack failed: {_message(exc)}",
                    product=product,
                    services=[current],
                ) from exc
            return tuple(removed)


def _product_of(context: OperationContext) -> str:
    product = context.target.product
    assert product is not None
    return product


def _names_param(params: JsonObject, product: str) -> tuple[str, ...] | None:
    raw = params.get("services")
    if raw is None:
        return None
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        return typing.cast(tuple[str, ...], tuple(raw))
    raise HubRefusal(
        ReasonName.INVALID_REQUEST,
        f"services must be a list of service names for {product}",
        product=product,
    )


def _failed_refusal(
    product: str, reports: tuple[ServiceReport, ...]
) -> HubRefusal | None:
    failed = [report for report in reports if report.outcome is ServiceOutcome.FAILED]
    if not failed:
        return None
    detail = "; ".join(
        f"{report.service} failed: {report.detail or report.state.value}"
        for report in failed
    )
    return HubRefusal(
        ReasonName.SERVICE_FAILED,
        detail,
        product=product,
        services=[report.service for report in failed],
    )


def services_specs(
    paths: HubPaths, engine: ContainerEngine, services: ProductServices
) -> list[OperationSpec]:
    """The start_services and stop_services product operations."""

    async def run_start(context: OperationContext, params: JsonObject) -> JsonObject:
        product = _product_of(context)
        names = _names_param(params, product)
        otel_on = services.otel_on(product)
        if names is None:
            selected = tuple(
                template.service
                for template in KNOWN_SERVICES
                if template.service not in OTEL_STACK or otel_on
            )
        else:
            known = {
                template.service.value: template.service for template in KNOWN_SERVICES
            }
            for name in names:
                if name not in known:
                    raise HubRefusal(
                        ReasonName.UNKNOWN_SERVICE,
                        f"Unknown service {name} for {product}",
                        product=product,
                        service=name,
                    )
            stack_names = [name for name in names if known[name] in OTEL_STACK]
            if stack_names and not otel_on:
                raise HubRefusal(
                    ReasonName.OTEL_OFF,
                    f"Otel is off for {product}; turn it on with: "
                    f"finecode-hub otel on {product}",
                    product=product,
                    services=stack_names,
                )
            selected = tuple(known[name] for name in names)
        reports = await services.start_services(product, selected)
        refusal = _failed_refusal(product, reports)
        if refusal is not None:
            raise refusal
        result: ServicesResultJson = {
            "services": [report_json(report) for report in reports]
        }
        if otel_on and KnownService.OTEL in selected:
            running: list[tuple[str, str]] = []
            data = read_product_data(paths, product)
            if data is not None:
                for item in list_workspace_records(paths):
                    if not isinstance(item, WorkspaceRecord):
                        continue
                    if item.product != product or item.container is None:
                        continue
                    observation = await observe(engine, paths, item, data.layout_root)
                    if observation.own_state is BoundaryState.RUNNING:
                        running.append((item.workspace, item.container.project))
            refreshed = await services.refresh_forwarders(
                product, tuple(sorted(running))
            )
            result["forwarders"] = [
                {
                    "workspace": workspace,
                    "outcome": report.outcome,
                    "container": report.container,
                    "state": report.state,
                    "detail": report.detail,
                }
                for workspace, report in sorted(refreshed, key=lambda pair: pair[0])
            ]
        return typing.cast(JsonObject, result)

    async def run_stop(context: OperationContext, params: JsonObject) -> JsonObject:
        product = _product_of(context)
        names = _names_param(params, product)
        try:
            _ = await engine.list_containers()
        except EngineUnavailable as exc:
            raise HubRefusal(
                ReasonName.ENGINE_UNOBSERVABLE,
                f"Engine is unobservable: {exc.cause}",
                product=product,
            ) from exc
        data = read_product_data(paths, product)
        stack_names = {service.value for service in OTEL_STACK}
        stop_stack_only = (
            bool(names)
            and all(name in stack_names for name in names)
            and not services.otel_on(product)
        )
        if data is not None and not stop_stack_only:
            blockers: list[str] = []
            for item in list_workspace_records(paths):
                if not isinstance(item, WorkspaceRecord):
                    continue
                if item.product != product or item.container is None:
                    continue
                observation = await observe(engine, paths, item, data.layout_root)
                if observation.own_state is BoundaryState.UNOBSERVABLE:
                    raise HubRefusal(
                        ReasonName.ENGINE_UNOBSERVABLE,
                        f"Boundary of {product}/{item.workspace} is unobservable",
                        product=product,
                        workspace=item.workspace,
                    )
                if observation.own_state in (
                    BoundaryState.RUNNING,
                    BoundaryState.PARTLY_STOPPED,
                ):
                    blockers.append(item.workspace)
            if blockers:
                commands = "; ".join(
                    f"finecode-hub stop {product} {workspace}" for workspace in blockers
                )
                raise HubRefusal(
                    ReasonName.BOUNDARY_NOT_STOPPED,
                    f"Boundaries are still running; stop each first: {commands}",
                    product=product,
                    workspaces=blockers,
                )
        reports = await services.stop_services(product, names)
        refusal = _failed_refusal(product, reports)
        if refusal is not None:
            raise refusal
        result: ServicesResultJson = {
            "services": [report_json(report) for report in reports]
        }
        return typing.cast(JsonObject, result)

    return [
        OperationSpec(
            name="start_services",
            scope=OperationScope.PRODUCT,
            time_bound_s=2400.0,
            if_server_dies=IfServerDies.DISCARDED,
            may_clear=lambda state: False,
            requires_registered_product=True,
            exempt_from_ownership=False,
            allowed_outside_version_range=False,
            initial_workspace_exclusion=True,
            run=run_start,
        ),
        OperationSpec(
            name="stop_services",
            scope=OperationScope.PRODUCT,
            time_bound_s=180.0,
            if_server_dies=IfServerDies.DISCARDED,
            may_clear=lambda state: False,
            requires_registered_product=True,
            exempt_from_ownership=False,
            allowed_outside_version_range=True,
            initial_workspace_exclusion=True,
            run=run_stop,
        ),
    ]
