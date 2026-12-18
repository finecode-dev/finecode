"""Boundary operations: start, stop and recreate (Tasks 4.11-4.14)."""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import enum
import os
import typing
from pathlib import Path
from typing import Final, TypedDict

from finecode_jsonrpc import JsonObject

from finecode_hub.api_types import OperationScope
from finecode_hub.engine import OperationContext, OperationSpec
from finecode_hub.errors import HubRefusal, OperationLeftInterrupted, ReasonName
from finecode_hub.paths import HubPaths
from finecode_hub.process import decode_tail
from finecode_hub.products.records import ProductData, read_product_data
from finecode_hub.records import IfServerDies

from . import remote_migration, targets
from .definition import (
    check_generated,
    definition_digest,
    ensure_endpoint_dir,
    generate,
    is_hidden,
    list_hidden,
    project_name,
    write_definition,
)
from .engine import (
    ContainerEngine,
    ContainerStatus,
    EngineCommandFailed,
    EngineUnavailable,
    ExecResult,
)
from .environment import command_environment, temp_dir_name
from .observe import BoundaryState, Observation, combine_states, observe, state_of
from .records import (
    ContainerRecord,
    PrepareState,
    WorkspaceRecord,
    check_lifecycle,
    list_workspace_records,
    read_workspace_record,
    write_workspace_record,
)
from .services import (
    ProductServices,
    ServiceReportJson,
    remove_forwarder,
    report_json,
    services_specs,
)

PREPARE_COMMAND_BOUND_S: Final = 1800.0
START_COMMAND_BOUND_S: Final = 300.0
STOP_GRACE_S: Final = 10.0


class CommandOutcome(enum.StrEnum):
    """How one in-container command ended."""

    EXITED_ZERO = "exited-zero"
    EXITED_NON_ZERO = "exited-non-zero"
    TIMED_OUT = "timed-out"


class CommandReportJson(TypedDict):
    command: list[str]
    outcome: CommandOutcome
    exitStatus: int | None
    outputTail: str


class StartResultJson(TypedDict):
    boundaryState: BoundaryState
    container: str
    created: bool
    prepared: bool
    startCommands: list[CommandReportJson]
    repeated: bool
    services: list[ServiceReportJson]
    forwarder: ServiceReportJson
    remoteMigration: list[remote_migration.CloneMigrationJson]


class StopResultJson(TypedDict):
    boundaryState: BoundaryState
    forwarder: ServiceReportJson | None


class RecreateResultJson(TypedDict):
    boundaryState: BoundaryState
    container: str
    imageId: str
    repoDigest: str | None
    prepareCommands: list[CommandReportJson]


class RecreateParamsJson(TypedDict):
    layerLossAcknowledged: bool


def _target(context: OperationContext) -> tuple[str, str]:
    product = context.target.product
    workspace = context.target.workspace
    assert product is not None and workspace is not None
    return product, workspace


def _layout_root(paths: HubPaths, product: str) -> Path:
    data = read_product_data(paths, product)
    if data is None:
        raise HubRefusal(
            ReasonName.UNKNOWN_PRODUCT,
            f"Unknown product: {product}",
            product=product,
        )
    return data.layout_root


async def _run_stop(
    paths: HubPaths,
    engine: ContainerEngine,
    services: ProductServices,
    context: OperationContext,
    _params: JsonObject,
) -> JsonObject:
    product, workspace = _target(context)
    layout_root = _layout_root(paths, product)
    record = check_lifecycle(paths, product, workspace, layout_root)
    observation = await observe(engine, paths, record, layout_root)
    if observation.state is BoundaryState.UNOBSERVABLE:
        raise HubRefusal(
            ReasonName.ENGINE_UNOBSERVABLE,
            f"Boundary of {product}/{workspace} is unobservable",
            product=product,
            workspace=workspace,
        )
    own = observation.own
    after_state = observation.own_state
    if own is not None and observation.own_state in (
        BoundaryState.RUNNING,
        BoundaryState.PARTLY_STOPPED,
    ):
        if own.status is ContainerStatus.DEAD:
            raise HubRefusal(
                ReasonName.STOP_FAILED,
                f"Container {own.id} is dead and cannot be stopped",
                container=own.id,
                boundaryState="dead",
                product=product,
                workspace=workspace,
            )
        try:
            await engine.stop(own.id, STOP_GRACE_S)
            after = await engine.inspect(own.id)
        except (EngineUnavailable, EngineCommandFailed) as exc:
            raise OperationLeftInterrupted(
                ReasonName.STOP_FAILED,
                f"Stop of container {own.id} was interrupted: {exc}",
                container=own.id,
                boundaryState=observation.own_state.value,
                product=product,
                workspace=workspace,
            ) from exc
        after_state = state_of(after.status if after is not None else None)
        if after is not None and after.status not in (
            ContainerStatus.CREATED,
            ContainerStatus.EXITED,
        ):
            raise HubRefusal(
                ReasonName.STOP_FAILED,
                f"Container {own.id} is still {after_state.value} after stop",
                container=own.id,
                boundaryState=after_state.value,
                product=product,
                workspace=workspace,
            )
    forwarder_report = await services.stop_forwarder(product, workspace)
    for foreign in observation.foreign:
        if state_of(foreign.status) is BoundaryState.RUNNING:
            raise HubRefusal(
                ReasonName.FOREIGN_BOUNDARY,
                f"Foreign boundary {foreign.name} ({foreign.id}) is running",
                container=foreign.id,
                product=product,
                workspace=workspace,
            )
    final_state = combine_states(
        [after_state, *[state_of(c.status) for c in observation.foreign]]
    )
    result: StopResultJson = {
        "boundaryState": final_state,
        "forwarder": report_json(forwarder_report)
        if forwarder_report is not None
        else None,
    }
    return typing.cast(JsonObject, result)


