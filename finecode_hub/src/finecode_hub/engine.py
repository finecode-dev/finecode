"""Operation engine: exclusion, interruption, cancel, progress and outcomes."""

from __future__ import annotations

import asyncio
import collections.abc
import dataclasses
import enum
import os
import re
import typing
import uuid
from datetime import UTC, datetime

import psutil  # type: ignore[import-untyped]
from finecode_jsonrpc import JsonObject
from loguru import logger
from packaging.specifiers import InvalidSpecifier, SpecifierSet

from . import model, wire
from .api_types import InstallRef, OperationScope, OperationStatus, OutcomeStatus
from .boundaries import targets as _boundary_targets
from .boundaries.engine import ContainerEngine, EngineUnavailable
from .boundaries.observe import (
    BoundaryState,
    Observation,
    combine_states,
    observe_containers,
    state_of,
)
from .boundaries.records import WorkspaceRecord, list_workspace_records
from .boundaries.service_templates import KNOWN_SERVICES
from .errors import Concerns, HubRefusal, OperationLeftInterrupted, ReasonName
from .paths import HubPaths
from .products.records import read_product_data
from .records import (
    EntryScope,
    ForeignEntry,
    ForeignOutcome,
    IfServerDies,
    InstallEntry,
    OperationEntry,
    Operations,
    ProductEntry,
    RecordedOutcome,
    Registry,
    StateLock,
    operations_to_json,
    read_operations,
    read_registry,
    update_operations,
    write_record_atomic,
)

_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


class _Liveness(enum.Enum):
    LIVE = "live"
    INTERRUPTED = "interrupted"
    GONE = "gone"


class _ScopeKind(enum.Enum):
    WORKSPACE = "workspace"
    PRODUCT = "product"
    FOREIGN = "foreign"


class OperationContext:
    """What a running operation sees: its id, target and progress channel."""

    def __init__(
        self,
        operation_id: str,
        target: model.Target,
        engine: Engine | None = None,
        *,
        cleared: tuple[model.OperationState, ...] = (),
    ) -> None:
        self.operation_id = operation_id
        self.target = target
        self.cleared = cleared
        self._engine = engine
        self._events: list[model.ProgressEvent] = []

    def progress(self, message: str, data: JsonObject | None = None) -> None:
        """Record one progress event for the running operation."""
        if self._engine is None:
            self._events.append(
                model.ProgressEvent(
                    operation_id=self.operation_id,
                    seq=len(self._events) + 1,
                    message=message,
                    data=data,
                )
            )
        else:
            self._engine._record_progress(self.operation_id, message, data)

    async def widen_exclusion(self) -> None:
        """Exclude later workspace operations while this product operation runs."""
        engine = self._engine
        assert engine is not None
        engine._widen_exclusion(self.operation_id)


@dataclasses.dataclass(frozen=True)
class OperationSpec:
    """One operation the Hub can run: its shape, limits and code.

    A workspace operation declared `IfServerDies.DISCARDED` is never
    left interrupted: a cancel ends it `failed` with
    `operation-cancelled`, a timeout `failed` with
    `operation-timed-out`, and an `OperationLeftInterrupted` it raises
    `failed` with its reason. Its entry is removed in each case.
    """

    name: str
    scope: OperationScope
    time_bound_s: float
    if_server_dies: IfServerDies
    may_clear: collections.abc.Callable[[model.OperationState], bool]
    requires_registered_product: bool
    exempt_from_ownership: bool
    allowed_outside_version_range: bool
    initial_workspace_exclusion: bool
    run: collections.abc.Callable[
        [OperationContext, JsonObject],
        collections.abc.Awaitable[JsonObject],
    ]


class OperationCatalogue:
    """The named operations one release serves."""

    def __init__(self, specs: collections.abc.Sequence[OperationSpec]) -> None:
        self._specs: dict[str, OperationSpec] = {}
        for spec in specs:
            if spec.name in self._specs:
                raise ValueError(f"Duplicate operation name: {spec.name}")
            self._specs[spec.name] = spec

    def names(self) -> list[str]:
        return list(self._specs)

    def get(self, name: str) -> OperationSpec | None:
        return self._specs.get(name)

    def infos(self) -> tuple[model.OperationInfo, ...]:
        return tuple(
            model.OperationInfo(name=spec.name, scope=spec.scope)
            for spec in self._specs.values()
        )


class ProgressSink(typing.Protocol):
    """A connection subscribed to one operation's events."""

    def progress(self, event: model.ProgressEvent) -> None: ...
    def finished(self, event: model.FinishedEvent) -> None: ...

    @property
    def closed(self) -> bool: ...


def _target_key(target: model.Target) -> str:
    product = typing.cast(str, target.product)
    workspace = target.workspace
    if workspace is None:
        return product
    return f"{product}/{workspace}"


def _entry_id(entry: OperationEntry | ForeignEntry) -> str | None:
    return entry.id


def _entry_operation(entry: OperationEntry | ForeignEntry) -> str | None:
    return entry.operation


def _entry_product(entry: OperationEntry | ForeignEntry) -> str | None:
    return entry.product


def _entry_workspace(entry: OperationEntry | ForeignEntry) -> str | None:
    return entry.workspace


def _entry_install(entry: OperationEntry | ForeignEntry) -> str | None:
    return entry.install


def _entry_excludes(entry: OperationEntry | ForeignEntry) -> bool | None:
    return entry.excludes_workspaces


def _entry_scope_value(entry: OperationEntry | ForeignEntry) -> str | None:
    if isinstance(entry, OperationEntry):
        return entry.scope.value
    return entry.scope


def _process_alive(pid: int | None, started: float | None) -> bool:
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