def stop_spec(
    paths: HubPaths, engine: ContainerEngine, services: ProductServices
) -> OperationSpec:
    """The stop operation over one workspace's own container."""

    async def run(context: OperationContext, params: JsonObject) -> JsonObject:
        return await _run_stop(paths, engine, services, context, params)

    return OperationSpec(
        name="stop",
        scope=OperationScope.WORKSPACE,
        time_bound_s=300.0,
        if_server_dies=IfServerDies.INTERRUPTED,
        may_clear=lambda state: state.operation == "stop",
        requires_registered_product=True,
        exempt_from_ownership=False,
        allowed_outside_version_range=False,
        initial_workspace_exclusion=False,
        run=run,
    )


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def _command_report(
    argv: typing.Sequence[str], result: ExecResult
) -> CommandReportJson:
    if result.timed_out:
        outcome = CommandOutcome.TIMED_OUT
    elif result.exit_status == 0:
        outcome = CommandOutcome.EXITED_ZERO
    else:
        outcome = CommandOutcome.EXITED_NON_ZERO
    return {
        "command": list(argv),
        "outcome": outcome,
        "exitStatus": result.exit_status,
        "outputTail": result.output_tail,
    }


async def _exec(
    engine: ContainerEngine,
    container_id: str,
    argv: typing.Sequence[str],
    *,
    user: str | None,
    workdir: str,
    env: typing.Mapping[str, str],
    bound_s: float,
) -> ExecResult:
    return await engine.exec(
        container_id, argv, user=user, workdir=workdir, env=env, bound_s=bound_s
    )


async def _run_start_commands(
    engine: ContainerEngine,
    container_id: str,
    commands: tuple[tuple[str, ...], ...],
    *,
    user: str | None,
    workdir: str,
    env: typing.Mapping[str, str],
) -> list[CommandReportJson]:
    reports: list[CommandReportJson] = []
    for command in commands:
        try:
            result = await _exec(
                engine,
                container_id,
                command,
                user=user,
                workdir=workdir,
                env=env,
                bound_s=START_COMMAND_BOUND_S,
            )
        except (EngineUnavailable, EngineCommandFailed) as exc:
            result = ExecResult(None, True, decode_tail(str(exc).encode()))
        reports.append(_command_report(command, result))
    return reports


async def _window_start(
    paths: HubPaths,
    engine: ContainerEngine,
    context: OperationContext,
    *,
    container_id: str,
    user: str | None,
    layout_root: Path,
    wrapper: Path,
    hidden: tuple[Path, ...],
    product: str,
    workspace: str,
) -> targets.WindowReport:
    return await targets.start_in_window(
        paths,
        engine,
        targets.WindowRequest(
            operation_id=context.operation_id,
            product=product,
            workspace=workspace,
            container_id=container_id,
            user=user,
            layout_root=layout_root,
            wrapper=wrapper,
            hidden=hidden,
        ),
    )


async def _services_fields(
    services: ProductServices, product: str, workspace: str, workspace_project: str
) -> tuple[list[ServiceReportJson], ServiceReportJson]:
    ensured = await services.ensure_for_workspace(product, workspace, workspace_project)
    return (
        [report_json(item) for item in ensured.services],
        report_json(ensured.forwarder),
    )


async def _rollback_created(
    paths: HubPaths,
    engine: ContainerEngine,
    record: WorkspaceRecord,
    *,
    container_id: str,
    project: str,
    product: str,
    workspace: str,
) -> bool:
    """Remove a container this run created, then its network.

    Returns True when the engine was reached and nothing it created is
    left (record written without a container); False when unreachable.
    """
    network = f"{project}_default"
    await remove_forwarder(engine, project)
    try:
        with contextlib.suppress(EngineUnavailable, EngineCommandFailed):
            await engine.stop(container_id, STOP_GRACE_S)
        await engine.remove(container_id)
        await engine.remove_network(network)
    except (EngineUnavailable, EngineCommandFailed):
        return False
    write_workspace_record(paths, dataclasses.replace(record, container=None))
    _ = (product, workspace)
    return True


async def _create_and_prepare(
    paths: HubPaths,
    engine: ContainerEngine,
    context: OperationContext,
    *,
    record: WorkspaceRecord,
    layout_root: Path,
    product: str,
    workspace: str,
    settings: typing.Any,
    product_digest: str,
) -> tuple[str, ContainerRecord, list[CommandReportJson]]:
    """Creation path: pull, create, window-start, uid check, prepare."""
    wrapper = layout_root / product / workspace
    _ = ensure_endpoint_dir(paths, product, workspace)
    try:
        image_info = await engine.pull(settings.image)
    except EngineCommandFailed as exc:
        raise HubRefusal(
            ReasonName.IMAGE_UNAVAILABLE,
            f"Image {settings.image} is unavailable: {exc.output_tail}",
            image=settings.image,
            outputTail=exc.output_tail,
            product=product,
            workspace=workspace,
        ) from exc
    except EngineUnavailable as exc:
        raise HubRefusal(
            ReasonName.IMAGE_UNAVAILABLE,
            f"Image {settings.image} is unavailable: {exc.cause}",
            image=settings.image,
            outputTail=exc.cause,
            product=product,
            workspace=workspace,
        ) from exc
    listed = targets.listed_empty_paths(paths)
    recorded_wrappers = tuple(
        item.wrapper
        for item in list_workspace_records(paths)
        if isinstance(item, WorkspaceRecord)
    )
    hidden = list_hidden(
        layout_root, product, workspace, recorded_wrappers, made=listed
    )
    generated = generate(
        paths,
        layout_root=layout_root,
        product=product,
        workspace=workspace,
        settings=settings,
        hidden=hidden,
    )
    check_generated(generated, layout_root=layout_root, wrapper=wrapper)
    write_definition(generated)
    container_record = ContainerRecord(
        project=generated.project.name,
        container_id=None,
        definition_digest=generated.digest,
        hidden=hidden,
        image=settings.image,
        image_id=image_info.image_id,
        repo_digest=image_info.repo_digest,
        prepare=PrepareState.PENDING,
        product_definition_digest=product_digest,
        created_at=_now(),
        prepared_at=None,
    )
    current = dataclasses.replace(record, container=container_record)
    write_workspace_record(paths, current)
    try:
        container_id = await engine.create(generated.project)
    except EngineCommandFailed as exc:
        write_workspace_record(paths, dataclasses.replace(record, container=None))
        raise HubRefusal(
            ReasonName.START_FAILED,
            f"Creating container for {product}/{workspace} failed: {exc.output_tail}",
            outputTail=exc.output_tail,
            product=product,
            workspace=workspace,
        ) from exc
    except EngineUnavailable as exc:
        raise OperationLeftInterrupted(
            ReasonName.START_FAILED,
            f"Creating container for {product}/{workspace} was interrupted: {exc.cause}",
            product=product,
            workspace=workspace,
        ) from exc
    container_record = dataclasses.replace(container_record, container_id=container_id)
    current = dataclasses.replace(record, container=container_record)
    write_workspace_record(paths, current)
    project = generated.project.name
    try:
        await _window_start(
            paths,
            engine,
            context,
            container_id=container_id,
            user=settings.user,
            layout_root=layout_root,
            wrapper=wrapper,
            hidden=hidden,
            product=product,
            workspace=workspace,
        )
    except HubRefusal:
        rolled = await _rollback_created(
            paths,
            engine,
            current,
            container_id=container_id,
            project=project,
            product=product,
            workspace=workspace,
        )
        if not rolled:
            raise OperationLeftInterrupted(
                ReasonName.START_FAILED,
                f"Container {container_id} could not be rolled back",
                container=container_id,
                product=product,
                workspace=workspace,
            ) from None
        raise
    except EngineCommandFailed as exc:
        rolled = await _rollback_created(
            paths,
            engine,
            current,
            container_id=container_id,
            project=project,
            product=product,
            workspace=workspace,
        )
        if not rolled:
            raise OperationLeftInterrupted(
                ReasonName.START_FAILED,
                f"Container {container_id} could not be rolled back",
                container=container_id,
                product=product,
                workspace=workspace,
            ) from exc
        raise HubRefusal(
            ReasonName.START_FAILED,
            f"Container {container_id} failed to start: {exc.output_tail}",
            container=container_id,
            outputTail=exc.output_tail,
            product=product,
            workspace=workspace,
        ) from exc
    except EngineUnavailable as exc:
        rolled = await _rollback_created(
            paths,
            engine,
            current,
            container_id=container_id,
            project=project,
            product=product,
            workspace=workspace,
        )
        if not rolled:
            raise OperationLeftInterrupted(
                ReasonName.START_FAILED,
                f"Container {container_id} may still be starting",
                container=container_id,
                product=product,
                workspace=workspace,
            ) from exc
        raise HubRefusal(
            ReasonName.START_FAILED,
            f"Container {container_id} failed to start: {exc.cause}",
            container=container_id,
            outputTail=exc.cause,
            product=product,
            workspace=workspace,
        ) from exc
    # uid/gid check
    host_uid, host_gid = os.getuid(), os.getgid()
    container_uid: int | None = None
    container_gid: int | None = None
    try:
        uid_result = await _exec(
            engine,
            container_id,
            ("id", "-u"),
            user=settings.user,
            workdir="/",
            env={},
            bound_s=30.0,
        )
        gid_result = await _exec(
            engine,
            container_id,
            ("id", "-g"),
            user=settings.user,
            workdir="/",
            env={},
            bound_s=30.0,
        )
        container_uid = int(uid_result.output_tail.strip())
        container_gid = int(gid_result.output_tail.strip())
    except (EngineUnavailable, EngineCommandFailed, ValueError):
        container_uid = None
        container_gid = None
    if container_uid != host_uid or container_gid != host_gid:
        rolled = await _rollback_created(
            paths,
            engine,
            current,
            container_id=container_id,
            project=project,
            product=product,
            workspace=workspace,
        )
        if not rolled:
            raise OperationLeftInterrupted(
                ReasonName.CONTAINER_USER_MISMATCH,
                f"Container {container_id} could not be rolled back",
                container=container_id,
                product=product,
                workspace=workspace,
            )
        if container_uid is None or container_gid is None:
            raise HubRefusal(
                ReasonName.START_FAILED,
                f"Could not read container ids of {container_id}",
                container=container_id,
                product=product,
                workspace=workspace,
            )
        raise HubRefusal(
            ReasonName.CONTAINER_USER_MISMATCH,
            f"Container user ids {container_uid}:{container_gid} differ from host {host_uid}:{host_gid}",
            hostUid=host_uid,
            containerUid=container_uid,
            hostGid=host_gid,
            containerGid=container_gid,
            container=container_id,
            product=product,
            workspace=workspace,
        )
    env = command_environment(wrapper, layout_root)
    try:
        mkdir_result = await _exec(
            engine,
            container_id,
            ("mkdir", "-p", "-m", "0700", f"/tmp/{temp_dir_name(wrapper)}"),
            user=settings.user,
            workdir="/",
            env=env,
            bound_s=30.0,
        )
    except (EngineUnavailable, EngineCommandFailed) as exc:
        mkdir_result = ExecResult(1, False, str(exc))
    if mkdir_result.timed_out or mkdir_result.exit_status != 0:
        rolled = await _rollback_created(
            paths,
            engine,
            current,
            container_id=container_id,
            project=project,
            product=product,
            workspace=workspace,
        )
        if not rolled:
            raise OperationLeftInterrupted(
                ReasonName.START_FAILED,
                f"Container {container_id} could not be rolled back",
                container=container_id,
                product=product,
                workspace=workspace,
            )
        raise HubRefusal(
            ReasonName.START_FAILED,
            f"Creating the container temp dir in {container_id} failed: {mkdir_result.output_tail}",
            container=container_id,
            outputTail=mkdir_result.output_tail,
            product=product,
            workspace=workspace,
        )
    reports: list[CommandReportJson] = []
    workdir = os.fspath(wrapper / "source")
    for command in settings.prepare:
        try:
            result = await _exec(
                engine,
                container_id,
                command,
                user=settings.user,
                workdir=workdir,
                env=env,
                bound_s=PREPARE_COMMAND_BOUND_S,
            )
        except (EngineUnavailable, EngineCommandFailed) as exc:
            result = ExecResult(1, False, str(exc))
        reports.append(_command_report(command, result))
        failed = result.timed_out or result.exit_status != 0
        if not failed:
            try:
                inspected = await engine.inspect(container_id)
            except (EngineUnavailable, EngineCommandFailed):
                inspected = None
                failed = True
            if inspected is None or inspected.status is not ContainerStatus.RUNNING:
                failed = True
        if failed:
            rolled = await _rollback_created(
                paths,
                engine,
                current,
                container_id=container_id,
                project=project,
                product=product,
                workspace=workspace,
            )
            if not rolled:
                raise OperationLeftInterrupted(
                    ReasonName.PREPARE_FAILED,
                    f"Prepare failed and container {container_id} could not be removed",
                    container=container_id,
                    command=list(command),
                    product=product,
                    workspace=workspace,
                )
            concerns: dict[str, typing.Any] = {
                "command": list(command),
                "outputTail": result.output_tail,
                "container": container_id,
                "product": product,
                "workspace": workspace,
            }
            if result.exit_status is not None:
                concerns["exitStatus"] = result.exit_status
            raise HubRefusal(
                ReasonName.PREPARE_FAILED,
                f"Prepare command {' '.join(command)} failed in container {container_id}",
                **concerns,
            )
    container_record = dataclasses.replace(
        container_record, prepare=PrepareState.COMPLETED, prepared_at=_now()
    )
    current = dataclasses.replace(record, container=container_record)
    write_workspace_record(paths, current)
    return container_id, container_record, reports