class Engine:
    """Admits calls and runs the admitted operations."""

    def __init__(
        self,
        paths: HubPaths,
        catalogue: OperationCatalogue,
        *,
        release: str,
        lock_timeout_s: float = 10.0,
        container_engine: ContainerEngine | None = None,
    ) -> None:
        self._paths = paths
        self._catalogue = catalogue
        self._container_engine = container_engine
        self._release = release
        self._lock_timeout_s = lock_timeout_s
        self._server_started = psutil.Process().create_time()
        self._running: dict[str, asyncio.Task[None]] = {}
        self._admission_lock = asyncio.Lock()
        self._closing = False
        self._events: dict[str, list[model.ProgressEvent]] = {}
        self._subscribers: dict[str, list[ProgressSink]] = {}
        self._finished_outcomes: set[str] = set()

    def has_running(self) -> bool:
        return bool(self._running)

    async def begin_close(self) -> None:
        """Refuse new calls; fails while one of this engine's operations runs."""
        async with self._admission_lock:
            if self._running:
                operation_id = next(iter(self._running))
                name = self._running_name(operation_id)
                if name is None:
                    raise self._refusal(
                        ReasonName.OPERATION_RUNNING,
                        "An operation is still running",
                        operationId=operation_id,
                    )
                raise self._refusal(
                    ReasonName.OPERATION_RUNNING,
                    f"Operation {name} is still running",
                    operation=name,
                    operationId=operation_id,
                )
            self._closing = True

    def _running_name(self, operation_id: str) -> str | None:
        try:
            operations = read_operations(self._paths.operations_path)
        except Exception:  # noqa: BLE001
            return None
        for entry in operations.entries:
            if entry.id != operation_id:
                continue
            return entry.operation if isinstance(entry.operation, str) else None
        return None

    def overview(self) -> model.Overview:
        try:
            registry = self._read_registry()
        except HubRefusal as exc:
            return model.Overview(
                install=self._own_install_ref(),
                release=self._release,
                api_version=model.API_VERSION,
                products=(),
                operations=(),
                outcomes=(),
                record_problems=(exc,),
            )
        problems: list[HubRefusal] = []
        operations_record = self._read_operations_best_effort(problems)
        installs = registry.installs
        products: list[model.ProductView] = []
        for name, record in registry.products.items():
            owner = record.owner
            owned_here = owner == self._paths.install.id
            view = model.ProductView(
                name=name,
                owner=self._install_model(owner, installs.get(owner)),
                owned_here=owned_here,
                supported_hub_versions=record.supported_hub_versions
                if owned_here
                else None,
                otel_on=record.otel_on,
            )
            products.append(view)
        operation_states: list[model.OperationState] = []
        outcome_models: list[model.Outcome] = []
        if operations_record is not None:
            for entry in operations_record.entries:
                product = entry.product
                if product is None:
                    continue
                record = registry.products.get(product)
                if record is None or record.owner != self._paths.install.id:
                    continue
                liveness, _ = self._classify(entry)
                if liveness == _Liveness.GONE:
                    continue
                operation_states.append(self._operation_state(entry, liveness))
            for outcome in operations_record.outcomes.values():
                if isinstance(outcome, ForeignOutcome):
                    continue
                product = outcome.target.product
                if product is None:
                    continue
                record = registry.products.get(product)
                if record is None or record.owner != self._paths.install.id:
                    continue
                outcome_models.append(self._outcome_model(outcome))
        return model.Overview(
            install=self._install_model(
                self._paths.install.id,
                installs.get(self._paths.install.id),
            ),
            release=self._release,
            api_version=model.API_VERSION,
            products=tuple(products),
            operations=tuple(operation_states),
            outcomes=tuple(outcome_models),
            record_problems=tuple(problems),
        )

    async def overview_with_boundaries(self) -> model.Overview:
        """The overview plus workspace boundary views from one engine listing."""
        from .boundaries.remote_migration import (  # noqa: PLC0415
            CloneMigrationState,
            read_journal,
        )
        from .boundaries.services import observe_services  # noqa: PLC0415

        base = self.overview()
        if self._container_engine is None:
            return base
        problems = list(base.record_problems)
        records: list[WorkspaceRecord] = []
        for item in list_workspace_records(self._paths):
            if isinstance(item, HubRefusal):
                problems.append(item)
            else:
                records.append(item)
        made_views: list[model.MadePathView] = []
        listed: frozenset[typing.Any] = frozenset()
        made_unreadable = False
        try:
            made_record = _boundary_targets.read_made_paths(self._paths)
            listed = _boundary_targets.listed_empty_paths(self._paths)
        except HubRefusal as exc:
            problems.append(exc)
            made_unreadable = True
        else:
            made_views.extend(
                model.MadePathView(
                    path=str(made.path),
                    product=entry.product,
                    workspace=entry.workspace,
                    operation_id=entry.operation_id,
                    phase=entry.phase.value,
                )
                for entry in made_record.windows
                for made in entry.paths
            )
        try:
            containers = await self._container_engine.list_containers()
            containers_failed = False
        except EngineUnavailable:
            containers = ()
            containers_failed = True
        views: list[model.WorkspaceView] = []
        for record in records:
            layout_root = record.wrapper.parent.parent
            if containers_failed:
                observation = Observation(
                    own=None,
                    own_state=BoundaryState.UNOBSERVABLE,
                    foreign=(),
                    leftover=(),
                    state=BoundaryState.UNOBSERVABLE,
                    record_disagrees=False,
                )
            else:
                observation = observe_containers(
                    containers, self._paths, record, layout_root
                )
            prepared_under: str | None = None
            if record.container is not None:
                try:
                    product_data = read_product_data(self._paths, record.product)
                except HubRefusal:
                    product_data = None
                current_digest = (
                    product_data.definition_digest if product_data is not None else None
                )
                if record.container.product_definition_digest != current_digest:
                    prepared_under = record.container.product_definition_digest
            migration_views: tuple[model.CloneMigrationView, ...] = ()
            try:
                journal = read_journal(self._paths, record.product, record.workspace)
            except HubRefusal as exc:
                problems.append(exc)
            else:
                if journal is not None:
                    migration_views = tuple(
                        model.CloneMigrationView(
                            repository=clone.repository.as_posix(),
                            state=clone.state.value,
                            reason=clone.reason.value
                            if clone.reason is not None
                            else None,
                            cause=clone.cause.value
                            if clone.cause is not None
                            else None,
                            boundary_state=clone.boundary_state.value
                            if clone.boundary_state is not None
                            else None,
                            container=clone.container,
                            path=clone.path,
                        )
                        for clone in journal.clones.values()
                        if clone.state
                        in (
                            CloneMigrationState.REFUSED,
                            CloneMigrationState.UNFINISHED,
                        )
                    )
            views.append(
                model.WorkspaceView(
                    product=record.product,
                    workspace=record.workspace,
                    phase=record.phase.value,
                    boundary_state=observation.state.value,
                    container=observation.own.id
                    if observation.own is not None
                    else (
                        record.container.container_id
                        if record.container is not None
                        else None
                    ),
                    foreign=tuple(c.name for c in observation.foreign),
                    record_disagrees=observation.record_disagrees,
                    image_id=record.container.image_id if record.container else None,
                    repo_digest=record.container.repo_digest
                    if record.container
                    else None,
                    prepared_under_definition=prepared_under,
                    remote_migration=migration_views,
                )
            )
        wrappers: tuple[model.WrapperRef, ...] = ()
        if not made_unreadable:
            recorded_keys = {(r.product, r.workspace) for r in records}
            found_wrappers: list[model.WrapperRef] = []
            seen_products: set[str] = set()
            for record in records:
                seen_products.add(record.product)
            for product_name in sorted({p.name for p in base.products} | seen_products):
                try:
                    product_data = read_product_data(self._paths, product_name)
                except HubRefusal:
                    continue
                if product_data is None:
                    continue
                product_dir = product_data.layout_root / product_name
                try:
                    entries = sorted(product_dir.iterdir(), key=lambda item: item.name)
                except OSError:
                    continue
                for entry in entries:
                    if entry.is_symlink() or not entry.is_dir():
                        continue
                    if (product_name, entry.name) in recorded_keys:
                        continue
                    if entry in listed:
                        continue
                    found_wrappers.append(
                        model.WrapperRef(product=product_name, path=str(entry))
                    )
            wrappers = tuple(found_wrappers)
        service_views: list[model.ServiceView] = []
        known_values = {template.service.value for template in KNOWN_SERVICES}
        for product_view in base.products:
            if not product_view.owned_here:
                continue
            product_name = product_view.name
            if containers_failed:
                service_views.extend(
                    model.ServiceView(
                        product=product_name,
                        service=template.service.value,
                        state=BoundaryState.UNOBSERVABLE.value,
                        container=None,
                    )
                    for template in KNOWN_SERVICES
                )
                continue
            observation = observe_services(containers, product_name)
            for template in KNOWN_SERVICES:
                matches = [
                    item.container
                    for item in observation.services
                    if item.service == template.service.value
                ]
                if not matches:
                    service_views.append(
                        model.ServiceView(
                            product=product_name,
                            service=template.service.value,
                            state=BoundaryState.NOT_STARTED.value,
                            container=None,
                        )
                    )
                else:
                    state = combine_states([state_of(c.status) for c in matches])
                    url: str | None = None
                    if (
                        state is BoundaryState.RUNNING
                        and template.published_port is not None
                    ):
                        for published in matches[0].published:
                            if published.private_port == template.published_port:
                                url = (
                                    f"http://{published.host_ip}:{published.host_port}"
                                )
                                break
                    service_views.append(
                        model.ServiceView(
                            product=product_name,
                            service=template.service.value,
                            state=state.value,
                            container=matches[0].id,
                            url=url,
                        )
                    )
            service_views.extend(
                model.ServiceView(
                    product=product_name,
                    service=item.service,
                    state=state_of(item.container.status).value,
                    container=item.container.id,
                )
                for item in observation.services
                if item.service not in known_values
            )
        return dataclasses.replace(
            base,
            workspaces=tuple(views),
            unregistered_wrappers=wrappers,
            made_paths=tuple(made_views),
            record_problems=tuple(problems),
            services=tuple(service_views),
        )

    def _read_operations_best_effort(
        self, problems: list[HubRefusal]
    ) -> Operations | None:
        try:
            return read_operations(self._paths.operations_path)
        except HubRefusal as exc:
            problems.append(exc)
            return None

    def _own_install_ref(self) -> model.InstallRef:
        return model.InstallRef(
            id=self._paths.install.id,
            prefix=str(self._paths.install.prefix),
            command=str(self._paths.command),
            socket=str(self._paths.socket_path),
        )

    def _install_model(
        self, install_id: str, record: InstallEntry | None
    ) -> model.InstallRef:
        if record is not None:
            return model.InstallRef(
                id=install_id,
                prefix=record.prefix,
                command=record.command,
                socket=record.socket,
            )
        if install_id == self._paths.install.id:
            return model.InstallRef(
                id=install_id,
                prefix=str(self._paths.install.prefix),
                command=str(self._paths.command),
                socket=str(self._paths.socket_path),
            )
        return model.InstallRef(id=install_id, prefix=None, command=None, socket=None)

    def _install_wire(self, install_id: str, record: InstallEntry | None) -> InstallRef:
        if record is not None:
            prefix: str | None = record.prefix
            command: str | None = record.command
            socket: str | None = record.socket
        elif install_id == self._paths.install.id:
            prefix = str(self._paths.install.prefix)
            command = str(self._paths.command)
            socket = str(self._paths.socket_path)
        else:
            prefix = None
            command = None
            socket = None
        return {
            "id": install_id,
            "prefix": prefix,
            "command": command,
            "socket": socket,
        }

    def _refusal(
        self, reason: ReasonName, message: str, **concerns: typing.Unpack[Concerns]
    ) -> HubRefusal:
        return HubRefusal(reason, message, **concerns)

    def _read_registry(self) -> Registry:
        """Read the registry; the caller decides about the lock."""
        return read_registry(self._paths.registry_path)

    def _read_operations_locked(self) -> Operations:
        """Read the operations record; the caller holds the state lock."""
        return read_operations(self._paths.operations_path)

    def _classify(
        self, entry: OperationEntry | ForeignEntry
    ) -> tuple[_Liveness, _ScopeKind]:
        """Derive an entry's liveness and its scope kind."""
        if isinstance(entry, ForeignEntry):
            alive = _process_alive(entry.server_pid, entry.server_started)
            return (
                _Liveness.LIVE if alive else _Liveness.INTERRUPTED,
                _ScopeKind.FOREIGN,
            )
        alive = _process_alive(entry.server_pid, entry.server_started)
        kind = (
            _ScopeKind.WORKSPACE
            if entry.scope is EntryScope.WORKSPACE
            else _ScopeKind.PRODUCT
        )
        if entry.status is OperationStatus.RUNNING and alive:
            return _Liveness.LIVE, kind
        if (
            entry.status is OperationStatus.INTERRUPTED
            or entry.if_server_dies is IfServerDies.INTERRUPTED
        ):
            return _Liveness.INTERRUPTED, kind
        return _Liveness.GONE, kind

    def _is_gone(self, entry: OperationEntry | ForeignEntry) -> bool:
        liveness, _ = self._classify(entry)
        return liveness == _Liveness.GONE

    def _check_target(self, spec: OperationSpec, target: model.Target) -> None:
        product = target.product
        workspace = target.workspace

        def _bad(field: str) -> typing.NoReturn:
            raise self._refusal(
                ReasonName.INVALID_TARGET,
                f"Target does not fit operation {spec.name!r}: {field}",
                operation=spec.name,
                key=field,
            )

        if spec.scope is OperationScope.QUERY:
            if product is not None:
                _bad("product")
            if workspace is not None:
                _bad("workspace")
            return
        if product is None:
            _bad("product")
        if not isinstance(product, str) or not _NAME_PATTERN.match(product):
            _bad("product")
        if spec.scope is OperationScope.PRODUCT:
            if workspace is not None:
                _bad("workspace")
            return
        if workspace is None:
            _bad("workspace")
        if not isinstance(workspace, str) or not _NAME_PATTERN.match(workspace):
            _bad("workspace")

    def _check_ownership(
        self,
        spec: OperationSpec,
        registry: Registry,
        product: str,
    ) -> ProductEntry | None:
        record = registry.products.get(product)
        if record is None:
            if spec.requires_registered_product:
                raise self._refusal(
                    ReasonName.UNKNOWN_PRODUCT,
                    f"Unknown product: {product}",
                    operation=spec.name,
                    product=product,
                )
            return None
        if record.owner != self._paths.install.id and not spec.exempt_from_ownership:
            owner = record.owner
            installs = registry.installs
            raise self._refusal(
                ReasonName.NOT_OWNER,
                f"Product {product} is owned by another install",
                operation=spec.name,
                product=product,
                install=self._install_wire(owner, installs.get(owner)),
            )
        return record

    def _check_version(
        self,
        spec: OperationSpec,
        product: str,
        record: ProductEntry | None,
    ) -> None:
        if record is None or spec.allowed_outside_version_range:
            return
        supported = record.supported_hub_versions
        if not _release_in_range(self._release, supported):
            raise self._refusal(
                ReasonName.HUB_VERSION_UNSUPPORTED,
                f"Release {self._release} is outside {product}'s supported range",
                operation=spec.name,
                product=product,
                release=self._release,
                range=supported,
            )

    def _parse_call_target(self, operation: str, raw: JsonObject) -> model.Target:
        """Type-check a call target; the operation lookup comes first."""
        if not isinstance(raw, dict):
            raise self._refusal(
                ReasonName.INVALID_TARGET,
                f"Target does not fit operation {operation!r}: target",
                operation=operation,
                key="target",
            )
        product_raw = raw.get("product")
        workspace_raw = raw.get("workspace")
        if product_raw is None:
            product: str | None = None
        elif isinstance(product_raw, str):
            product = product_raw
        else:
            raise self._refusal(
                ReasonName.INVALID_TARGET,
                f"Target does not fit operation {operation!r}: product",
                operation=operation,
                key="product",
            )
        if workspace_raw is None:
            workspace: str | None = None
        elif isinstance(workspace_raw, str):
            workspace = workspace_raw
        else:
            raise self._refusal(
                ReasonName.INVALID_TARGET,
                f"Target does not fit operation {operation!r}: workspace",
                operation=operation,
                key="workspace",
            )
        return model.Target(product=product, workspace=workspace)

    async def call(
        self, request: model.CallRequest, *, subscriber: ProgressSink | None
    ) -> model.CallResult:
        operation = request.operation
        spec = self._catalogue.get(operation)
        if spec is None:
            raise self._refusal(
                ReasonName.UNKNOWN_OPERATION,
                f"Unknown operation: {operation}",
                operation=operation,
            )
        target = self._parse_call_target(operation, request.target)
        self._check_target(spec, target)
        if spec.scope is OperationScope.QUERY:
            return await self._call_query(spec, request, target)
        async with self._admission_lock:
            if self._closing:
                raise self._refusal(
                    ReasonName.SERVER_REPLACED,
                    "The server is being replaced",
                    operation=spec.name,
                )
            return await self._admit_change(spec, request, target, subscriber)

    async def _call_query(
        self, spec: OperationSpec, request: model.CallRequest, target: model.Target
    ) -> model.CallResult:
        async with self._admission_lock:
            if self._closing:
                raise self._refusal(
                    ReasonName.SERVER_REPLACED,
                    "The server is being replaced",
                    operation=spec.name,
                )
            if (
                spec.requires_registered_product
                or not spec.exempt_from_ownership
                or not spec.allowed_outside_version_range
            ):
                with StateLock(self._paths).hold(self._lock_timeout_s):
                    registry = self._read_registry()
                    product = typing.cast(str, target.product)
                    record = self._check_ownership(spec, registry, product)
                    self._check_version(spec, product, record)
        context = OperationContext(
            operation_id=uuid.uuid4().hex,
            target=target,
            engine=self,
        )
        result = await spec.run(context, request.params)
        return model.Answered(result=result)

    async def _admit_change(
        self,
        spec: OperationSpec,
        request: model.CallRequest,
        target: model.Target,
        subscriber: ProgressSink | None,
    ) -> model.CallResult:
        operation_id = uuid.uuid4().hex
        with StateLock(self._paths).hold(self._lock_timeout_s):
            registry = self._read_registry()
            product = typing.cast(str, target.product)
            workspace = target.workspace
            record = self._check_ownership(spec, registry, product)
            self._check_version(spec, product, record)
            cleared: tuple[model.OperationState, ...] = ()
            operations = self._read_operations_locked()
            classified = [
                (entry, self._classify(entry)) for entry in operations.entries
            ]
            if spec.scope is OperationScope.PRODUCT:
                for entry, (liveness, _kind) in classified:
                    if liveness == _Liveness.LIVE and _entry_product(entry) == product:
                        raise self._running_refusal(registry, entry)
                operations.entries = [
                    entry
                    for entry, (liveness, kind) in classified
                    if not (
                        liveness != _Liveness.LIVE
                        and kind == _ScopeKind.PRODUCT
                        and _entry_product(entry) == product
                        and _entry_workspace(entry) is None
                    )
                ]
            else:
                for entry, (liveness, kind) in classified:
                    if liveness != _Liveness.LIVE:
                        continue
                    if (
                        kind == _ScopeKind.WORKSPACE
                        and _entry_product(entry) == product
                        and _entry_workspace(entry) == workspace
                    ):
                        raise self._running_refusal(registry, entry)
                    if (
                        kind == _ScopeKind.PRODUCT
                        and _entry_product(entry) == product
                        and _entry_workspace(entry) is None
                        and _entry_excludes(entry) is True
                    ):
                        raise self._running_refusal(registry, entry)
                    if kind == _ScopeKind.FOREIGN and _entry_product(entry) == product:
                        raise self._running_refusal(registry, entry)
                interrupted_here = [
                    entry
                    for entry, (liveness, kind) in classified
                    if liveness == _Liveness.INTERRUPTED
                    and kind == _ScopeKind.WORKSPACE
                    and _entry_product(entry) == product
                    and _entry_workspace(entry) == workspace
                ]
                if interrupted_here:
                    state = self._operation_state(
                        interrupted_here[0], _Liveness.INTERRUPTED, last_progress=None
                    )
                    if not spec.may_clear(state):
                        first = interrupted_here[0]
                        first_operation = _entry_operation(first)
                        first_id = _entry_id(first)
                        first_install = _entry_install(first)
                        interrupted_concerns: Concerns = {
                            "install": self._install_wire(
                                first_install or "",
                                registry.installs.get(first_install or ""),
                            )
                        }
                        if first_operation is not None:
                            interrupted_concerns["operation"] = first_operation
                        if first_id is not None:
                            interrupted_concerns["operationId"] = first_id
                        raise HubRefusal(
                            ReasonName.OPERATION_INTERRUPTED,
                            f"Operation {first_operation} was interrupted",
                            **interrupted_concerns,
                        )
                    cleared = tuple(
                        self._operation_state(
                            entry, _Liveness.INTERRUPTED, last_progress=None
                        )
                        for entry in interrupted_here
                    )
                    doomed = {_entry_id(entry) for entry in interrupted_here}
                    operations.entries = [
                        entry
                        for entry in operations.entries
                        if _entry_id(entry) not in doomed
                    ]
            operations.entries = [
                entry for entry in operations.entries if not self._is_gone(entry)
            ]
            now = datetime.now(UTC).isoformat()
            scope = (
                EntryScope.WORKSPACE
                if spec.scope is OperationScope.WORKSPACE
                else EntryScope.PRODUCT
            )
            operations.entries.append(
                OperationEntry(
                    id=operation_id,
                    operation=spec.name,
                    scope=scope,
                    product=product,
                    workspace=workspace,
                    install=self._paths.install.id,
                    release=self._release,
                    server_pid=os.getpid(),
                    server_started=self._server_started,
                    started_at=now,
                    excludes_workspaces=spec.initial_workspace_exclusion,
                    if_server_dies=spec.if_server_dies,
                    status=OperationStatus.RUNNING,
                    interrupted_reason=None,
                    extra={},
                )
            )
            _ = operations.outcomes.pop(_target_key(target), None)
            write_record_atomic(
                self._paths.operations_path,
                operations_to_json(operations),
            )
        if subscriber is not None and not subscriber.closed:
            _ = self._subscribe_locked(operation_id, subscriber)
        task = asyncio.get_running_loop().create_task(
            self._execute(spec, operation_id, target, request.params, cleared=cleared)
        )
        self._running[operation_id] = task
        task.add_done_callback(
            lambda done, operation_id=operation_id: self._task_done(operation_id)
        )
        return model.Started(operation_id=operation_id)

    def _task_done(self, operation_id: str) -> None:
        _ = self._running.pop(operation_id, None)
        self._finished_outcomes.discard(operation_id)

    def _running_refusal(
        self,
        registry: Registry,
        runner: OperationEntry | ForeignEntry,
    ) -> HubRefusal:
        operation = runner.operation
        operation_id = runner.id
        runner_install = runner.install
        install_ref = self._install_wire(
            runner_install or "",
            registry.installs.get(runner_install or ""),
        )
        concerns: Concerns = {"install": install_ref}
        if operation is not None:
            concerns["operation"] = operation
        if operation_id is not None:
            concerns["operationId"] = operation_id
        return HubRefusal(
            ReasonName.OPERATION_RUNNING,
            f"Operation {operation} is already running",
            **concerns,
        )

    def _operation_state(
        self,
        entry: OperationEntry | ForeignEntry,
        liveness: _Liveness,
        last_progress: model.ProgressEvent | None = None,
    ) -> model.OperationState:
        if isinstance(entry, OperationEntry):
            return model.OperationState(
                operation_id=entry.id,
                operation=entry.operation,
                target=model.Target(product=entry.product, workspace=entry.workspace),
                install=entry.install,
                release=entry.release,
                status=OperationStatus.RUNNING
                if liveness == _Liveness.LIVE
                else OperationStatus.INTERRUPTED,
                started_at=entry.started_at,
                last_progress=last_progress,
                interrupted_reason=entry.interrupted_reason
                if liveness != _Liveness.LIVE
                else None,
            )
        return model.OperationState(
            operation_id=entry.id or "",
            operation=entry.operation or "",
            target=model.Target(product=entry.product, workspace=entry.workspace),
            install=entry.install or "",
            release=entry.release or "",
            status=OperationStatus.RUNNING
            if liveness == _Liveness.LIVE
            else OperationStatus.INTERRUPTED,
            started_at=entry.started_at or "",
            last_progress=last_progress,
            interrupted_reason=entry.interrupted_reason
            if liveness != _Liveness.LIVE
            else None,
        )

    def _outcome_model(self, outcome: RecordedOutcome) -> model.Outcome:
        return model.Outcome(
            operation_id=outcome.operation_id,
            operation=outcome.operation,
            target=outcome.target,
            status=outcome.status,
            reason=outcome.reason,
            concerns=outcome.concerns,
            result=outcome.result,
            started_at=outcome.started_at,
            ended_at=outcome.ended_at,
        )

    async def subscribe(
        self, operation_id: str, sink: ProgressSink
    ) -> model.OperationState:
        async with self._admission_lock:
            return self._subscribe_locked(operation_id, sink)

    def _subscribe_locked(
        self, operation_id: str, sink: ProgressSink
    ) -> model.OperationState:
        operations = read_operations(self._paths.operations_path)
        for entry in operations.entries:
            if _entry_id(entry) != operation_id:
                continue
            liveness, _ = self._classify(entry)
            if liveness == _Liveness.GONE:
                break
            last_progress: model.ProgressEvent | None = None
            if liveness == _Liveness.LIVE:
                past = self._events.get(operation_id, [])
                if past:
                    last_progress = past[-1]
                if not sink.closed:
                    self._subscribers.setdefault(operation_id, []).append(sink)
            state = self._operation_state(entry, liveness, last_progress)
            self._replay_outcome(operations, operation_id, sink)
            return state
        for outcome in operations.outcomes.values():
            if isinstance(outcome, ForeignOutcome):
                continue
            if outcome.operation_id == operation_id:
                state = self._terminal_state(outcome)
                self._replay_outcome(operations, operation_id, sink)
                return state
        raise self._refusal(
            ReasonName.UNKNOWN_OPERATION_ID,
            f"Unknown operation: {operation_id}",
            operationId=operation_id,
        )

    def _terminal_state(self, outcome: RecordedOutcome) -> model.OperationState:
        interrupted = outcome.status == OutcomeStatus.INTERRUPTED
        return model.OperationState(
            operation_id=outcome.operation_id,
            operation=outcome.operation,
            target=outcome.target,
            install="",
            release="",
            status=OperationStatus.INTERRUPTED
            if interrupted
            else OperationStatus.RUNNING,
            started_at=outcome.started_at,
            last_progress=None,
            interrupted_reason=outcome.reason if interrupted else None,
        )

    def _replay_outcome(
        self,
        operations: Operations,
        operation_id: str,
        sink: ProgressSink,
    ) -> None:
        if sink.closed:
            return
        for outcome in operations.outcomes.values():
            if isinstance(outcome, ForeignOutcome):
                continue
            if outcome.operation_id == operation_id:
                try:
                    sink.finished(
                        model.FinishedEvent(
                            operation_id=operation_id,
                            outcome=self._outcome_model(outcome),
                        )
                    )
                except Exception:  # noqa: BLE001
                    logger.exception(
                        f"Error delivering finished event for {operation_id}"
                    )
                return

    def cancel(self, operation_id: str) -> None:
        operations = read_operations(self._paths.operations_path)
        entry = next(
            (item for item in operations.entries if _entry_id(item) == operation_id),
            None,
        )
        task = self._running.get(operation_id)
        if entry is None or task is None or task.done():
            raise self._refusal(
                ReasonName.UNKNOWN_OPERATION_ID,
                f"Unknown operation: {operation_id}",
                operationId=operation_id,
            )
        if _entry_scope_value(entry) == "product":
            operation_name = _entry_operation(entry) or ""
            raise self._refusal(
                ReasonName.NOT_CANCELLABLE,
                f"Operation {operation_name} cannot be cancelled",
                operation=operation_name,
                operationId=operation_id,
            )
        target = model.Target(
            product=_entry_product(entry),
            workspace=_entry_workspace(entry),
        )
        self._finish_cancelled(
            _entry_operation(entry) or "",
            operation_id,
            target,
            _target_key(target),
            discarded=(
                isinstance(entry, OperationEntry)
                and entry.scope is EntryScope.WORKSPACE
                and entry.if_server_dies is IfServerDies.DISCARDED
            ),
        )
        _ = task.cancel()

    def _record_progress(
        self, operation_id: str, message: str, data: JsonObject | None
    ) -> None:
        events = self._events.setdefault(operation_id, [])
        event = model.ProgressEvent(
            operation_id=operation_id,
            seq=len(events) + 1,
            message=message,
            data=data,
        )
        events.append(event)
        kept: list[ProgressSink] = []
        for sink in list(self._subscribers.get(operation_id, [])):
            if sink.closed:
                continue
            try:
                sink.progress(event)
            except Exception:  # noqa: BLE001
                logger.exception(
                    f"Error delivering progress for {operation_id}; dropping sink"
                )
                continue
            kept.append(sink)
        if kept:
            self._subscribers[operation_id] = kept
        else:
            _ = self._subscribers.pop(operation_id, None)

    def _widen_exclusion(self, operation_id: str) -> None:
        with StateLock(self._paths).hold(self._lock_timeout_s):
            operations = self._read_operations_locked()
            index = next(
                (
                    position
                    for position, item in enumerate(operations.entries)
                    if _entry_id(item) == operation_id
                ),
                None,
            )
            if index is None:
                raise self._refusal(
                    ReasonName.OPERATION_FAILED,
                    "Only product operations widen their exclusion",
                    operationId=operation_id,
                )
            entry = operations.entries[index]
            if (
                not isinstance(entry, OperationEntry)
                or _entry_scope_value(entry) != "product"
            ):
                raise self._refusal(
                    ReasonName.OPERATION_FAILED,
                    "Only product operations widen their exclusion",
                    operationId=operation_id,
                )
            product = _entry_product(entry)
            try:
                installs = self._read_registry().installs
            except HubRefusal:
                installs: dict[str, InstallEntry] = {}
            for other in operations.entries:
                if _entry_id(other) == operation_id:
                    continue
                liveness, kind = self._classify(other)
                if liveness != _Liveness.LIVE or _entry_product(other) != product:
                    continue
                if kind == _ScopeKind.WORKSPACE or kind == _ScopeKind.FOREIGN:
                    other_operation = _entry_operation(other) or ""
                    other_id = _entry_id(other)
                    other_install = _entry_install(other)
                    concerns: Concerns = {
                        "install": self._install_wire(
                            other_install or "",
                            installs.get(other_install or ""),
                        )
                    }
                    concerns["operation"] = other_operation
                    if other_id is not None:
                        concerns["operationId"] = other_id
                    raise HubRefusal(
                        ReasonName.OPERATION_RUNNING,
                        f"Operation {other_operation} is already running",
                        **concerns,
                    )
            operations.entries[index] = dataclasses.replace(
                entry, excludes_workspaces=True
            )
            write_record_atomic(
                self._paths.operations_path,
                operations_to_json(operations),
            )

    async def _execute(
        self,
        spec: OperationSpec,
        operation_id: str,
        target: model.Target,
        params: JsonObject,
        *,
        cleared: tuple[model.OperationState, ...] = (),
    ) -> None:
        context = OperationContext(
            operation_id=operation_id, target=target, engine=self, cleared=cleared
        )
        target_key = _target_key(target)
        try:
            if spec.scope is OperationScope.QUERY:
                result = await spec.run(context, params)
            else:
                result = await asyncio.wait_for(
                    spec.run(context, params), spec.time_bound_s
                )
        except TimeoutError:
            self._finish_timeout(spec, operation_id, target, target_key)
        except OperationLeftInterrupted as exc:
            if (
                spec.scope is OperationScope.WORKSPACE
                and spec.if_server_dies is IfServerDies.INTERRUPTED
            ):
                self._finish_left_interrupted(
                    spec.name,
                    operation_id,
                    target,
                    target_key,
                    exc.reason.value,
                    exc.concerns,
                )
            else:
                self._finish_failed(
                    spec.name,
                    operation_id,
                    target,
                    target_key,
                    exc.reason.value,
                    exc.concerns,
                )
        except HubRefusal as exc:
            self._finish_failed(
                spec.name,
                operation_id,
                target,
                target_key,
                exc.reason.value,
                exc.concerns,
            )
        except asyncio.CancelledError:
            if operation_id in self._finished_outcomes:
                raise
            self._finish_cancelled(
                spec.name,
                operation_id,
                target,
                target_key,
                discarded=(
                    spec.scope is OperationScope.WORKSPACE
                    and spec.if_server_dies is IfServerDies.DISCARDED
                ),
            )
            raise
        except Exception:  # noqa: BLE001
            logger.exception(f"Operation {operation_id} failed")
            self._finish_failed(
                spec.name, operation_id, target, target_key, "operation-failed", {}
            )
        else:
            self._finish_done(spec.name, operation_id, target, target_key, result)
        finally:
            _ = self._running.pop(operation_id, None)
            if operation_id not in self._finished_outcomes:
                self._remove_entry_fallback(operation_id)
            self._finished_outcomes.discard(operation_id)
            self._finished_outcomes.discard(operation_id)

    def _commit(
        self,
        operation_id: str,
        target_key: str,
        mutate: collections.abc.Callable[
            [Operations, OperationEntry | ForeignEntry | None],
            RecordedOutcome | None,
        ],
    ) -> RecordedOutcome | None:
        """Apply one entry change plus its outcome in a single atomic write."""
        outcome_holder: list[RecordedOutcome] = []

        def change(operations: Operations) -> None:
            entry = next(
                (
                    item
                    for item in operations.entries
                    if _entry_id(item) == operation_id
                ),
                None,
            )
            outcome = mutate(operations, entry)
            if outcome is not None:
                operations.outcomes[target_key] = outcome
                outcome_holder.append(outcome)
            operations.entries = [
                item for item in operations.entries if not self._is_gone(item)
            ]

        try:
            with StateLock(self._paths).hold(self._lock_timeout_s):
                update_operations(self._paths.operations_path, change)
        except HubRefusal as exc:
            logger.error(
                f"Could not commit the ending of {operation_id}: {exc.reason.value}"
            )
            return None
        return outcome_holder[0] if outcome_holder else None

    def _entry_started_at(self, entry: OperationEntry | ForeignEntry | None) -> str:
        if entry is not None and entry.started_at is not None:
            return entry.started_at
        return datetime.now(UTC).isoformat()

    def _outcome_record(
        self,
        operation: str,
        operation_id: str,
        target: model.Target,
        status: OutcomeStatus,
        reason: str | None,
        concerns: Concerns,
        result: JsonObject | None,
        started_at: str,
    ) -> RecordedOutcome:
        return RecordedOutcome(
            operation_id=operation_id,
            operation=operation,
            target=target,
            status=status,
            reason=reason,
            concerns=concerns,
            result=result,
            started_at=started_at,
            ended_at=datetime.now(UTC).isoformat(),
            extra={},
        )

    def _remove_entry(self, operations: Operations, operation_id: str) -> None:
        operations.entries = [
            item for item in operations.entries if _entry_id(item) != operation_id
        ]

    def _finish_done(
        self,
        operation: str,
        operation_id: str,
        target: model.Target,
        target_key: str,
        result: JsonObject,
    ) -> None:
        def mutate(
            operations: Operations, entry: OperationEntry | ForeignEntry | None
        ) -> RecordedOutcome | None:
            self._remove_entry(operations, operation_id)
            return self._outcome_record(
                operation,
                operation_id,
                target,
                OutcomeStatus.DONE,
                None,
                {},
                result,
                self._entry_started_at(entry),
            )

        outcome = self._commit(operation_id, target_key, mutate)
        if outcome is None:
            return
        self._finished_outcomes.add(operation_id)
        self._schedule_delivery(operation_id, outcome)

    def _finish_failed(
        self,
        operation: str,
        operation_id: str,
        target: model.Target,
        target_key: str,
        reason: str,
        concerns: Concerns,
    ) -> None:
        def mutate(
            operations: Operations, entry: OperationEntry | ForeignEntry | None
        ) -> RecordedOutcome | None:
            self._remove_entry(operations, operation_id)
            return self._outcome_record(
                operation,
                operation_id,
                target,
                OutcomeStatus.FAILED,
                reason,
                concerns,
                None,
                self._entry_started_at(entry),
            )

        outcome = self._commit(operation_id, target_key, mutate)
        if outcome is None:
            return
        self._finished_outcomes.add(operation_id)
        self._schedule_delivery(operation_id, outcome)

    def _finish_timeout(
        self,
        spec: OperationSpec,
        operation_id: str,
        target: model.Target,
        target_key: str,
    ) -> None:
        if (
            spec.scope is OperationScope.WORKSPACE
            and spec.if_server_dies is IfServerDies.INTERRUPTED
        ):

            def mutate(
                operations: Operations, entry: OperationEntry | ForeignEntry | None
            ) -> RecordedOutcome | None:
                if isinstance(entry, OperationEntry):
                    index = next(
                        position
                        for position, item in enumerate(operations.entries)
                        if _entry_id(item) == operation_id
                    )
                    operations.entries[index] = dataclasses.replace(
                        entry,
                        status=OperationStatus.INTERRUPTED,
                        interrupted_reason="operation-timed-out",
                    )
                return self._outcome_record(
                    spec.name,
                    operation_id,
                    target,
                    OutcomeStatus.INTERRUPTED,
                    "operation-timed-out",
                    {},
                    None,
                    self._entry_started_at(entry),
                )

            outcome = self._commit(operation_id, target_key, mutate)
            if outcome is None:
                return
            self._finished_outcomes.add(operation_id)
            self._schedule_delivery(operation_id, outcome)
        else:
            self._finish_failed(
                spec.name, operation_id, target, target_key, "operation-timed-out", {}
            )

    def _finish_left_interrupted(
        self,
        operation: str,
        operation_id: str,
        target: model.Target,
        target_key: str,
        reason: str,
        concerns: Concerns,
    ) -> None:
        def mutate(
            operations: Operations, entry: OperationEntry | ForeignEntry | None
        ) -> RecordedOutcome | None:
            if isinstance(entry, OperationEntry):
                index = next(
                    position
                    for position, item in enumerate(operations.entries)
                    if _entry_id(item) == operation_id
                )
                operations.entries[index] = dataclasses.replace(
                    entry,
                    status=OperationStatus.INTERRUPTED,
                    interrupted_reason=reason,
                )
            return self._outcome_record(
                operation,
                operation_id,
                target,
                OutcomeStatus.INTERRUPTED,
                reason,
                concerns,
                None,
                self._entry_started_at(entry),
            )

        outcome = self._commit(operation_id, target_key, mutate)
        if outcome is None:
            return
        self._finished_outcomes.add(operation_id)
        self._schedule_delivery(operation_id, outcome)

    def _finish_cancelled(
        self,
        operation: str,
        operation_id: str,
        target: model.Target,
        target_key: str,
        *,
        discarded: bool = False,
    ) -> None:
        def mutate(
            operations: Operations, entry: OperationEntry | ForeignEntry | None
        ) -> RecordedOutcome | None:
            if discarded:
                self._remove_entry(operations, operation_id)
                return self._outcome_record(
                    operation,
                    operation_id,
                    target,
                    OutcomeStatus.FAILED,
                    "operation-cancelled",
                    {},
                    None,
                    self._entry_started_at(entry),
                )
            if isinstance(entry, OperationEntry):
                index = next(
                    position
                    for position, item in enumerate(operations.entries)
                    if _entry_id(item) == operation_id
                )
                operations.entries[index] = dataclasses.replace(
                    entry,
                    status=OperationStatus.INTERRUPTED,
                    interrupted_reason="operation-cancelled",
                )
            return self._outcome_record(
                operation,
                operation_id,
                target,
                OutcomeStatus.INTERRUPTED,
                "operation-cancelled",
                {},
                None,
                self._entry_started_at(entry),
            )

        outcome = self._commit(operation_id, target_key, mutate)
        if outcome is None:
            return
        self._finished_outcomes.add(operation_id)
        self._schedule_delivery(operation_id, outcome)

    def _schedule_delivery(self, operation_id: str, outcome: RecordedOutcome) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if loop.is_closed():
            return
        task = loop.create_task(self._deliver_finished_async(operation_id, outcome))
        task.add_done_callback(_consume_delivery)

    async def _deliver_finished_async(
        self, operation_id: str, outcome: RecordedOutcome
    ) -> None:
        try:
            async with self._admission_lock:
                sinks = self._subscribers.pop(operation_id, [])
                _ = self._events.pop(operation_id, None)
                event = model.FinishedEvent(
                    operation_id=operation_id,
                    outcome=self._outcome_model(outcome),
                )
                for sink in sinks:
                    if sink.closed:
                        continue
                    try:
                        sink.finished(event)
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            f"Error delivering finished event for {operation_id}"
                        )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception(f"Error delivering finished event for {operation_id}")

    def _remove_entry_fallback(self, operation_id: str) -> None:
        try:
            with StateLock(self._paths).hold(self._lock_timeout_s):
                try:
                    operations = read_operations(self._paths.operations_path)
                except HubRefusal:
                    return
                kept = [
                    entry
                    for entry in operations.entries
                    if _entry_id(entry) != operation_id
                ]
                if len(kept) == len(operations.entries):
                    return
                operations.entries = kept
                write_record_atomic(
                    self._paths.operations_path, operations_to_json(operations)
                )
        except Exception:  # noqa: BLE001
            logger.exception(f"Could not remove entry {operation_id}")


def _consume_delivery(task: asyncio.Task[None]) -> None:
    if task.cancelled():
        return
    _ = task.exception()


def _release_in_range(release: str, supported: str | None) -> bool:
    if not isinstance(supported, str):
        return False
    try:
        specifier = SpecifierSet(supported)
    except InvalidSpecifier:
        return False
    return specifier.contains(release)


async def run_status(context: OperationContext, _params: JsonObject) -> JsonObject:
    """Answer the `status` query with the calling engine's overview."""
    assert context._engine is not None
    overview = await context._engine.overview_with_boundaries()
    return wire.as_json(wire.overview_to_wire(overview))