async def _start_existing_container(
    paths: HubPaths,
    engine: ContainerEngine,
    services: ProductServices,
    context: OperationContext,
    *,
    record: WorkspaceRecord,
    layout_root: Path,
    product: str,
    workspace: str,
    settings: typing.Any,
    container_id: str,
) -> tuple[list[CommandReportJson], list[ServiceReportJson], ServiceReportJson]:
    assert record.container is not None
    wrapper = layout_root / product / workspace
    _ = ensure_endpoint_dir(paths, product, workspace)
    generated = generate(
        paths,
        layout_root=layout_root,
        product=product,
        workspace=workspace,
        settings=settings,
        hidden=record.container.hidden,
    )
    check_generated(generated, layout_root=layout_root, wrapper=wrapper)
    try:
        await _window_start(
            paths,
            engine,
            context,
            container_id=container_id,
            user=settings.user,
            layout_root=layout_root,
            wrapper=wrapper,
            hidden=record.container.hidden,
            product=product,
            workspace=workspace,
        )
    except HubRefusal as exc:
        if exc.reason is ReasonName.BOUNDARY_CONTRACT_FAILED:
            try:
                await engine.stop(container_id, STOP_GRACE_S)
            except (EngineUnavailable, EngineCommandFailed) as stop_exc:
                raise OperationLeftInterrupted(
                    ReasonName.BOUNDARY_CONTRACT_FAILED,
                    f"Container {container_id} could not be stopped after a failed contract check: {stop_exc}",
                    container=container_id,
                    condition=str(exc.concerns.get("condition")),
                    path=str(exc.concerns.get("path")),
                    product=product,
                    workspace=workspace,
                ) from stop_exc
        raise
    except EngineCommandFailed as exc:
        raise HubRefusal(
            ReasonName.START_FAILED,
            f"Container {container_id} failed to start: {exc.output_tail}",
            container=container_id,
            outputTail=exc.output_tail,
            product=product,
            workspace=workspace,
        ) from exc
    except EngineUnavailable as exc:
        raise OperationLeftInterrupted(
            ReasonName.START_FAILED,
            f"Container {container_id} start was interrupted: {exc.cause}",
            container=container_id,
            product=product,
            workspace=workspace,
        ) from exc
    service_reports, forwarder_report = await _services_fields(
        services, product, workspace, record.container.project
    )
    env = command_environment(wrapper, layout_root)
    reports = await _run_start_commands(
        engine,
        container_id,
        settings.start,
        user=settings.user,
        workdir=os.fspath(wrapper / "source"),
        env=env,
    )
    return reports, service_reports, forwarder_report


def _out_of_date_refusal(
    paths: HubPaths,
    record: WorkspaceRecord,
    layout_root: Path,
    settings: typing.Any,
) -> HubRefusal | None:
    assert record.container is not None
    current_digest = definition_digest(
        layout_root, record.product, record.workspace, settings
    )
    if record.container.definition_digest != current_digest:
        return HubRefusal(
            ReasonName.BOUNDARY_OUT_OF_DATE,
            "Boundary definition is out of date",
            change="definition",
            product=record.product,
            workspace=record.workspace,
        )
    listed = targets.listed_empty_paths(paths)
    for item in list_workspace_records(paths):
        if not isinstance(item, WorkspaceRecord):
            continue
        wrapper = item.wrapper
        if wrapper == record.wrapper or wrapper in listed:
            continue
        try:
            is_dir = wrapper.is_dir() and not wrapper.is_symlink()
        except OSError:
            is_dir = False
        if is_dir and not is_hidden(wrapper, record.container.hidden):
            return HubRefusal(
                ReasonName.BOUNDARY_OUT_OF_DATE,
                f"New wrapper {wrapper} is not hidden",
                change="wrapper",
                path=str(wrapper),
                product=record.product,
                workspace=record.workspace,
            )
    return None


async def _remove_for_repeat(
    engine: ContainerEngine,
    container_id: str,
    status: ContainerStatus,
    product: str,
    workspace: str,
) -> None:
    try:
        if status in (
            ContainerStatus.RUNNING,
            ContainerStatus.PAUSED,
            ContainerStatus.RESTARTING,
        ):
            await engine.stop(container_id, STOP_GRACE_S)
        await engine.remove(container_id)
    except (EngineUnavailable, EngineCommandFailed) as exc:
        raise OperationLeftInterrupted(
            ReasonName.START_FAILED,
            f"Container {container_id} ({status.value}) could not be removed: {exc}",
            container=container_id,
            boundaryState=state_of(status).value,
            product=product,
            workspace=workspace,
        ) from exc


async def _create_and_launch(
    paths: HubPaths,
    engine: ContainerEngine,
    services: ProductServices,
    context: OperationContext,
    *,
    record: WorkspaceRecord,
    layout_root: Path,
    product: str,
    workspace: str,
    settings: typing.Any,
    product_digest: str,
    migration_entries: list[remote_migration.CloneMigrationJson] | None = None,
) -> JsonObject:
    wrapper = layout_root / product / workspace
    container_id, container_record, _reports = await _create_and_prepare(
        paths,
        engine,
        context,
        record=record,
        layout_root=layout_root,
        product=product,
        workspace=workspace,
        settings=settings,
        product_digest=product_digest,
    )
    service_reports, forwarder_report = await _services_fields(
        services, product, workspace, container_record.project
    )
    env = command_environment(wrapper, layout_root)
    reports = await _run_start_commands(
        engine,
        container_id,
        settings.start,
        user=settings.user,
        workdir=os.fspath(wrapper / "source"),
        env=env,
    )
    result: StartResultJson = {
        "boundaryState": BoundaryState.RUNNING,
        "container": container_id,
        "created": True,
        "prepared": True,
        "startCommands": reports,
        "repeated": bool(context.cleared),
        "services": service_reports,
        "forwarder": forwarder_report,
        "remoteMigration": migration_entries or [],
    }
    return typing.cast(JsonObject, result)


async def _start_migration(
    paths: HubPaths,
    engine: ContainerEngine,
    context: OperationContext,
    *,
    record: WorkspaceRecord,
    layout_root: Path,
    product: str,
    workspace: str,
    data: ProductData,
) -> list[remote_migration.CloneMigrationJson]:
    """The migration step of a start (D13.when): journaled, never refusing."""
    entries, _journal = await remote_migration.migration_step(
        paths,
        engine,
        product=product,
        workspace=workspace,
        wrapper=layout_root / product / workspace,
        repositories=tuple(repo.path for repo in data.definition.repositories),
        record=record,
        progress=context.progress,
        for_start=True,
        skip_terminal=True,
    )
    return [remote_migration.clone_to_json(entry) for entry in entries]


async def _run_start_repeat(
    paths: HubPaths,
    engine: ContainerEngine,
    services: ProductServices,
    context: OperationContext,
    *,
    record: WorkspaceRecord,
    layout_root: Path,
    product: str,
    workspace: str,
    settings: typing.Any,
    product_digest: str,
    data: ProductData,
) -> JsonObject:
    wrapper = layout_root / product / workspace
    observation = await observe(engine, paths, record, layout_root)
    if observation.state is BoundaryState.UNOBSERVABLE:
        raise HubRefusal(
            ReasonName.ENGINE_UNOBSERVABLE,
            f"Boundary of {product}/{workspace} is unobservable",
            product=product,
            workspace=workspace,
        )
    for foreign in observation.foreign:
        if state_of(foreign.status) is BoundaryState.RUNNING:
            raise HubRefusal(
                ReasonName.FOREIGN_BOUNDARY,
                f"Foreign boundary {foreign.name} ({foreign.id}) is running",
                container=foreign.id,
                product=product,
                workspace=workspace,
            )
    async with targets.hold_window(paths, engine):
        pass
    own = observation.own
    completed = (
        own is not None
        and record.container is not None
        and record.container.container_id == own.id
        and record.container.prepare is PrepareState.COMPLETED
    )
    migration_entries: list[remote_migration.CloneMigrationJson] = []
    if own is None or not completed:
        migration_entries = await _start_migration(
            paths,
            engine,
            context,
            record=record,
            layout_root=layout_root,
            product=product,
            workspace=workspace,
            data=data,
        )
    if own is not None and not completed:
        await _remove_for_repeat(engine, own.id, own.status, product, workspace)
        for leftover in observation.leftover:
            await _remove_for_repeat(
                engine, leftover.id, leftover.status, product, workspace
            )
        return await _create_and_launch(
            paths,
            engine,
            services,
            context,
            record=record,
            layout_root=layout_root,
            product=product,
            workspace=workspace,
            settings=settings,
            product_digest=product_digest,
            migration_entries=migration_entries,
        )
    if own is None and observation.leftover:
        for leftover in observation.leftover:
            await _remove_for_repeat(
                engine, leftover.id, leftover.status, product, workspace
            )
        return await _create_and_launch(
            paths,
            engine,
            services,
            context,
            record=record,
            layout_root=layout_root,
            product=product,
            workspace=workspace,
            settings=settings,
            product_digest=product_digest,
            migration_entries=migration_entries,
        )
    if own is None:
        return await _create_and_launch(
            paths,
            engine,
            services,
            context,
            record=record,
            layout_root=layout_root,
            product=product,
            workspace=workspace,
            settings=settings,
            product_digest=product_digest,
            migration_entries=migration_entries,
        )
    # Branch (c): the recorded COMPLETED container.
    assert record.container is not None
    current_status = own.status
    if observation.own_state is BoundaryState.PARTLY_STOPPED:
        try:
            await engine.stop(own.id, STOP_GRACE_S)
            inspected = await engine.inspect(own.id)
        except (EngineUnavailable, EngineCommandFailed) as exc:
            raise OperationLeftInterrupted(
                ReasonName.START_FAILED,
                f"Container {own.id} could not be stopped: {exc}",
                container=own.id,
                boundaryState=observation.own_state.value,
                product=product,
                workspace=workspace,
            ) from exc
        current_status = (
            inspected.status if inspected is not None else ContainerStatus.EXITED
        )
    env = command_environment(wrapper, layout_root)
    service_reports: list[ServiceReportJson] = []
    forwarder_report: ServiceReportJson
    if current_status is ContainerStatus.RUNNING:
        service_reports, forwarder_report = await _services_fields(
            services, product, workspace, record.container.project
        )
        reports = await _run_start_commands(
            engine,
            own.id,
            settings.start,
            user=settings.user,
            workdir=os.fspath(wrapper / "source"),
            env=env,
        )
    else:
        refusal = _out_of_date_refusal(paths, record, layout_root, settings)
        if refusal is not None:
            raise refusal
        migration_entries = await _start_migration(
            paths,
            engine,
            context,
            record=record,
            layout_root=layout_root,
            product=product,
            workspace=workspace,
            data=data,
        )
        try:
            (
                reports,
                service_reports,
                forwarder_report,
            ) = await _start_existing_container(
                paths,
                engine,
                services,
                context,
                record=record,
                layout_root=layout_root,
                product=product,
                workspace=workspace,
                settings=settings,
                container_id=own.id,
            )
        except HubRefusal as exc:
            if exc.reason is ReasonName.HIDDEN_PATH_UNSAFE:
                raise OperationLeftInterrupted(
                    exc.reason,
                    str(exc),
                    container=own.id,
                    path=str(exc.concerns.get("path")),
                    product=product,
                    workspace=workspace,
                ) from exc
            raise
    result: StartResultJson = {
        "boundaryState": BoundaryState.RUNNING,
        "container": own.id,
        "created": False,
        "prepared": True,
        "startCommands": reports,
        "repeated": True,
        "services": service_reports,
        "forwarder": forwarder_report,
        "remoteMigration": migration_entries,
    }
    return typing.cast(JsonObject, result)


async def _run_start(
    paths: HubPaths,
    engine: ContainerEngine,
    services: ProductServices,
    context: OperationContext,
    _params: JsonObject,
) -> JsonObject:
    product, workspace = _target(context)
    data = read_product_data(paths, product)
    if data is None:
        raise HubRefusal(
            ReasonName.CONTAINER_SETTINGS_MISSING,
            f"Product {product} has no container settings; re-confirm it",
            product=product,
        )
    layout_root = data.layout_root
    record = check_lifecycle(paths, product, workspace, layout_root)
    settings = data.definition.container
    if settings is None:
        raise HubRefusal(
            ReasonName.CONTAINER_SETTINGS_MISSING,
            f"Product {product} has no container settings; re-confirm it",
            product=product,
            workspace=workspace,
        )
    wrapper = layout_root / product / workspace
    observation = await observe(engine, paths, record, layout_root)
    if observation.state is BoundaryState.UNOBSERVABLE:
        raise HubRefusal(
            ReasonName.ENGINE_UNOBSERVABLE,
            f"Boundary of {product}/{workspace} is unobservable",
            product=product,
            workspace=workspace,
        )
    for foreign in observation.foreign:
        if state_of(foreign.status) is BoundaryState.RUNNING:
            raise HubRefusal(
                ReasonName.FOREIGN_BOUNDARY,
                f"Foreign boundary {foreign.name} ({foreign.id}) is running",
                container=foreign.id,
                product=product,
                workspace=workspace,
            )
    if context.cleared:
        return await _run_start_repeat(
            paths,
            engine,
            services,
            context,
            record=record,
            layout_root=layout_root,
            product=product,
            workspace=workspace,
            settings=settings,
            product_digest=data.definition_digest,
            data=data,
        )
    if observation.own_state is BoundaryState.PARTLY_STOPPED:
        raise HubRefusal(
            ReasonName.BOUNDARY_PARTLY_STOPPED,
            f"Boundary of {product}/{workspace} is partly stopped",
            boundaryState=observation.own_state.value,
            product=product,
            workspace=workspace,
        )
    if observation.own is not None and observation.own_state is BoundaryState.RUNNING:
        prepared = (
            record.container is not None
            and record.container.prepare is PrepareState.COMPLETED
        )
        service_reports, forwarder_report = await _services_fields(
            services,
            product,
            workspace,
            record.container.project
            if record.container is not None
            else project_name(product, workspace),
        )
        result: StartResultJson = {
            "boundaryState": BoundaryState.RUNNING,
            "container": observation.own.id,
            "created": False,
            "prepared": prepared,
            "startCommands": [],
            "repeated": bool(context.cleared),
            "services": service_reports,
            "forwarder": forwarder_report,
            "remoteMigration": [],
        }
        return typing.cast(JsonObject, result)
    if observation.leftover:
        leftover = observation.leftover[0]
        raise HubRefusal(
            ReasonName.CONTAINER_LEFTOVER,
            f"Leftover container {leftover.name} ({leftover.id}) in the project",
            container=leftover.id,
            product=product,
            workspace=workspace,
        )
    env = command_environment(wrapper, layout_root)
    if observation.own is not None:
        assert record.container is not None
        refusal = _out_of_date_refusal(paths, record, layout_root, settings)
        if refusal is not None:
            raise refusal
        if record.container.prepare is not PrepareState.COMPLETED:
            raise HubRefusal(
                ReasonName.BOUNDARY_OUT_OF_DATE,
                "Boundary container is not prepared",
                change="definition",
                product=product,
                workspace=workspace,
            )
        migration_entries = await _start_migration(
            paths,
            engine,
            context,
            record=record,
            layout_root=layout_root,
            product=product,
            workspace=workspace,
            data=data,
        )
        reports, service_reports, forwarder_report = await _start_existing_container(
            paths,
            engine,
            services,
            context,
            record=record,
            layout_root=layout_root,
            product=product,
            workspace=workspace,
            settings=settings,
            container_id=observation.own.id,
        )
        result: StartResultJson = {
            "boundaryState": BoundaryState.RUNNING,
            "container": observation.own.id,
            "created": False,
            "prepared": True,
            "startCommands": reports,
            "repeated": bool(context.cleared),
            "services": service_reports,
            "forwarder": forwarder_report,
            "remoteMigration": migration_entries,
        }
        return typing.cast(JsonObject, result)
    migration_entries = await _start_migration(
        paths,
        engine,
        context,
        record=record,
        layout_root=layout_root,
        product=product,
        workspace=workspace,
        data=data,
    )
    container_id, container_record, _prepare_reports = await _create_and_prepare(
        paths,
        engine,
        context,
        record=record,
        layout_root=layout_root,
        product=product,
        workspace=workspace,
        settings=settings,
        product_digest=data.definition_digest,
    )
    service_reports, forwarder_report = await _services_fields(
        services, product, workspace, container_record.project
    )
    reports = await _run_start_commands(
        engine,
        container_id,
        settings.start,
        user=settings.user,
        workdir=os.fspath(wrapper / "source"),
        env=env,
    )
    result: StartResultJson = {
        "boundaryState": BoundaryState.RUNNING,
        "container": container_id,
        "created": True,
        "prepared": True,
        "startCommands": reports,
        "repeated": bool(context.cleared),
        "services": service_reports,
        "forwarder": forwarder_report,
        "remoteMigration": migration_entries,
    }
    return typing.cast(JsonObject, result)


def start_spec(
    paths: HubPaths, engine: ContainerEngine, services: ProductServices
) -> OperationSpec:
    """The start operation over one workspace's container."""

    async def run(context: OperationContext, params: JsonObject) -> JsonObject:
        return await _run_start(paths, engine, services, context, params)

    return OperationSpec(
        name="start",
        scope=OperationScope.WORKSPACE,
        time_bound_s=7200.0,
        if_server_dies=IfServerDies.INTERRUPTED,
        may_clear=lambda state: state.operation == "start",
        requires_registered_product=True,
        exempt_from_ownership=False,
        allowed_outside_version_range=False,
        initial_workspace_exclusion=False,
        run=run,
    )


async def _final_stop(
    engine: ContainerEngine, container_id: str, product: str, workspace: str
) -> None:
    """Recreate's final stop: a failure is a plain stop-failed refusal."""
    try:
        await engine.stop(container_id, STOP_GRACE_S)
        after = await engine.inspect(container_id)
    except (EngineUnavailable, EngineCommandFailed) as exc:
        raise HubRefusal(
            ReasonName.STOP_FAILED,
            f"Final stop of container {container_id} failed: {exc}",
            container=container_id,
            product=product,
            workspace=workspace,
        ) from exc
    if after is not None and after.status not in (
        ContainerStatus.CREATED,
        ContainerStatus.EXITED,
    ):
        raise HubRefusal(
            ReasonName.STOP_FAILED,
            f"Container {container_id} is still {state_of(after.status).value} after stop",
            container=container_id,
            boundaryState=state_of(after.status).value,
            product=product,
            workspace=workspace,
        )


async def _recreate_create_and_stop(
    paths: HubPaths,
    engine: ContainerEngine,
    context: OperationContext,
    *,
    record: WorkspaceRecord,
    layout_root: Path,
    product: str,
    workspace: str,
    settings: typing.Any,
    product_digest: str,
) -> JsonObject:
    container_id, container_record, reports = await _create_and_prepare(
        paths,
        engine,
        context,
        record=record,
        layout_root=layout_root,
        product=product,
        workspace=workspace,
        settings=settings,
        product_digest=product_digest,
    )
    await _final_stop(engine, container_id, product, workspace)
    result: RecreateResultJson = {
        "boundaryState": BoundaryState.STOPPED,
        "container": container_id,
        "imageId": container_record.image_id or "",
        "repoDigest": container_record.repo_digest,
        "prepareCommands": reports,
    }
    return typing.cast(JsonObject, result)


async def _run_recreate(
    paths: HubPaths,
    engine: ContainerEngine,
    context: OperationContext,
    params: JsonObject,
) -> JsonObject:
    product, workspace = _target(context)
    data = read_product_data(paths, product)
    if data is None:
        raise HubRefusal(
            ReasonName.CONTAINER_SETTINGS_MISSING,
            f"Product {product} has no container settings; re-confirm it",
            product=product,
        )
    layout_root = data.layout_root
    record = check_lifecycle(paths, product, workspace, layout_root)
    if not context.cleared and params.get("layerLossAcknowledged") is not True:
        raise HubRefusal(
            ReasonName.RECREATE_NOT_ACKNOWLEDGED,
            "Recreating loses the container layer: the caller must acknowledge the layer loss",
            product=product,
            workspace=workspace,
        )
    settings = data.definition.container
    if settings is None:
        raise HubRefusal(
            ReasonName.CONTAINER_SETTINGS_MISSING,
            f"Product {product} has no container settings; re-confirm it",
            product=product,
            workspace=workspace,
        )
    observation = await observe(engine, paths, record, layout_root)
    if observation.state is BoundaryState.UNOBSERVABLE and not context.cleared:
        raise HubRefusal(
            ReasonName.ENGINE_UNOBSERVABLE,
            f"Boundary of {product}/{workspace} is unobservable",
            product=product,
            workspace=workspace,
        )
    if context.cleared:
        return await _run_recreate_repeat(
            paths,
            engine,
            context,
            record=record,
            layout_root=layout_root,
            product=product,
            workspace=workspace,
            settings=settings,
            product_digest=data.definition_digest,
            observation=observation,
        )
    for foreign in observation.foreign:
        if state_of(foreign.status) is BoundaryState.RUNNING:
            raise HubRefusal(
                ReasonName.FOREIGN_BOUNDARY,
                f"Foreign boundary {foreign.name} ({foreign.id}) is running",
                container=foreign.id,
                product=product,
                workspace=workspace,
            )
    if observation.own is not None and observation.own_state in (
        BoundaryState.RUNNING,
        BoundaryState.PARTLY_STOPPED,
    ):
        raise HubRefusal(
            ReasonName.BOUNDARY_NOT_STOPPED,
            f"Boundary of {product}/{workspace} is {observation.own_state.value}",
            boundaryState=observation.own_state.value,
            product=product,
            workspace=workspace,
        )
    if observation.leftover:
        leftover = observation.leftover[0]
        raise HubRefusal(
            ReasonName.CONTAINER_LEFTOVER,
            f"Leftover container {leftover.name} ({leftover.id}) in the project",
            container=leftover.id,
            product=product,
            workspace=workspace,
        )
    if observation.own is not None:
        assert record.container is not None
        pending = dataclasses.replace(
            record.container, prepare=PrepareState.PENDING, prepared_at=None
        )
        write_workspace_record(paths, dataclasses.replace(record, container=pending))
        try:
            await engine.remove(observation.own.id)
        except (EngineUnavailable, EngineCommandFailed) as exc:
            raise OperationLeftInterrupted(
                ReasonName.START_FAILED,
                f"Removing old container {observation.own.id} was interrupted: {exc}",
                container=observation.own.id,
                product=product,
                workspace=workspace,
            ) from exc
        record = read_workspace_record(paths, product, workspace) or record
    return await _recreate_create_and_stop(
        paths,
        engine,
        context,
        record=record,
        layout_root=layout_root,
        product=product,
        workspace=workspace,
        settings=settings,
        product_digest=data.definition_digest,
    )


async def _run_recreate_repeat(
    paths: HubPaths,
    engine: ContainerEngine,
    context: OperationContext,
    *,
    record: WorkspaceRecord,
    layout_root: Path,
    product: str,
    workspace: str,
    settings: typing.Any,
    product_digest: str,
    observation: Observation,
) -> JsonObject:
    if observation.state is BoundaryState.UNOBSERVABLE:
        raise HubRefusal(
            ReasonName.ENGINE_UNOBSERVABLE,
            f"Boundary of {product}/{workspace} is unobservable",
            product=product,
            workspace=workspace,
        )
    for foreign in observation.foreign:
        if state_of(foreign.status) is BoundaryState.RUNNING:
            raise HubRefusal(
                ReasonName.FOREIGN_BOUNDARY,
                f"Foreign boundary {foreign.name} ({foreign.id}) is running",
                container=foreign.id,
                product=product,
                workspace=workspace,
            )
    async with targets.hold_window(paths, engine):
        pass
    own = observation.own
    completed = (
        own is not None
        and record.container is not None
        and record.container.container_id == own.id
        and record.container.prepare is PrepareState.COMPLETED
    )
    if own is not None and not completed:
        await _remove_for_repeat(engine, own.id, own.status, product, workspace)
        for leftover in observation.leftover:
            await _remove_for_repeat(
                engine, leftover.id, leftover.status, product, workspace
            )
        return await _recreate_create_and_stop(
            paths,
            engine,
            context,
            record=record,
            layout_root=layout_root,
            product=product,
            workspace=workspace,
            settings=settings,
            product_digest=product_digest,
        )
    if own is None:
        for leftover in observation.leftover:
            await _remove_for_repeat(
                engine, leftover.id, leftover.status, product, workspace
            )
        return await _recreate_create_and_stop(
            paths,
            engine,
            context,
            record=record,
            layout_root=layout_root,
            product=product,
            workspace=workspace,
            settings=settings,
            product_digest=product_digest,
        )
    # Branch (c): completed container - stop when not stopped, nothing else.
    assert record.container is not None
    if observation.own_state is not BoundaryState.STOPPED:
        await _final_stop(engine, own.id, product, workspace)
    result: RecreateResultJson = {
        "boundaryState": BoundaryState.STOPPED,
        "container": own.id,
        "imageId": record.container.image_id or "",
        "repoDigest": record.container.repo_digest,
        "prepareCommands": [],
    }
    return typing.cast(JsonObject, result)


def recreate_spec(paths: HubPaths, engine: ContainerEngine) -> OperationSpec:
    """The recreate operation over one workspace's container."""

    async def run(context: OperationContext, params: JsonObject) -> JsonObject:
        return await _run_recreate(paths, engine, context, params)

    return OperationSpec(
        name="recreate",
        scope=OperationScope.WORKSPACE,
        time_bound_s=7200.0,
        if_server_dies=IfServerDies.INTERRUPTED,
        may_clear=lambda state: state.operation == "recreate",
        requires_registered_product=True,
        exempt_from_ownership=False,
        allowed_outside_version_range=False,
        initial_workspace_exclusion=False,
        run=run,
    )


def migrate_remote_spec(paths: HubPaths, engine: ContainerEngine) -> OperationSpec:
    """The migrate_remote operation over one workspace's clones."""

    async def run(context: OperationContext, _params: JsonObject) -> JsonObject:
        return await remote_migration.run_migrate_remote(paths, engine, context)

    return OperationSpec(
        name="migrate_remote",
        scope=OperationScope.WORKSPACE,
        time_bound_s=900.0,
        if_server_dies=IfServerDies.DISCARDED,
        may_clear=lambda state: False,
        requires_registered_product=True,
        exempt_from_ownership=False,
        allowed_outside_version_range=False,
        initial_workspace_exclusion=False,
        run=run,
    )


def boundary_specs(paths: HubPaths, engine: ContainerEngine) -> list[OperationSpec]:
    """Every boundary operation."""
    services = ProductServices(paths, engine)
    return [
        start_spec(paths, engine, services),
        stop_spec(paths, engine, services),
        recreate_spec(paths, engine),
        migrate_remote_spec(paths, engine),
        *services_specs(paths, engine, services),
    ]
