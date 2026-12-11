"""
API to manage ERs: start, stop, restart.
"""

import asyncio
import collections.abc
import concurrent.futures
import contextlib
import dataclasses
import functools
import json
import os
import shutil
import time
import typing
from pathlib import Path

from loguru import logger

import finecode_jsonrpc as jsonrpc_client
from finecode import telemetry
from finecode.wm_server import context, domain, domain_helpers, errors, host_pressure
from finecode.wm_server.config import collect_actions, config_models, read_configs
from finecode.wm_server.runner import (
    _internal_client_api,
    _internal_client_types,
    apply_workspace_edit_bridge,
    elicitation_bridge,
    finecode_cmd,
    knowledge_bridge,
    preset_resolution,
    run_dispatch_bridge,
    runner_client,
    runner_counts,
    wm_bridge,
)
from finecode.wm_server.runner import (
    stream_completion as runner_streams,
)
from finecode_common import env_layout, workspace_environment
from finecode_jsonrpc import _io_thread

project_changed_callback: (
    typing.Callable[[domain.Project], collections.abc.Coroutine[None, None, None]]
    | None
) = None
# get_document: typing.Callable[[], collections.abc.Coroutine] | None = None
start_debug_session: typing.Callable[[int], collections.abc.Coroutine] | None = None

# reexport
RunnerFailedToStart = jsonrpc_client.ServerFailedToStart
ServerConfigurationError = config_models.ConfigurationError

# The ER reports this when its installed distributions no longer match the
# configuration it was handed — a dependency added to pyproject.toml without
# reinstalling the environment, typically.
_ENV_REINSTALL_NEEDED_ERROR_CODE = -32001

SLOW_START_WARN_SEC: typing.Final = 10.0


# Back-channel methods an INITIALIZING runner can receive (ADR-0100). A
# *yielding* method's handler can wait on a runner, the process budget,
# knowledge extraction or a human; if the runner holding the startup slot
# receives such a request, the slot is released before the handler runs so the
# wait can be served by another task. A *neutral* method's handler awaits none
# of those — it is a synchronous ws_context read, a local publish, or an RPC to
# its own runner — so it passes through without yielding. An unclassified
# registration fails open at runtime (yield + WARNING): a missed classification
# widens the gate rather than crashing every start, and the classification
# itself is asserted in the test suite (AC3). The ER's own `updateConfig` calls
# only neutral methods, so the normal start path never yields (R-2).
_STARTUP_SLOT_YIELDING_METHODS: typing.Final[frozenset[str]] = frozenset(
    {
        # ER→WM action dispatch: starts/queues another runner, leases budget.
        _internal_client_types.RUN_ACTION_IN_PROJECT,
        _internal_client_types.RUN_ACTION_IN_WORKSPACE,
        _internal_client_types.LEASE_PROCESS_BUDGET,
        # Subaction resolution may run a one-shot metadata dump, which takes a startup slot.
        _internal_client_types.GET_ACTIONS_FOR_PARENT,
        # Knowledge extraction runs the DAG and awaits its I/O.
        _internal_client_types.KNOWLEDGE_REGISTER_SCHEMA,
        _internal_client_types.KNOWLEDGE_QUERY,
        _internal_client_types.KNOWLEDGE_RECORDS,
        # Waits on the editor connection / on a human.
        _internal_client_types.WORKSPACE_APPLY_EDIT,
        _internal_client_types.ELICIT,
        # Resolves every project on demand: can wait on ER starts.
        _internal_client_types.LIST_WORKSPACE_ACTIONS,
    }
)
_STARTUP_SLOT_NEUTRAL_METHODS: typing.Final[frozenset[str]] = frozenset(
    {
        # Synchronous ws_context read: awaits no runner start, event, lease or human.
        _internal_client_types.PROJECT_RAW_CONFIG_GET,
        # Synchronous ws_context read: awaits no runner start, event, lease or human.
        _internal_client_types.WORKSPACE_PACKAGES_GET,
        # Synchronous ws_context read: awaits no runner start, event, lease or human.
        _internal_client_types.WORKSPACE_EXTRA_SELECTION_GET,
        # Synchronous ws_context read: awaits no runner start, event, lease or human.
        _internal_client_types.WORKSPACE_PROJECT_PATHS_GET,
        # Synchronous ws_context read: awaits no runner start, event, lease or human.
        _internal_client_types.WORKSPACE_ROOT_GET,
        # Synchronous ws_context read: awaits no runner start, event, lease or human.
        _internal_client_types.PROJECT_DECLARES_ACTION,
        # Releases a lease (no wait) and RPCs only its own runner.
        _internal_client_types.RELEASE_PROCESS_BUDGET,
        # Drops one delegated call's forwarding state (no wait on any runner).
        _internal_client_types.RELEASE_DELEGATED_CALL,
        # Local publish (progress/partial-result): awaits nothing.
        _internal_client_types.PROGRESS,
        # Local notify to connected clients: fire-and-forget, awaits nothing.
        _internal_client_types.ER_USER_MESSAGE,
        # Feeds the local log-delivery pipeline: awaits nothing.
        _internal_client_types.ER_LOG_RECORDS,
        # Synchronous dict read: answers from the origin registry and the
        # client's declared capabilities, waits on nothing.
        _internal_client_types.ELICIT_AVAILABILITY,
    }
)


def _yield_startup_slot(
    runner: runner_client.ExtensionRunnerInfo,
    method: str,
    *,
    classified: bool,
) -> None:
    """Release *runner*'s startup slot once, if it still holds one (ADR-0100).

    Called on entry of a yielding (or unclassified) back-channel handler while
    the runner is starting. The release is idempotent and the handle is cleared
    here, so the slot is yielded at most once per start — the context-manager
    exit afterwards is a no-op. An unclassified method is the fail-open default:
    it yields like a classified one and warns, because a missed classification
    must widen the gate rather than deadlock a start.
    """
    if runner.startup_slot_release is None:
        return
    runner.startup_slot_release()
    runner.startup_slot_release = None
    if classified:
        logger.debug(f"startup slot yielded by {runner.readable_id} on {method}")
    else:
        logger.warning(
            "startup slot yielded by"
            f" {runner.readable_id} on unclassified method {method}"
        )


class _StartupSlot:
    """Async context manager over ``er_startup_semaphore`` with idempotent release.

    The slot is held from just before the first ER RPC until the runner reaches
    RUNNING (ADR-0100). ``release()`` may be called early by a back-channel
    yield (see ``_yield_startup_slot``); it is idempotent, so that early call
    and the context-manager exit cannot double-release the semaphore —
    ``asyncio.Semaphore`` raises on an over-release, and a silent double release
    would raise the effective cap.
    """

    def __init__(
        self,
        semaphore: asyncio.Semaphore,
        *,
        runner: runner_client.ExtensionRunnerInfo | None = None,
        on_queued: collections.abc.Callable[[], None] | None = None,
    ) -> None:
        self._semaphore = semaphore
        self._released = False
        self._runner = runner
        self._on_queued = on_queued

    async def __aenter__(self) -> typing.Self:
        queued = self._runner is not None and self._semaphore.locked()
        try:
            if queued:
                assert self._runner is not None
                self._runner.awaiting_startup_slot = True
                if self._on_queued is not None:
                    self._on_queued()
            await self._semaphore.acquire()
        finally:
            if queued:
                assert self._runner is not None
                self._runner.awaiting_startup_slot = False
        self._released = False
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.release()

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._semaphore.release()


def _make_runner_client(
    runner: runner_client.ExtensionRunnerInfo,
) -> jsonrpc_client.JsonRpcClient:
    """Build the JSON-RPC client for *runner*'s start attempt.

    ``_start_runner`` attaches it before the startup slot is acquired (ADR-0097):
    a shutdown sweep or abandon that force-kills a *queued* runner sets the kill
    latch on this unspawned client, and ``_spawn_and_record`` honours it once the
    process exists. A runner with ``client is None`` is invisible to that sweep,
    so a start granted after the sweep would spawn an ER nothing kills.
    """
    return jsonrpc_client.JsonRpcClient(
        message_types=_internal_client_types.METHOD_TO_TYPES,
        readable_id=runner.readable_id,
        tracing=telemetry.JsonRpcTracingHooks(),
        hop_observer=telemetry.hop_observer(),
        kill_descendant_groups=True,
    )


class EnvironmentOutOfDateError(RunnerFailedToStart):
    """The runner's environment no longer satisfies its configuration.

    A subclass so that every ``except RunnerFailedToStart`` — including the
    auto-repair path — keeps catching it, while a caller that reports the
    failure can name the environment command that fixes it rather than
    surfacing an import error.

    Carries ``env_name`` because the command that fixes it names one: a caller
    that recovers a whole project has no single environment of its own to put
    there, and the one that went stale is known only here.
    """

    def __init__(self, message: str, env_name: str | None = None) -> None:
        super().__init__(message)
        self.env_name = env_name


class ProjectsFailedToResolve(RunnerFailedToStart):
    """Several projects failed to start in one batch.

    A subclass of ``RunnerFailedToStart`` so every existing handler — the
    auto-repair path included — keeps catching it, while a caller that
    resolves projects on demand can attribute the failure to the individual
    projects (``per_project``) instead of only getting one aggregate message.
    A single-project call raises its recorded exception object directly rather
    than this wrapper, so single-path callers see the same exception types as
    before.
    """

    def __init__(
        self,
        per_project: dict[Path, Exception],
        message: str | None = None,
    ) -> None:
        self.per_project = per_project
        if message is None:
            message = "Failed to start runner(s) for: " + "; ".join(
                _exception_message(exc) for exc in per_project.values()
            )
        super().__init__(message)


def _exception_message(exc: Exception) -> str:
    """The human-readable reason behind a recorded start failure."""
    return getattr(exc, "message", None) or str(exc) or repr(exc)


@dataclasses.dataclass(frozen=True)
class BatchHold:
    """Identity of one batch start covering a set of projects."""

    batch_id: int


@dataclasses.dataclass(frozen=True)
class RestartAbandoned:
    """Marks a call that may restart an abandoned start.

    ``None`` (as a ``batch`` value) is the lazy wrapper or a file-routed
    check, held back by every batch covering the project. A hold is that
    batch's own dev_workspace start.
    """

    batch: BatchHold | None


class AbandonedRestartFailed(RunnerFailedToStart):
    """A restart of an abandoned start failed.

    ``message`` equals the failed start's ``message``; ``__cause__`` is that
    failure. The lazy wrapper re-raises it without repair.
    """


def abandoned_start_restartable(
    runner: runner_client.ExtensionRunnerInfo,
    ws_context: context.WorkspaceContext,
    *,
    batch: BatchHold | None,
) -> bool:
    """Whether *runner* may be restarted as an abandoned start.

    True exactly when the runner is ``FAILED`` with
    ``restartable_after_abandon``, no process of its start can still be
    alive (``client is None`` or ``client.server_process_gone``), and — for
    a ``dev_workspace`` runner — every batch hold covering the project
    belongs to *batch* (no hold at all when *batch* is ``None``). Holds
    never apply to other envs. The unexpected-exit budget is not part of
    this predicate: it is refused in ``get_or_start_runner`` with the budget
    message.
    """
    if runner.status is not runner_client.RunnerStatus.FAILED:
        return False
    if not runner.restartable_after_abandon:
        return False
    if runner.client is not None and not runner.client.server_process_gone:
        return False
    if runner.env_name == "dev_workspace":
        holds = ws_context.batch_holds.get(runner.working_dir_path, {})
        if batch is None:
            return len(holds) == 0
        return all(bid == batch.batch_id for bid in holds)
    return True


@contextlib.contextmanager
def hold_batch(
    projects: collections.abc.Sequence[domain.Project],
    ws_context: context.WorkspaceContext,
    batch: BatchHold | None,
) -> collections.abc.Generator[BatchHold, None, None]:
    """Hold *projects* for a batch start, joining *batch* when given.

    With ``batch=None`` opens a new hold and yields it; with a hold joins
    that hold and yields it. The hold lasts until the batch has returned,
    raised or been cancelled. Identity travels only through the explicit
    ``batch`` argument — never a contextvar, whose copied contexts would
    leak the id into unrelated tasks spawned mid-batch.
    """
    if batch is None:
        hold = BatchHold(batch_id=ws_context.next_batch_id)
        ws_context.next_batch_id += 1
    else:
        hold = batch
    project_list = list(projects)
    logger.trace(
        f"Batch hold {hold.batch_id} opened for {len(project_list)} project(s)"
    )
    for project in project_list:
        counts = ws_context.batch_holds.setdefault(project.dir_path, {})
        counts[hold.batch_id] = counts.get(hold.batch_id, 0) + 1
    try:
        yield hold
    finally:
        for project in project_list:
            counts = ws_context.batch_holds.get(project.dir_path)
            if counts is None:
                continue
            remaining = counts.get(hold.batch_id, 0) - 1
            if remaining <= 0:
                counts.pop(hold.batch_id, None)
            else:
                counts[hold.batch_id] = remaining
            if not counts:
                ws_context.batch_holds.pop(project.dir_path, None)
        logger.trace(f"Batch hold {hold.batch_id} released")


def crashed_before_port(exc: BaseException) -> bool:
    """True when the ``__cause__`` chain contains a ``ServerExitedBeforePort``.

    Follows ``__cause__`` only, not ``__context__``: the ``raise ... from`` at
    the spawn site sets ``__cause__``, and following implicit context could
    match an unrelated earlier ``ServerExitedBeforePort``. Bounded by a
    seen-set against a cyclic chain.
    """
    seen: set[int] = set()
    cause = exc.__cause__
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, jsonrpc_client.ServerExitedBeforePort):
            return True
        cause = cause.__cause__
    return False


async def notify_project_changed(project: domain.Project) -> None:
    if project_changed_callback is not None:
        await project_changed_callback(project)


def handle_er_log_records(
    runner: runner_client.ExtensionRunnerInfo, params: dict
) -> None:
    """Tag source and feed ER records into the Phase-1 delivery pipeline.

    Runs on the loop thread (feature callback), so delivery is safe. Redaction
    happens in the bridge implementation, at the WM boundary.
    """
    bridge = wm_bridge.handlers()
    source = f"runner:{runner.env_name}@{runner.working_dir_path.name}"
    for r in (params or {}).get("records", []):
        bridge.deliver_er_log_record(
            source=source,
            timestamp=r.get("timestamp", 0.0),
            level=r.get("level", "INFO"),
            group=r.get("group", ""),
            message=r.get("message", ""),
        )


async def _apply_workspace_edit(
    params: _internal_client_types.ApplyWorkspaceEditParams,
):
    """Forward an ER's apply-edit request to the editor, preserving array order.

    ``documentChanges`` is ordered and re-ordering it changes what it means, so
    the mixed create/rename/delete/text-edit array is passed through exactly as
    it arrived. An operation the editor cannot perform fails the request with
    an explicit error rather than being dropped: this direction has a caller
    waiting on a result.
    """
    bridge = apply_workspace_edit_bridge.handlers()
    if bridge is None:
        raise errors.InternalError(
            "No editor connection is installed, so workspace/applyEdit cannot be answered"
        )

    supported = bridge.supported_resource_operations()
    for change in params.edit.document_changes or []:
        if (
            isinstance(
                change,
                (
                    _internal_client_types.CreateFile,
                    _internal_client_types.RenameFile,
                    _internal_client_types.DeleteFile,
                ),
            )
            and change.kind not in supported
        ):
            raise errors.InternalError(
                f"the editor cannot perform the {change.kind!r} operation"
            )

    return await bridge.apply_workspace_edit(params)


async def handle_elicit(
    params: _internal_client_types.ElicitParams,
) -> _internal_client_types.ElicitResult:
    """Serve ``finecode/elicit`` (ER → WM → the run's originating client).

    The addressee is resolved from the run the ER names, which is the run id
    the WM handed it at dispatch. A run with no recorded origin — one
    dispatched through a path that never held a client, or named by an ER
    too old to send one — is told at once that nobody could be asked, rather
    than waiting out a deadline for a client that was never listening.

    A run that fans out across the workspace resolves just as exactly: the
    nested dispatch inherits the calling run's connection, and the run it
    mints is bound to that same client, so which project the asking ER
    happens to serve never enters into it.
    """
    installed = elicitation_bridge.handlers()
    if installed is None:
        raise errors.InternalError(
            "This WM has no client-connection layer installed, so it cannot "
            "put a question to anyone."
        )
    origin = elicitation_bridge.originating_client_for_run(params.run_id)
    raw_default = params.default
    default: str | None = raw_default if isinstance(raw_default, str) else None
    preselected: list[str] | None = None
    if isinstance(raw_default, list) and all(
        isinstance(entry, str) for entry in raw_default
    ):
        preselected = list(raw_default)
    answer = await installed.elicit(
        message=params.message,
        options=list(params.options),
        default=default,
        timeout_sec=params.timeout_sec,
        run_writer_key=origin,
        run_id=params.run_id,
        kind=params.kind,
        multiline=params.multiline,
        initial_value=params.initial_value,
        placeholder=params.placeholder,
        descriptions=params.descriptions,
        preselected=preselected,
    )
    return _internal_client_types.ElicitResult(
        outcome=answer.get("outcome", "unavailable"),
        value=answer.get("value"),
        values=answer.get("values"),
    )


def abandon_elicit(request_task: asyncio.Task[typing.Any]) -> None:
    """The ER cancelled its ``finecode/elicit``: withdraw the question."""
    installed = elicitation_bridge.handlers()
    if installed is not None:
        installed.abandon(request_task=request_task)


async def lease_for_runner(
    ws_context: context.WorkspaceContext,
    runner: runner_client.ExtensionRunnerInfo,
    params: _internal_client_types.LeaseProcessBudgetParams,
) -> _internal_client_types.LeaseProcessBudgetResult:
    """Lease process-budget slots for one unit of work in this ER (ADR-0090)."""
    lease = await ws_context.process_budget.lease(
        runner_id=runner.readable_id,
        requested=params.requested,
        nested=params.nested,
    )
    action: object = "?"
    project: object = "?"
    if params.run_id is not None:
        for runs in ws_context.in_flight_runs.values():
            run = runs.get(params.run_id)
            if run is None:
                continue
            action = run.action_name
            project = run.project_path
            break
    logger.debug(
        f"Process budget lease run={params.run_id} action={action} "
        f"project={project} requested={params.requested} nested={params.nested} "
        f"granted={lease.granted} "
        f"in_use={ws_context.process_budget.granted}/{ws_context.process_budget.size}"
    )
    return _internal_client_types.LeaseProcessBudgetResult(
        lease_id=lease.lease_id, granted=lease.granted
    )


def admit_runner_progress(
    runner: runner_client.ExtensionRunnerInfo,
    params: _internal_client_types.ProgressParams,
) -> None:
    """Synchronous $/progress admission.

    Runs inline on the dispatching loop with only the existing minimal decode
    and routing: encoded-JSON parse failures keep their logged drop, and the
    decoded value routes by the existing begin/report/end test. Each matching
    service subscription admits the value into its own stream without running
    service callbacks; the legacy publishers stay available for existing
    listeners. Failures are caught per target so one failing subscriber cannot
    skip the rest. Registered via ``feature_sync``, bypassing ``_register``'s
    async wrapper only for this neutral stream method; ``$/progress`` keeps
    its startup-slot neutral classification.
    """
    logger.debug(
        f"Got progress from runner {runner.readable_id} for token: {params.token}"
    )
    try:
        result_value = json.loads(typing.cast(str, params.value))
    except json.JSONDecodeError as exception:
        logger.error(f"Failed to decode partial result value json: {exception}")
        return

    if isinstance(result_value, dict) and result_value.get("type") in (
        "begin",
        "report",
        "end",
    ):
        channel = runner_streams.StreamChannel.PROGRESS
        try:
            runner.progress_notifications.publish(
                domain.ProgressNotification(token=params.token, value=result_value)
            )
        except Exception as exception:
            logger.warning(
                f"Legacy progress publication failed for token {params.token}:"
                f" {exception} | {runner.readable_id}"
            )
    else:
        channel = runner_streams.StreamChannel.PARTIAL
        try:
            runner.partial_results.publish(
                domain.PartialResult(token=params.token, value=result_value)
            )
        except Exception as exception:
            logger.warning(
                f"Legacy partial publication failed for token {params.token}:"
                f" {exception} | {runner.readable_id}"
            )
    for subscription in runner.stream_registry.matching(channel, params.token):
        try:
            subscription.admit(result_value)
        except Exception as exception:
            logger.warning(
                f"Stream {channel.name} admission failed for token {params.token}:"
                f" {exception} | {runner.readable_id}"
            )


async def _start_extension_runner_process(
    runner: runner_client.ExtensionRunnerInfo,
    ws_context: context.WorkspaceContext,
    debug: bool = False,
) -> None:
    try:
        if runner.cmd_override:
            python_cmd = runner.cmd_override
        else:
            python_cmd = finecode_cmd.get_python_cmd(
                runner.working_dir_path, runner.env_name
            )
    except ValueError as exception:
        if isinstance(exception, finecode_cmd.VenvRelocatedError):
            # The venv exists but was created at a different (now stale) path — its
            # console scripts have broken shebangs. Reinstalling in place wouldn't
            # fix them (pip/uv skip already-satisfied packages), so wipe it and let
            # the NO_VENV auto-repair path below do a genuine from-scratch create.
            logger.warning(str(exception))
            await remove_runner_env(runner.working_dir_path, runner.env_name)

        try:
            runner.status = runner_client.RunnerStatus.NO_VENV
            await notify_project_changed(
                ws_context.ws_projects[runner.working_dir_path]
            )
        except KeyError:
            ...
        logger.error(
            f"Project {runner.working_dir_path} uses finecode, but env (venv) doesn't exist yet. Run `prepare_env` command to create it"
        )

        raise RunnerFailedToStart(
            f"Runner '{runner.readable_id}' failed to start"
        ) from exception

    if ws_context.runner_io_thread is None:
        logger.trace("Starting IO Thread")
        ws_context.runner_io_thread = _io_thread.AsyncIOThread()
        ws_context.runner_io_thread.start()

    _project = ws_context.ws_projects[runner.working_dir_path]
    _default_env_config = domain.EnvConfig(
        runner_config=domain.RunnerConfig(debug=False)
    )
    # `dev_workspace` runner is started before the project config is fully collected, so
    # `env_configs` are unavailable here for it; `defaultLevel` is applied later via
    # `update_runner_config`
    env_config = (
        _project.env_configs.get(runner.env_name, _default_env_config)
        if isinstance(_project, domain.CollectedProject)
        else _default_env_config
    )
    runner_config = env_config.runner_config

    log_level = runner_config.logging.default_level
    venv_dir_path = finecode_cmd.get_venv_dir_path(
        runner.working_dir_path, runner.env_name
    )
    process_args: list[str] = [
        f"--log-level={log_level}",
        f"--project-path={runner.working_dir_path.as_posix()}",
        f"--env-name={runner.env_name}",
        f"--venv-dir={venv_dir_path.as_posix()}",
    ]
    # A managed project serves its workspace wrapper to the ER so the launch
    # set derives from the wrapper, never from the inherited environment.
    managed = env_layout.find_layout(runner.working_dir_path)
    defined_environment: dict[str, str] | None = None
    if managed is not None:
        process_args.append(
            f"--workspace-wrapper={managed.layout_file.parent.as_posix()}"
        )
        try:
            defined_environment = workspace_environment.build_workspace_environment(
                managed.layout_file.parent
            )
        except workspace_environment.WorkspaceEnvironmentRefused as exc:
            raise RunnerFailedToStart(
                f"FineCode: workspace-environment: {exc.variable}: {exc.reason}"
            ) from exc
    if ws_context.wal_writer is not None:
        process_args.append("--wal")

    start_with_debug = debug or runner_config.debug
    if start_with_debug:
        process_args.append("--debug")
        debug_port_future = concurrent.futures.Future()
    else:
        debug_port_future = None

    client = runner.client
    assert (
        client is not None
    )  # attached by `_start_runner` before the startup slot (ADR-0097)

    try:
        await client.start(
            # Path normalizes the forward-slash .as_posix() form from
            # get_python_cmd / cmd_override to native separators (a no-op on
            # POSIX, required on Windows where forward slashes break the
            # console-script resolve). os.fspath gives back a str.
            server_cmd=[
                os.fspath(Path(python_cmd)),
                "-m",
                "finecode_extension_runner.cli",
                "start",
                *process_args,
            ],
            working_dir_path=runner.working_dir_path,
            io_thread=ws_context.runner_io_thread,
            debug_port_future=debug_port_future,
            connect=not start_with_debug,
            env=defined_environment,
        )
    except RunnerFailedToStart as exception:
        pressure = host_pressure.read_host_pressure()
        spawned_ago_ms = (
            "none"
            if client.startup_timeline.spawned_at is None
            else round((time.monotonic() - client.startup_timeline.spawned_at) * 1000)
        )
        logger.bind(**pressure.fields()).error(
            f"Runner {runner.readable_id} failed to start: {exception.message};"
            f" spawned_ago_ms={spawned_ago_ms}; host: {pressure.describe()}"
        )
        # client.start() may have already spawned the OS process (e.g. it timed
        # out waiting for the port handshake) — kill it now rather than leaving
        # it running unmanaged, since no status/attempt will ever revisit it.
        client.force_kill()
        await ws_context.process_budget.reclaim_for_runner(runner.readable_id)
        runner.status = runner_client.RunnerStatus.FAILED
        runner.initialized_event.set()
        raise

    timeline = client.startup_timeline
    if timeline.connected_at is not None and timeline.spawned_at is not None:
        spawn_to_output_ms = (
            None
            if timeline.first_output_at is None
            else round((timeline.first_output_at - timeline.spawned_at) * 1000)
        )
        spawn_to_port_ms = (
            None
            if timeline.port_line_at is None
            else round((timeline.port_line_at - timeline.spawned_at) * 1000)
        )
        spawn_to_connected_ms = round(
            (timeline.connected_at - timeline.spawned_at) * 1000
        )
        pressure = host_pressure.read_host_pressure()
        start_log = logger.bind(
            spawn_to_output_ms=spawn_to_output_ms,
            spawn_to_port_ms=spawn_to_port_ms,
            spawn_to_connected_ms=spawn_to_connected_ms,
            **pressure.fields(),
        )
        start_message = (
            f"Runner {runner.readable_id} start timeline:"
            f" {timeline.describe(time.monotonic())};"
            f" spawn_to_output_ms={spawn_to_output_ms if spawn_to_output_ms is not None else 'none'}"
            f" spawn_to_port_ms={spawn_to_port_ms if spawn_to_port_ms is not None else 'none'}"
            f" spawn_to_connected_ms={spawn_to_connected_ms};"
            f" host: {pressure.describe()}"
        )
        if spawn_to_connected_ms >= SLOW_START_WARN_SEC * 1000:
            start_log.warning(start_message)
        else:
            start_log.debug(start_message)

    if start_with_debug:
        assert debug_port_future is not None

        # avoid blocking main thread?
        debug_async_future = asyncio.wrap_future(future=debug_port_future)
        try:
            await asyncio.wait_for(debug_async_future, timeout=30)
        except TimeoutError as exception:
            client.force_kill()
            await ws_context.process_budget.reclaim_for_runner(runner.readable_id)
            runner.status = runner_client.RunnerStatus.FAILED
            runner.initialized_event.set()
            raise RunnerFailedToStart(
                f"Failed to get debugger port in 30 seconds: {runner.readable_id}"
            ) from exception

        debug_port = debug_async_future.result()
        logger.info(f"debug port: {debug_port}")

        if start_debug_session is not None:
            debug_params = {
                "name": "Python: WM",
                "type": "debugpy",
                "request": "attach",
                "connect": {"host": "localhost", "port": debug_port},
                "justMyCode": False,
                # "logToFile": True,
            }
            await start_debug_session(debug_params)

        try:
            await client.connect_to_server(
                io_thread=ws_context.runner_io_thread, timeout=None
            )
        except Exception as exception:  # TODO: analyze which can occur
            logger.error(
                f"Runner {runner.readable_id} failed to connect to server: {exception}"
            )
            client.force_kill()
            await ws_context.process_budget.reclaim_for_runner(runner.readable_id)
            runner.status = runner_client.RunnerStatus.FAILED
            runner.initialized_event.set()
            raise RunnerFailedToStart(str(exception)) from exception

    async def on_exit():
        logger.debug(f"Extension Runner {runner.readable_id} exited")
        was_live = runner.status in (
            runner_client.RunnerStatus.RUNNING,
            runner_client.RunnerStatus.REPAIRING,
        )
        if was_live:
            telemetry.er_running_dec(runner.env_name)
            _release_er_telemetry_setup(runner)
        runner.status = runner_client.RunnerStatus.EXITED
        if was_live and not runner.stopped_by_wm:
            _record_unexpected_exit(ws_context, runner)

        # A crashed runner cannot release its own leases, and a graceful one may
        # not have released every run that was in flight when the exit arrived;
        # reclaiming is idempotent, so it is safe on both paths (ADR-0090).
        await ws_context.process_budget.reclaim_for_runner(runner.readable_id)
        await notify_project_changed(
            ws_context.ws_projects[runner.working_dir_path]
        )  # TODO: fix

    runner.client.server_exit_callback = on_exit

    def _register(
        method: str,
        handler: collections.abc.Callable,
        *,
        on_peer_cancel: (
            collections.abc.Callable[[asyncio.Task[typing.Any]], None] | None
        ) = None,
        not_started_cancel_data: collections.abc.Mapping[str, object] | None = None,
        cancel_on_connection_loss: bool = False,
    ) -> None:
        """Register a back-channel handler, classified for the startup slot (ADR-0100).

        A yielding method's handler can wait on another runner, the process
        budget, knowledge extraction or a human; such requests only arrive from
        an ER while it is starting (its own updateConfig, or the lazy env wave
        of another run), so the started runner's slot must be yielded first or
        the wait deadlocks on it. Neutral methods pass through unwrapped.
        """
        is_neutral = method in _STARTUP_SLOT_NEUTRAL_METHODS
        is_yielding = method in _STARTUP_SLOT_YIELDING_METHODS

        async def _wrapped(params) -> typing.Any:
            if not is_neutral:
                _yield_startup_slot(
                    runner=runner, method=method, classified=is_yielding
                )
            return await handler(params)

        if on_peer_cancel is None:
            client.feature(
                method,
                _wrapped,
                not_started_cancel_data=not_started_cancel_data,
                cancel_on_connection_loss=cancel_on_connection_loss,
            )
        else:
            client.feature(
                method,
                _wrapped,
                on_peer_cancel=on_peer_cancel,
                not_started_cancel_data=not_started_cancel_data,
                cancel_on_connection_loss=cancel_on_connection_loss,
            )

    _register(_internal_client_types.WORKSPACE_APPLY_EDIT, _apply_workspace_edit)

    # Synchronous $/progress admission: bypasses ``_register``'s
    # async wrapper only for this neutral stream method; ``$/progress`` keeps
    # its startup-slot neutral classification.
    client.feature_sync(
        _internal_client_types.PROGRESS,
        functools.partial(admit_runner_progress, runner),
    )

    async def on_er_user_message(params) -> None:
        # params arrives as a structured ErUserMessageParams from the real client
        # (see METHOD_TO_TYPES); normalize so a raw dict from tests works too.
        if params is None:
            params_dict: dict = {}
        elif isinstance(params, dict):
            params_dict = params
        else:
            params_dict = dataclasses.asdict(params)

        wm_bridge.handlers().notify_all_clients(
            "server/userMessage",
            {
                "message": params_dict.get("message", ""),
                "type": params_dict.get("type", "WARNING"),
            },
        )

    _register(_internal_client_types.ER_USER_MESSAGE, on_er_user_message)

    async def on_er_log_records(params) -> None:
        if params is None:
            params_dict: dict = {}
        elif isinstance(params, dict):
            params_dict = params
        else:
            params_dict = dataclasses.asdict(params)
        handle_er_log_records(runner, params_dict)

    _register(_internal_client_types.ER_LOG_RECORDS, on_er_log_records)

    async def get_project_raw_config(
        params: _internal_client_types.GetProjectRawConfigParams,
    ):
        logger.debug(f"Get project raw config: {params}")
        project_def_path_str = params.project_def_path
        project_def_path = Path(project_def_path_str)
        try:
            project_raw_config = ws_context.ws_projects_raw_configs[
                project_def_path.parent
            ]
        except KeyError as exception:
            raise errors.InternalError(
                f"Config of project '{project_def_path_str}' not found"
            ) from exception
        return _internal_client_types.GetProjectRawConfigResult(
            config=project_raw_config
        )

    _register(
        _internal_client_types.PROJECT_RAW_CONFIG_GET,
        get_project_raw_config,
    )

    async def get_workspace_packages(_params):
        return {"packages": ws_context.workspace_packages_wire()}

    _register(
        _internal_client_types.WORKSPACE_PACKAGES_GET,
        get_workspace_packages,
    )

    async def get_workspace_extra_selection(_params):
        return {"selection": read_configs.read_workspace_extra_selection(ws_context)}

    _register(
        _internal_client_types.WORKSPACE_EXTRA_SELECTION_GET,
        get_workspace_extra_selection,
    )

    _PROJECT_STATUS_MAP = {
        domain.ProjectStatus.CONFIG_VALID: "valid",
        domain.ProjectStatus.NO_FINECODE: "no_config",
        domain.ProjectStatus.CONFIG_INVALID: "invalid",
    }

    async def get_workspace_project_paths(_params):
        return {
            "projects": [
                {
                    "path": str(p.dir_path),
                    "configStatus": _PROJECT_STATUS_MAP.get(p.status, "invalid"),
                }
                for p in ws_context.ws_projects.values()
            ]
        }

    _register(
        _internal_client_types.WORKSPACE_PROJECT_PATHS_GET,
        get_workspace_project_paths,
    )

    async def get_workspace_root(_params) -> dict[str, typing.Any]:
        root = context.pick_workspace_root_dir(ws_context)
        return {"root": str(root) if root is not None else None}

    _register(_internal_client_types.WORKSPACE_ROOT_GET, get_workspace_root)

    async def project_declares_action(
        params: _internal_client_types.ProjectDeclaresActionParams,
    ) -> dict[str, typing.Any]:
        project = ws_context.ws_projects.get(Path(params.path))
        declares = isinstance(project, domain.CollectedProject) and any(
            action.source == params.action_source
            or action.canonical_source == params.action_source
            for action in project.actions
        )
        return {"declares": declares}

    _register(_internal_client_types.PROJECT_DECLARES_ACTION, project_declares_action)

    def _knowledge_handlers() -> knowledge_bridge.KnowledgeHandlers:
        """The installed knowledge service, or a method error naming why there is none.

        The runner cannot import the service (it sits a layer above); it is handed
        one. A WM built without it answers these two methods with an error, which
        is what an ER asking a WM that cannot serve knowledge should hear -- rather
        than a silent empty result that reads like "no facts".
        """
        installed = knowledge_bridge.handlers()
        if installed is None:
            raise errors.InternalError(
                "This WM has no knowledge service installed, so it cannot answer "
                "knowledge requests. Read facts through the in-process store instead."
            )
        return installed

    async def register_knowledge_schema(
        params: _internal_client_types.RegisterKnowledgeSchemaParams,
    ) -> _internal_client_types.RegisterKnowledgeSchemaResult:
        accepted = await _knowledge_handlers().register_schema(params.snapshot)
        return _internal_client_types.RegisterKnowledgeSchemaResult(accepted=accepted)

    _register(
        _internal_client_types.KNOWLEDGE_REGISTER_SCHEMA,
        register_knowledge_schema,
    )

    async def run_knowledge_query(
        params: _internal_client_types.KnowledgeQueryParams,
    ) -> _internal_client_types.KnowledgeQueryResult:
        answered = await _knowledge_handlers().run_query(
            ws_context, params.query, mode=params.mode, limit=params.limit
        )
        return _internal_client_types.KnowledgeQueryResult(
            rows=answered["rows"], freshness=answered["freshness"]
        )

    _register(
        _internal_client_types.KNOWLEDGE_QUERY,
        run_knowledge_query,
    )

    async def fetch_knowledge_records(
        params: _internal_client_types.KnowledgeRecordsParams,
    ) -> _internal_client_types.KnowledgeRecordsResult:
        found = await _knowledge_handlers().fetch_records(ws_context, params.refs)
        return _internal_client_types.KnowledgeRecordsResult(
            v=found["v"], records=found["records"]
        )

    _register(
        _internal_client_types.KNOWLEDGE_RECORDS,
        fetch_knowledge_records,
    )

    def _run_dispatch_handlers() -> run_dispatch_bridge.RunDispatchHandlers:
        """The installed run-dispatch service, or a method error naming why there
        is none. Mirrors ``_knowledge_handlers`` above: the runner cannot import
        the service (it sits a layer above); it is handed one.
        """
        installed = run_dispatch_bridge.handlers()
        if installed is None:
            raise errors.InternalError(
                "This WM has no run-dispatch service installed, so it cannot "
                "execute ER-initiated actions."
            )
        return installed

    def _note_delegated_peer_cancel(task: asyncio.Task[typing.Any]) -> None:
        # The cancel itself is done by JsonRpcClient (it cancels the serving
        # task and answers once the handler unwinds); this only records it.
        logger.debug(
            f"Parent ER cancelled its delegated call (serving task {task.get_name()})"
        )

    async def handle_run_action_in_project(
        params: _internal_client_types.RunActionInProjectParams,
    ) -> _internal_client_types.RunActionInProjectResult:
        return await _run_dispatch_handlers().run_action_in_project(
            runner, params, ws_context
        )

    _register(
        _internal_client_types.RUN_ACTION_IN_PROJECT,
        handle_run_action_in_project,
        on_peer_cancel=_note_delegated_peer_cancel,
        not_started_cancel_data={"subtreeStopped": True},
        cancel_on_connection_loss=True,
    )

    async def handle_run_action_in_workspace(
        params: _internal_client_types.RunActionInWorkspaceParams,
    ) -> _internal_client_types.RunActionInWorkspaceResult:
        return await _run_dispatch_handlers().run_action_in_workspace(
            runner, params, ws_context
        )

    _register(
        _internal_client_types.RUN_ACTION_IN_WORKSPACE,
        handle_run_action_in_workspace,
        on_peer_cancel=_note_delegated_peer_cancel,
        not_started_cancel_data={"subtreeStopped": True},
        cancel_on_connection_loss=True,
    )

    async def handle_release_delegated_call(
        params: _internal_client_types.ReleaseDelegatedCallParams,
    ) -> _internal_client_types.ReleaseDelegatedCallResult:
        """Release a delegated call the parent closed early.

        Awaits no runner start, budget, knowledge or human: it only drops the
        call's forwarding state on this connection (see the bridge slot)."""
        return await _run_dispatch_handlers().release_delegated_call(
            runner, params, ws_context
        )

    _register(
        _internal_client_types.RELEASE_DELEGATED_CALL,
        handle_release_delegated_call,
    )

    async def handle_lease_process_budget(
        params: _internal_client_types.LeaseProcessBudgetParams,
    ) -> _internal_client_types.LeaseProcessBudgetResult:
        """Lease process-budget slots for one unit of work in this ER (ADR-0090)."""
        return await lease_for_runner(ws_context, runner, params)

    _register(
        _internal_client_types.LEASE_PROCESS_BUDGET,
        handle_lease_process_budget,
    )

    async def handle_release_process_budget(
        params: _internal_client_types.ReleaseProcessBudgetParams,
    ) -> _internal_client_types.ReleaseProcessBudgetResult:
        """Release one unit of work's process-budget lease (ADR-0090)."""
        await ws_context.process_budget.release(params.lease_id)
        return _internal_client_types.ReleaseProcessBudgetResult()

    _register(
        _internal_client_types.RELEASE_PROCESS_BUDGET,
        handle_release_process_budget,
    )

    async def handle_get_actions_for_parent(
        params: _internal_client_types.GetActionsForParentParams,
    ) -> _internal_client_types.GetActionsForParentResult:
        """Serve ``finecode/getActionsForParent`` (ADR-0045). See
        ``run_service.er_dispatch._BridgeHandlers.get_actions_for_parent`` for
        the resolution logic.
        """
        return await _run_dispatch_handlers().get_actions_for_parent(
            runner, params, ws_context
        )

    _register(
        _internal_client_types.GET_ACTIONS_FOR_PARENT,
        handle_get_actions_for_parent,
    )

    async def handle_list_workspace_actions(_params: dict | None = None) -> dict:
        """Serve ``finecode/listWorkspaceActions`` (ER → WM).

        Returns the aggregated action/handler registry across every project and
        env in the workspace.  An ER only ever sees the actions its own env
        executes, so this cross-env picture can only come from the WM. Fields
        not yet resolved are serialized as
        ``null``. Keys are camelCase for the JSON-RPC boundary.
        """
        return await _run_dispatch_handlers().list_workspace_actions(ws_context)

    _register(
        _internal_client_types.LIST_WORKSPACE_ACTIONS,
        handle_list_workspace_actions,
    )

    _register(
        _internal_client_types.ELICIT,
        handle_elicit,
        on_peer_cancel=abandon_elicit,
    )

    async def handle_elicit_availability(
        params: _internal_client_types.ElicitAvailabilityParams,
    ) -> _internal_client_types.ElicitAvailabilityResult:
        """Serve ``finecode/elicitAvailability`` (ER → WM: can anyone be asked?).

        Answered from the same facts ``finecode/elicit`` checks before
        sending; sends nothing to the client. A nested run's id is already
        bound to the root connection, so it reports the root client's
        availability. Raises when no bridge is installed, as ``handle_elicit``
        does — the ER reads that as "cannot".
        """
        installed = elicitation_bridge.handlers()
        if installed is None:
            raise errors.InternalError(
                "This WM has no client-connection layer installed, so it cannot "
                "say whether anyone could be asked."
            )
        origin = elicitation_bridge.originating_client_for_run(params.run_id)
        shapes = installed.shape_availability(run_writer_key=origin)
        return _internal_client_types.ElicitAvailabilityResult(
            can_answer=installed.can_elicit(run_writer_key=origin),
            can_answer_text=shapes.text,
            can_answer_multi_choice=shapes.multi_choice,
        )

    _register(
        _internal_client_types.ELICIT_AVAILABILITY,
        handle_elicit_availability,
    )


_STOP_TIMEOUT_SEC: typing.Final = 10
_UNEXPECTED_EXIT_BUDGET_COUNT: typing.Final = 3
_UNEXPECTED_EXIT_BUDGET_WINDOW_SEC: typing.Final = 10 * 60


def _record_unexpected_exit(
    ws_context: context.WorkspaceContext, runner: runner_client.ExtensionRunnerInfo
) -> None:
    ws_context.unexpected_runner_exits.setdefault(
        (runner.working_dir_path, runner.env_name), []
    ).append(time.monotonic())


def _unexpected_exits_within_budget(
    ws_context: context.WorkspaceContext, project_dir: Path, env_name: str
) -> list[float]:
    """Timestamps of *project_dir*'s unexpected exits inside the restart window.

    Prunes stale entries as it goes, so a runner that crashed long ago does not
    count against one that crashes now, and drops the key once nothing recent
    remains.
    """
    key = (project_dir, env_name)
    exits = ws_context.unexpected_runner_exits.get(key)
    if exits is None:
        return []
    cutoff = time.monotonic() - _UNEXPECTED_EXIT_BUDGET_WINDOW_SEC
    exits[:] = [timestamp for timestamp in exits if timestamp >= cutoff]
    if not exits:
        del ws_context.unexpected_runner_exits[key]
        return []
    return exits


def _refuse_if_over_budget(
    ws_context: context.WorkspaceContext, project_dir: Path, env_name: str
) -> None:
    """Raise the budget refusal when *env_name* exhausted its restart budget."""
    exits = _unexpected_exits_within_budget(ws_context, project_dir, env_name)
    if len(exits) >= _UNEXPECTED_EXIT_BUDGET_COUNT:
        raise RunnerFailedToStart(
            f"Runner {env_name} in project {project_dir} exited"
            f" unexpectedly {len(exits)} times in"
            f" {_UNEXPECTED_EXIT_BUDGET_WINDOW_SEC // 60} minutes and will not"
            " be restarted automatically. Fix the cause and recover the"
            " project's configuration (finecode reload-config), or restart"
            " the workspace manager."
        )


async def stop_extension_runner(
    runner: runner_client.ExtensionRunnerInfo,
    ws_context: context.WorkspaceContext,
    force_kill_after_timeout: bool = False,
) -> None:
    logger.trace(f"Trying to stop extension runner {runner.readable_id}")
    if runner.status in (
        runner_client.RunnerStatus.RUNNING,
        runner_client.RunnerStatus.REPAIRING,
    ):
        runner.stopped_by_wm = True
        # A `BaseRunnerRequestException` means the shutdown RPC itself did not
        # come back — a timeout or a dead channel. There is no live RPC channel
        # to ask cooperatively, which is exactly the precondition
        # `force_kill()` documents, so it is force-killed directly rather than
        # sent an `exit` that cannot be answered. Any other failure is not
        # evidence the channel is dead, so it keeps the graceful path.
        channel_dead = False
        try:
            await _internal_client_api.shutdown(client=runner.client)
        except jsonrpc_client.BaseRunnerRequestException as error:
            channel_dead = True
            logger.warning(
                f"Extension runner {runner.readable_id} did not answer shutdown"
                f" ({error}); force-killing it"
            )
        except Exception as e:
            logger.error(f"Failed to shutdown {runner.readable_id}:")
            logger.exception(e)

        if channel_dead:
            runner.client.force_kill()
        else:
            await _internal_client_api.exit(client=runner.client)

            # `exit` only sends a notification; the OS process (and anything it is
            # still flushing, e.g. WAL files) may keep running briefly after this.
            # Wait for it to actually terminate so callers can safely remove its
            # venv/state directories right after this returns. The timeout is
            # passed into the thread itself (rather than wrapping an unbounded
            # `.wait()` in `asyncio.wait_for`) so a slow-to-stop runner doesn't
            # leak a blocked thread from the default executor.
            # Deliberately no force-kill fallback here: the ER already received
            # `exit` and may legitimately still be tearing down its own spawned
            # subprocesses (e.g. a package-manager invocation). Killing it mid
            # cleanup risks orphaning exactly the children a slower-but-graceful
            # exit would have reaped itself. `force_kill()` is only used where
            # there is no live RPC channel to ask cooperatively — a start-attempt
            # failure, `_start_runner`'s abandon path (any exit before `RUNNING`),
            # an INITIALIZING runner swept on WM shutdown, or a `shutdown` RPC
            # that went unanswered (the `channel_dead` branch above) — see
            # `_start_extension_runner_process` and `shutdown_service.on_shutdown`,
            # never as a timeout fallback here.
            stopped = await asyncio.to_thread(
                runner.client.server_process_stopped.wait, _STOP_TIMEOUT_SEC
            )
            if not stopped:
                if force_kill_after_timeout:
                    logger.warning(
                        f"Extension runner {runner.readable_id} did not stop within"
                        f" {_STOP_TIMEOUT_SEC}s of exit; force-killing it"
                    )
                    runner.client.force_kill()
                    stopped = await asyncio.to_thread(
                        runner.client.server_process_stopped.wait, _STOP_TIMEOUT_SEC
                    )
                    if not stopped:
                        logger.error(
                            f"Extension runner {runner.readable_id} did not stop"
                            " even after force-kill"
                        )
                else:
                    logger.warning(
                        f"Extension runner {runner.readable_id} did not stop within"
                        f" {_STOP_TIMEOUT_SEC}s of exit"
                    )

        logger.trace(f"Stopped extension runner {runner.readable_id}")
    else:
        logger.trace("Extension runner was not running")

    # Whatever the ER released gracefully on its way out, reclaim what it still
    # holds. A force-killed or crashed ER cannot release its own leases, and a
    # graceful one may not have released every run that was mid-flight when the
    # exit arrived — the budget must not leak slots permanently (ADR-0090).
    await ws_context.process_budget.reclaim_for_runner(runner.readable_id)


async def reap_failed_channel_runners(
    project_dir: Path, ws_context: context.WorkspaceContext
) -> list[str]:
    """Force-kill runners of *project_dir* whose RPC channel already failed.

    A runner whose channel is dead cannot be stopped cooperatively; the
    recovery-failure path uses this so it does not survive as an orphan. The
    process watcher still owns the EXITED transition (`on_exit`).
    """
    reaped: list[str] = []
    runners_by_env = ws_context.ws_projects_extension_runners.get(project_dir, {})
    for env_name, runner in runners_by_env.items():
        if runner.client is None or not runner.client.channel_failed:
            continue
        logger.warning(
            f"Reaping extension runner {runner.readable_id}: its RPC channel"
            " failed during configuration recovery"
        )
        runner.client.force_kill()
        await ws_context.process_budget.reclaim_for_runner(runner.readable_id)
        reaped.append(env_name)
    return reaped


def _log_handlerless_actions(handlerless: dict[str, list[Path]]) -> None:
    # Debug only: presets declare handlerless actions on purpose, as slots for other
    # extensions. Running an action without handlers warns at the point of use.
    for source, project_dirs in sorted(handlerless.items()):
        logger.debug(
            f"Action {source!r} has no handlers configured, its metadata will not"
            f" be resolved in: {', '.join(str(p) for p in project_dirs)}"
        )


async def start_runners_with_presets(
    projects: list[domain.Project],
    ws_context: context.WorkspaceContext,
    initialize_all_handlers: bool = False,
    python_overrides: dict[str, str] | None = None,
    resolve_presets: bool = True,
    batch: BatchHold | None = None,
) -> None:
    """Start runners for *projects*, holding them for this batch start."""
    with hold_batch(projects, ws_context, batch) as batch_hold:
        await _start_runners_with_presets_impl(
            projects=projects,
            ws_context=ws_context,
            initialize_all_handlers=initialize_all_handlers,
            python_overrides=python_overrides,
            resolve_presets=resolve_presets,
            batch=batch_hold,
        )


async def _start_runners_with_presets_impl(
    projects: list[domain.Project],
    ws_context: context.WorkspaceContext,
    initialize_all_handlers: bool = False,
    python_overrides: dict[str, str] | None = None,
    resolve_presets: bool = True,
    *,
    batch: BatchHold,
) -> None:
    # start runners with presets in projects, resolve presets and read project actions
    # first start runner in 'dev_workspace' env to be able to resolve presets for
    # other envs (presets can be currently only in `dev_workspace` env)
    projects_to_start: list[domain.Project] = []
    initializing_runner_projects: list[
        tuple[domain.Project, runner_client.ExtensionRunnerInfo]
    ] = []
    coros = []
    per_project_failures: dict[Path, Exception] = {}

    for project in projects:
        project_status = project.status
        if project_status == domain.ProjectStatus.CONFIG_VALID:
            # first check whether runner doesn't exist yet to avoid duplicates
            project_runners = ws_context.ws_projects_extension_runners.get(
                project.dir_path, {}
            )
            project_dev_workspace_runner = project_runners.get("dev_workspace", None)
            start_new_runner = True
            if (
                project_dev_workspace_runner is not None
                and project_dev_workspace_runner.status
                in [
                    runner_client.RunnerStatus.INITIALIZING,
                    runner_client.RunnerStatus.RUNNING,
                    runner_client.RunnerStatus.REPAIRING,
                ]
            ):
                # start a new one only if:
                # - either there is no runner yet
                # or venv exist(=exclude `runner_client.RunnerStatus.NO_VENV`)
                #    and runner is not initializing or running already
                start_new_runner = False
                if (
                    project_dev_workspace_runner.status
                    == runner_client.RunnerStatus.INITIALIZING
                ):
                    # Runner started by a concurrent call — must wait before the second
                    # pass (reading configs) so that runner.client is set.
                    initializing_runner_projects.append(
                        (project, project_dev_workspace_runner)
                    )

            if start_new_runner:
                cmd_override = (python_overrides or {}).get("dev_workspace")
                coros.append(
                    _start_dev_workspace_runner(
                        project_def=project,
                        ws_context=ws_context,
                        cmd_override=cmd_override,
                        batch=batch,
                    )
                )
                projects_to_start.append(project)
        elif project_status != domain.ProjectStatus.NO_FINECODE:
            per_project_failures[project.dir_path] = RunnerFailedToStart(
                f"Project '{project.name}' has invalid configuration, status: {project_status.name}"
            )

    if coros:
        # Use gather instead of TaskGroup so that a single project failure does not
        # cancel sibling startup tasks (which would leave them stuck in INITIALIZING).
        results = await asyncio.gather(*coros, return_exceptions=True)

        for project, result in zip(projects_to_start, results, strict=False):
            if isinstance(result, BaseException):
                if isinstance(
                    result,
                    (jsonrpc_client.BaseRunnerRequestException, RunnerFailedToStart),
                ):
                    msg = result.message
                else:
                    msg = repr(result)
                logger.error(
                    f"Runner for '{project.name}' ({project.dir_path}) failed to start: {msg}"
                )
                per_project_failures[project.dir_path] = RunnerFailedToStart(
                    f"Runner for '{project.name}' ({project.dir_path}) failed to start: {msg}"
                )

    # Wait for runners that were already INITIALIZING when we entered so that
    # runner.client is set before the second pass reads project configs.
    for project, runner in initializing_runner_projects:
        if not runner.initialized_event.is_set():
            await runner.initialized_event.wait()
        if runner.status != runner_client.RunnerStatus.RUNNING:
            logger.error(
                f"Runner for '{project.name}' ({project.dir_path}) did not reach RUNNING"
                f" state: {runner.status}"
            )
            per_project_failures[project.dir_path] = RunnerFailedToStart(
                f"Runner for '{project.name}' ({project.dir_path}) failed to start: {runner.status}"
            )

    handlerless: dict[str, list[Path]] = {}
    try:
        for project in projects:
            if project.status != domain.ProjectStatus.CONFIG_VALID:
                continue
            if project.dir_path in per_project_failures:
                # Its first-pass start failed; resolving it would read a config
                # no runner is configured for.
                continue

            try:
                await preset_resolution.read_project_config_with_py_presets(
                    project=project,
                    ws_context=ws_context,
                    resolve_presets=resolve_presets,
                )
                collected = collect_actions.collect_project(
                    project_path=project.dir_path, ws_context=ws_context
                )

                # Upgrade to ResolvedProject — presets are now resolved in the raw config
                resolved = domain.ResolvedProject.from_collected(collected)
                ws_context.ws_projects[project.dir_path] = resolved

                for action in resolved.actions:
                    if not action.handlers:
                        handlerless.setdefault(action.source, []).append(
                            project.dir_path
                        )

                # update config of dev_workspace runner, the new config contains resolved presets
                dev_workspace_runner = ws_context.ws_projects_extension_runners[
                    project.dir_path
                ]["dev_workspace"]
                handlers_to_init = (
                    domain_helpers.collect_all_handlers_to_initialize(
                        resolved, "dev_workspace"
                    )
                    if initialize_all_handlers
                    else None
                )
                await update_runner_config(
                    runner=dev_workspace_runner,
                    project=resolved,
                    handlers_to_initialize=handlers_to_init,
                    ws_context=ws_context,
                    pass_label="second",
                )
            except config_models.ConfigurationError as exception:
                per_project_failures[project.dir_path] = RunnerFailedToStart(
                    f"Reading project config with presets and collecting actions in {project.dir_path} failed: {exception.message}"
                )
            except preset_resolution.DevWorkspaceRunnerNotConnectedError as exception:
                per_project_failures[project.dir_path] = RunnerFailedToStart(
                    str(exception)
                )
            except asyncio.CancelledError:
                raise
            except Exception as exception:
                # RunnerFailedToStart / EnvironmentOutOfDateError from
                # update_runner_config, JSON-RPC errors from the preset read,
                # a ValueError from collect_project after a removeDir: recorded
                # as raised
                per_project_failures[project.dir_path] = exception
    finally:
        _log_handlerless_actions(handlerless)

    if not per_project_failures:
        return

    # A project this call resolved is no longer remembered as failed,
    # whatever the caller
    for project in projects:
        if project.dir_path not in per_project_failures:
            ws_context.project_resolution_failures.pop(project.dir_path, None)

    if len(projects) == 1:
        # Single-project callers (config recovery, install_env_for_project,
        # runner_start_service.get_or_start_runners_with_presets) see the same
        # exception type as before
        raise per_project_failures[projects[0].dir_path]

    failed_names = ", ".join(
        str(project.name)
        for project in projects
        if project.dir_path in per_project_failures
    )
    per_project_messages = "; ".join(
        _exception_message(per_project_failures[project.dir_path])
        for project in projects
        if project.dir_path in per_project_failures
    )
    raise ProjectsFailedToResolve(
        per_project=per_project_failures,
        message=f"Failed to start runner(s) for: {failed_names}. "
        + per_project_messages,
    )


def _note_er_telemetry_setup(
    runner: runner_client.ExtensionRunnerInfo,
) -> None:
    """Count one ER setup outcome; log once when a signal is unavailable."""
    setup = runner.telemetry_setup
    if setup is None:
        return
    values = (setup.traces, setup.metrics, setup.logs)
    if all(value == "active" for value in values):
        category = "all_active"
    elif all(value == "disabled" for value in values):
        category = "disabled"
    elif all(value == "unavailable" for value in values):
        category = "all_unavailable"
    else:
        category = "partly_unavailable"
    runner.telemetry_setup_category = category
    telemetry.health_tracker().note_er_setup(category)
    if category == "partly_unavailable" or category == "all_unavailable":
        logger.bind(
            runner_id=runner.readable_id,
            traces=setup.traces,
            metrics=setup.metrics,
            logs=setup.logs,
        ).info("ER telemetry setup incomplete")


def _release_er_telemetry_setup(
    runner: runner_client.ExtensionRunnerInfo,
) -> None:
    """Release one ER setup outcome when its runner stops or is abandoned."""
    category, runner.telemetry_setup_category = runner.telemetry_setup_category, None
    if category is not None:
        telemetry.health_tracker().release_er_setup(category)


async def _abandon_start(
    runner: runner_client.ExtensionRunnerInfo,
    ws_context: context.WorkspaceContext,
    exc: BaseException,
) -> None:
    """A start attempt that ended before RUNNING: leave no process and no waiter behind (ADR-0097)."""
    _release_er_telemetry_setup(runner)
    if runner.client is not None:
        if runner.client.startup_timeline.connected_at is not None:
            connected_to_abandon_ms = round(
                (time.monotonic() - runner.client.startup_timeline.connected_at) * 1000
            )
            logger.debug(
                f"Runner {runner.readable_id} abandoned:"
                f" connected_to_abandon_ms={connected_to_abandon_ms}"
            )
        runner.client.force_kill()
    if runner.status == runner_client.RunnerStatus.INITIALIZING:
        runner.status = runner_client.RunnerStatus.FAILED
    runner.initialized_event.set()
    # The reclaim runs as its own task under a shield, so a second cancel
    # landing on this await interrupts only the wait: the reclaim still runs
    # to completion and the marker below is still set. Force-kill and the
    # event above stay before any await.
    reclaim_task = asyncio.ensure_future(
        ws_context.process_budget.reclaim_for_runner(runner.readable_id)
    )
    try:
        await asyncio.shield(reclaim_task)
    except asyncio.CancelledError:
        await reclaim_task
        raise
    finally:
        if (
            reclaim_task.done()
            and not reclaim_task.cancelled()
            and reclaim_task.exception() is None
            and runner.status == runner_client.RunnerStatus.FAILED
            and (runner.client is None or runner.client.server_exit_callback is None)
            and not crashed_before_port(exc)
        ):
            runner.restartable_after_abandon = True


async def start_runner(
    project_def: domain.Project,
    env_name: str,
    handlers_to_initialize: dict[str, list[str]] | None,
    ws_context: context.WorkspaceContext,
    debug: bool = False,
    cmd_override: str | None = None,
) -> runner_client.ExtensionRunnerInfo:
    with telemetry.er_startup_metrics(env_name):
        return await _start_runner(
            project_def=project_def,
            env_name=env_name,
            handlers_to_initialize=handlers_to_initialize,
            ws_context=ws_context,
            debug=debug,
            cmd_override=cmd_override,
        )


async def _start_runner(
    project_def: domain.Project,
    env_name: str,
    handlers_to_initialize: dict[str, list[str]] | None,
    ws_context: context.WorkspaceContext,
    debug: bool = False,
    cmd_override: str | None = None,
) -> runner_client.ExtensionRunnerInfo:
    # this function manages status of the runner and initialized event
    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=project_def.dir_path,
        env_name=env_name,
        status=runner_client.RunnerStatus.INITIALIZING,
        initialized_event=asyncio.Event(),
        client=None,
        cmd_override=cmd_override,
    )
    # Attach before the startup slot: a shutdown sweep or abandon that
    # force-kills a *queued* runner sets the kill latch on this client
    # (`JsonRpcClient.force_kill`), which `_spawn_and_record` honours once the
    # process exists. Attaching only inside `_start_extension_runner_process`
    # would leave a queued runner with `client is None`, and the sweep skips
    # those — the runner would spawn nothing kills it (ADR-0097).
    runner.client = _make_runner_client(runner)
    save_runner_in_context(runner=runner, ws_context=ws_context)
    try:
        runner_counts.record_runner_peaks(ws_context)
        # Held from spawn until the runner reaches RUNNING: process spawn,
        # interpreter init and imports, initialize, get_runner_info, preset
        # resolution and updateConfig all count as the startup burst
        # (ADR-0063 counted the imports in, too). A back-channel method whose
        # handler must wait on another runner, the process budget, knowledge
        # extraction or a human yields the slot first — see `_register` and
        # ADR-0100. The acquire sits inside this try so a cancellation while
        # queued still reaches `_abandon_start` and leaves no INITIALIZING
        # runner with a never-firing event (ADR-0097).
        async with _StartupSlot(
            ws_context.er_startup_semaphore,
            runner=runner,
            on_queued=functools.partial(runner_counts.record_runner_peaks, ws_context),
        ) as slot:
            runner.startup_slot_release = slot.release
            try:
                try:
                    await _start_extension_runner_process(
                        runner=runner, ws_context=ws_context, debug=debug
                    )
                except asyncio.CancelledError:
                    logger.warning(
                        f"Startup of runner '{runner.readable_id}' was cancelled — marking as FAILED"
                    )
                    runner.status = runner_client.RunnerStatus.FAILED
                    runner.initialized_event.set()
                    raise

                try:
                    await _init_lsp_client(
                        runner=runner, project=project_def, ws_context=ws_context
                    )
                except RunnerFailedToStart:
                    runner.status = runner_client.RunnerStatus.FAILED
                    await notify_project_changed(project_def)
                    runner.initialized_event.set()
                    raise

                try:
                    runner_info = await _internal_client_api.get_runner_info(
                        runner.client
                    )
                    if runner_info.log_file_path is not None:
                        runner.log_file_path = Path(runner_info.log_file_path)
                        logger.debug(
                            f"Runner {runner.readable_id} log file: {runner.log_file_path}"
                        )
                    else:
                        logger.debug(
                            f"Runner {runner.readable_id} returned no log file path"
                        )
                except Exception as e:
                    logger.warning(
                        f"Failed to get runner info for {runner.readable_id}: {e}"
                    )

                if (
                    project_def.dir_path not in ws_context.ws_projects_raw_configs
                    or not isinstance(project_def, domain.CollectedProject)
                ):
                    try:
                        await preset_resolution.read_project_config_with_py_presets(
                            project=project_def, ws_context=ws_context
                        )
                        collect_actions.collect_project(
                            project_path=project_def.dir_path,
                            ws_context=ws_context,
                        )
                    except (
                        preset_resolution.DevWorkspaceRunnerNotConnectedError
                    ) as exception:
                        raise RunnerFailedToStart(str(exception)) from exception
                    except config_models.ConfigurationError as exception:
                        runner.status = runner_client.RunnerStatus.FAILED
                        runner.initialized_event.set()
                        await notify_project_changed(project_def)
                        raise RunnerFailedToStart(
                            f"Found problem in configuration of {project_def.dir_path}: {exception.message}"
                        ) from exception

                # Re-fetch from context — may now be CollectedProject if collection just happened
                current_project_def = ws_context.ws_projects[project_def.dir_path]
                if isinstance(current_project_def, domain.CollectedProject):
                    # update runner config if project actions are already known, otherwise it will
                    # be done as separate step
                    await update_runner_config(
                        runner=runner,
                        project=current_project_def,
                        handlers_to_initialize=handlers_to_initialize,
                        ws_context=ws_context,
                        pass_label="first",
                    )

                await _finish_runner_init(
                    runner=runner, project=project_def, ws_context=ws_context
                )
            finally:
                runner.startup_slot_release = None
    except BaseException as exc:
        await _abandon_start(runner, ws_context, exc)
        raise

    if runner.client is not None:
        timeline = runner.client.startup_timeline
        if timeline.connected_at is not None and timeline.spawned_at is not None:
            now = time.monotonic()
            spawn_to_running_ms = round((now - timeline.spawned_at) * 1000)
            connected_to_running_ms = round((now - timeline.connected_at) * 1000)
            ready_message = (
                f"Runner {runner.readable_id} ready:"
                f" connected_to_running_ms={connected_to_running_ms}"
                f" spawn_to_running_ms={spawn_to_running_ms}"
            )
            if spawn_to_running_ms >= SLOW_START_WARN_SEC * 1000:
                logger.warning(ready_message)
            else:
                logger.debug(ready_message)

    runner.status = runner_client.RunnerStatus.RUNNING
    telemetry.er_running_inc(runner.env_name)
    await notify_project_changed(project_def)
    runner.initialized_event.set()
    runner_counts.record_runner_peaks(ws_context)

    # A runner that starts while a client is subscribed to logs must begin
    # forwarding immediately (ADR-0049 Phase 2); no-op when nobody is watching.
    await wm_bridge.handlers().push_er_forwarding_to_runner(runner)

    return runner


async def _wait_for_runner_ready(
    runner: runner_client.ExtensionRunnerInfo,
    env_name: str,
    project_def: domain.Project,
    ws_context: context.WorkspaceContext,
) -> runner_client.ExtensionRunnerInfo:
    """Wait until *runner* reaches RUNNING, following INITIALIZING and REPAIRING transitions.

    Repair replaces the runner object in context, so the function re-fetches and loops
    rather than checking status once — this handles REPAIRING → INITIALIZING → RUNNING
    chains that the old one-shot if/elif missed.
    """
    while True:
        match runner.status:
            case runner_client.RunnerStatus.RUNNING:
                return runner
            case runner_client.RunnerStatus.INITIALIZING:
                logger.trace(
                    f"Runner {runner.readable_id} is initializing, wait for it"
                )
                await runner.initialized_event.wait()
                # status is now RUNNING or a terminal state — loop re-checks
            case runner_client.RunnerStatus.REPAIRING:
                logger.trace(
                    f"Runner {runner.readable_id} is being repaired, wait for it"
                )
                if runner.repair_complete_event is None:
                    raise RunnerFailedToStart(
                        f"Runner {env_name} in project {project_def.dir_path} is REPAIRING"
                        " but repair_complete_event is not set"
                    )
                await runner.repair_complete_event.wait()
                # Repair replaces the runner object in context — re-fetch and loop.
                runner = ws_context.ws_projects_extension_runners.get(
                    project_def.dir_path, {}
                ).get(env_name, runner)
            case _:
                raise RunnerFailedToStart(
                    f"Runner {env_name} in project {project_def.dir_path} is not running."
                    f" Status: {runner.status}"
                )


async def get_or_start_runner(
    project_def: domain.Project,
    env_name: str,
    ws_context: context.WorkspaceContext,
    initialize_all_handlers: bool = False,
    action_names_to_initialize: list[str] | None = None,
    cmd_override: str | None = None,
    *,
    restart_abandoned: RestartAbandoned | None = None,
) -> runner_client.ExtensionRunnerInfo:
    runners_by_env = ws_context.ws_projects_extension_runners.get(project_def.dir_path)
    runner = runners_by_env.get(env_name) if runners_by_env is not None else None
    is_abandoned_restart = False

    if runner is not None and runner.status == runner_client.RunnerStatus.EXITED:
        _refuse_if_over_budget(ws_context, project_def.dir_path, env_name)
        logger.trace(f"Runner {runner.readable_id} exited; starting a replacement")
        runner = None
    elif (
        runner is not None
        and runner.status == runner_client.RunnerStatus.FAILED
        and restart_abandoned is not None
        and abandoned_start_restartable(
            runner, ws_context, batch=restart_abandoned.batch
        )
    ):
        _refuse_if_over_budget(ws_context, project_def.dir_path, env_name)
        logger.trace(
            f"Runner {runner.readable_id} abandoned before its exit watcher;"
            " starting a replacement"
        )
        runner = None
        is_abandoned_restart = True
    elif runner is not None:
        logger.trace(f"Runner {runner.readable_id} found")

    if runner is None:
        logger.trace(
            f"Runner for env {env_name} in {project_def.dir_path} not found, start one"
        )
        if initialize_all_handlers:
            handlers_to_initialize = domain_helpers.collect_all_handlers_to_initialize(
                project_def, env_name
            )
        elif action_names_to_initialize is not None:
            handlers_to_initialize = (
                domain_helpers.collect_handlers_to_initialize_for_actions(
                    project_def, env_name, action_names_to_initialize
                )
            )
        else:
            handlers_to_initialize = None
        try:
            runner = await start_runner(
                project_def=project_def,
                env_name=env_name,
                handlers_to_initialize=handlers_to_initialize,
                ws_context=ws_context,
                cmd_override=cmd_override,
            )
        except RunnerFailedToStart as exc:
            if is_abandoned_restart:
                raise AbandonedRestartFailed(_exception_message(exc)) from exc
            raise

    return await _wait_for_runner_ready(
        runner=runner, env_name=env_name, project_def=project_def, ws_context=ws_context
    )


async def _start_dev_workspace_runner(
    project_def: domain.CollectedProject,
    ws_context: context.WorkspaceContext,
    cmd_override: str | None = None,
    *,
    batch: BatchHold,
) -> runner_client.ExtensionRunnerInfo:
    logger.trace(
        f"Batch {batch.batch_id} starting dev_workspace runner for"
        f" {project_def.dir_path}"
    )
    return await get_or_start_runner(
        project_def=project_def,
        env_name="dev_workspace",
        ws_context=ws_context,
        cmd_override=cmd_override,
        restart_abandoned=RestartAbandoned(batch=batch),
    )


async def _init_lsp_client(
    runner: runner_client.ExtensionRunnerInfo,
    project: domain.Project,
    ws_context: context.WorkspaceContext,
) -> None:
    try:
        if ws_context.otlp_endpoint is not None:
            telemetry_options = _internal_client_types.InitializeTelemetryOptions(
                mode="otlp", otlp_endpoint=ws_context.otlp_endpoint
            )
        else:
            telemetry_options = _internal_client_types.InitializeTelemetryOptions(
                mode="disabled"
            )
        runner.telemetry_setup = await _internal_client_api.initialize(
            client=runner.client,
            client_process_id=os.getpid(),
            client_name="FineCode_WorkspaceManager",
            client_version="0.1.0",
            client_workspace_dir=runner.working_dir_path,
            telemetry=telemetry_options,
        )
        _note_er_telemetry_setup(runner)
    except jsonrpc_client.BaseRunnerRequestException as exception:
        logger.warning(
            f"Runner {runner.readable_id} initialize failed"
            f" slot_held={runner.startup_slot_release is not None}:"
            f" {exception.message}"
        )
        raise RunnerFailedToStart(
            f"Runner failed to initialize: {exception.message}"
        ) from exception

    try:
        await _internal_client_api.notify_initialized(runner.client)
    except Exception as exception:
        logger.error(f"Failed to notify runner about initialization: {exception}")
        logger.exception(exception)
        raise RunnerFailedToStart(
            f"Runner failed to notify about initialization: {exception}"
        ) from exception

    logger.debug(f"LSP Client for initialized: {runner.readable_id}")


def propagate_action_meta(
    resolved: domain.Action,
    source_project: domain.CollectedProject,
    ws_context: context.WorkspaceContext,
) -> None:
    """Copy class-level metadata from a just-resolved action to every other
    project that registers the same action class.
    """
    for project in ws_context.ws_projects.values():
        if project is source_project or not isinstance(
            project, domain.CollectedProject
        ):
            continue
        for action in project.actions:
            if action is resolved:
                continue
            if action.source != resolved.source and (
                resolved.canonical_source is None
                or action.canonical_source != resolved.canonical_source
            ):
                continue
            if action.canonical_source is None:
                action.canonical_source = resolved.canonical_source
            action.meta_from_cache = resolved.meta_from_cache
            action.scope = resolved.scope
            action.runs_concurrently = resolved.runs_concurrently
            action.separate_partial_type = resolved.separate_partial_type
            if action.parent_action_source is None:
                action.parent_action_source = resolved.parent_action_source
            if action.language is None:
                action.language = resolved.language
            if action.file_loc is None:
                action.file_loc = resolved.file_loc


async def update_runner_config(
    runner: runner_client.ExtensionRunnerInfo,
    project: domain.CollectedProject,
    handlers_to_initialize: dict[str, list[str]] | None,
    ws_context: context.WorkspaceContext,
    *,
    pass_label: str = "other",
) -> None:
    _default_env_config = domain.EnvConfig(
        runner_config=domain.RunnerConfig(debug=False)
    )
    env_config = project.env_configs.get(runner.env_name, _default_env_config)
    actions_for_runner = [
        action
        for action in project.actions
        if any(h.env == runner.env_name for h in action.handlers)
    ]
    config = runner_client.RunnerConfig(
        actions=actions_for_runner,
        action_handler_configs=project.action_handler_configs,
        services=project.services,
        service_config_overrides=ws_context.service_config_overrides,
        handlers_to_initialize=handlers_to_initialize,
        logging=env_config.runner_config.logging,
    )
    try:
        await runner_client.update_config(runner, project.def_path, config)
    except jsonrpc_client.BaseRunnerRequestException as exception:
        runner.status = runner_client.RunnerStatus.FAILED
        await notify_project_changed(project)
        runner.initialized_event.set()
        logger.warning(
            f"Runner {runner.readable_id} updateConfig failed pass={pass_label}"
            f" slot_held={runner.startup_slot_release is not None}:"
            f" {exception.message}"
        )
        stale_env = (
            isinstance(exception, jsonrpc_client.ErrorOnRequest)
            and exception.error.code == _ENV_REINSTALL_NEEDED_ERROR_CODE
        )
        message = f"Runner failed to update config: {exception.message}"
        if stale_env:
            raise EnvironmentOutOfDateError(
                message, env_name=runner.env_name
            ) from exception
        raise RunnerFailedToStart(message) from exception

    await refresh_runner_action_meta(runner, project, ws_context)
    logger.debug(f"Updated config of runner {runner.readable_id}")


async def refresh_runner_action_meta(
    runner: runner_client.ExtensionRunnerInfo,
    project: domain.CollectedProject,
    ws_context: context.WorkspaceContext,
) -> None:
    try:
        action_meta_response = await runner_client.resolve_action_meta(runner)
    except Exception as exc:
        logger.warning(
            f"Failed to resolve action meta for runner {runner.readable_id}: {exc}"
        )
        action_meta_response = {}

    action_meta: dict[str, dict] = action_meta_response.get("actions", {})
    handler_locations: dict[str, str | None] = action_meta_response.get(
        "handlerLocations", {}
    )

    actions_without_meta: list[str] = []
    for action in project.actions:
        meta = action_meta.get(action.source)
        if meta is None:
            actions_without_meta.append(action.source)
        else:
            if (
                action.meta_from_cache
                and action.handlers
                and runner.env_name == action.handlers[0].env
            ):
                reported = (
                    meta["canonical_source"],
                    meta.get("parentActionSource"),
                    meta.get("language"),
                )
                cached = (
                    action.canonical_source,
                    action.parent_action_source,
                    action.language,
                )
                if reported != cached:
                    logger.warning(
                        f"Action {action.name} in {project.dir_path} resolved from cache"
                        f" as {cached} but env {runner.env_name} reports {reported}"
                    )
                action.canonical_source = meta["canonical_source"]
                action.parent_action_source = meta.get("parentActionSource")
                action.language = meta.get("language")
                action.file_loc = meta.get("fileLoc")
                action.meta_from_cache = False
            else:
                # Use the first runner that can successfully import an action to set its
                # canonical_source.  Multiple runners for the same project should agree on
                # canonical paths, so "first wins" is safe.
                if action.canonical_source is None:
                    action.canonical_source = meta["canonical_source"]
                if action.parent_action_source is None:
                    action.parent_action_source = meta.get("parentActionSource")
                if action.language is None:
                    action.language = meta.get("language")
                if action.file_loc is None:
                    action.file_loc = meta.get("fileLoc")

            action.runs_concurrently = meta["runs_concurrently"]
            action.separate_partial_type = bool(meta.get("separatePartialType", False))
            action.scope = domain.ActionScope(meta["scope"])

            # Scope and other class-level attributes are identical across every
            # project that registers the same action class.  Propagate immediately
            # so the dispatch layer sees the correct scope even before each
            # project's own ER has started.
            propagate_action_meta(action, project, ws_context)

        for handler in action.handlers:
            if handler.env != runner.env_name:
                continue
            if handler.file_loc is None and handler.source in handler_locations:
                handler.file_loc = handler_locations[handler.source]

    ws_context.ws_action_schemas.pop(project.dir_path, None)
    logger.debug(f"Resolved action metadata of runner {runner.readable_id}")


async def _finish_runner_init(
    runner: runner_client.ExtensionRunnerInfo,
    project: domain.Project,
    ws_context: context.WorkspaceContext,
) -> None:
    # TODO: save per runner only during initialization. But where to get data from
    #       in case of runner restart?
    await send_opened_files(
        runner=runner, opened_files=list(ws_context.opened_documents.values())
    )


def save_runner_in_context(
    runner: runner_client.ExtensionRunnerInfo, ws_context: context.WorkspaceContext
) -> None:
    if runner.working_dir_path not in ws_context.ws_projects_extension_runners:
        ws_context.ws_projects_extension_runners[runner.working_dir_path] = {}
    ws_context.ws_projects_extension_runners[runner.working_dir_path][
        runner.env_name
    ] = runner


async def send_opened_files(
    runner: runner_client.ExtensionRunnerInfo,
    opened_files: list[domain.TextDocumentInfo],
):
    files_for_runner: list[domain.TextDocumentInfo] = []
    for opened_file_info in opened_files:
        file_path = Path(opened_file_info.uri.replace("file://", ""))
        if not file_path.is_relative_to(runner.working_dir_path):
            continue
        else:
            files_for_runner.append(opened_file_info)

    try:
        async with asyncio.TaskGroup() as tg:
            for file_info in files_for_runner:
                tg.create_task(
                    runner_client.notify_document_did_open(
                        runner=runner,
                        document_info=file_info,
                    )
                )
    except ExceptionGroup as eg:
        logger.error(f"Error while sending opened document: {eg.exceptions}")


VERSION_CHECK_TIMEOUTS_SEC: tuple[float, ...] = (5.0, 30.0)
"""Successive timeouts for the ER version check of an env.

The check starts a Python interpreter, so when many envs are checked at once
(prepare-envs checks every project concurrently) a healthy env can miss a short
deadline on a loaded machine. A timeout is retried with a longer deadline
before the env is declared invalid, because the caller answers "invalid" by
deleting and recreating it.
"""

_OUTPUT_TAIL_CHARS = 500


@dataclasses.dataclass(frozen=True)
class RunnerEnvCheck:
    """Outcome of :func:`check_runner`; ``reason`` says why an env is invalid."""

    valid: bool
    reason: str = ""


async def _run_version_check(
    python_cmd: str, runner_dir: Path, timeout: float
) -> tuple[int, str, str] | None:
    """Run the ER version command; ``None`` if it did not finish within ``timeout``."""
    process = await asyncio.create_subprocess_exec(
        python_cmd,
        "-m",
        "finecode_extension_runner.cli",
        "version",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=runner_dir,
    )
    try:
        raw_stdout, raw_stderr = await asyncio.wait_for(
            process.communicate(), timeout=timeout
        )
    except TimeoutError:
        # Reap it: an abandoned check keeps competing for the CPU whose
        # shortage made it slow in the first place.
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        return None
    assert process.returncode is not None
    return process.returncode, raw_stdout.decode(), raw_stderr.decode()


async def check_runner(runner_dir: Path, env_name: str) -> RunnerEnvCheck:
    """Check that env ``env_name`` of ``runner_dir`` can start an extension runner.

    Every invalid outcome carries its reason, so the caller's log line says why
    an env is about to be recreated without needing debug logging.
    """
    try:
        python_cmd = finecode_cmd.get_python_cmd(runner_dir, env_name)
    except ValueError as exception:
        return RunnerEnvCheck(valid=False, reason=str(exception))

    # get version of extension runner. If it works and we get valid
    # value, assume extension runner works correctly
    logger.debug(f"Check ER version of env '{env_name}' in {runner_dir}")
    result: tuple[int, str, str] | None = None
    for attempt, timeout in enumerate(VERSION_CHECK_TIMEOUTS_SEC):
        result = await _run_version_check(python_cmd, runner_dir, timeout)
        if result is not None:
            break
        if attempt + 1 < len(VERSION_CHECK_TIMEOUTS_SEC):
            logger.warning(
                f"ER version check of env '{env_name}' in {runner_dir} did not"
                f" finish within {timeout:g}s; retrying with"
                f" {VERSION_CHECK_TIMEOUTS_SEC[attempt + 1]:g}s. A slow check"
                " usually means the machine is overloaded, not that the env is"
                " broken."
            )
    if result is None:
        timeouts = ", ".join(f"{t:g}s" for t in VERSION_CHECK_TIMEOUTS_SEC)
        return RunnerEnvCheck(
            valid=False,
            reason=f"ER version check did not finish within any of {timeouts}",
        )

    returncode, stdout, stderr = result
    if returncode != 0:
        return RunnerEnvCheck(
            valid=False,
            reason=(
                f"ER version check exited with code {returncode}:"
                f" {stderr.strip()[-_OUTPUT_TAIL_CHARS:]}"
            ),
        )
    if "FineCode Extension Runner " not in stdout:
        return RunnerEnvCheck(
            valid=False,
            reason=(
                "ER version check printed unexpected output:"
                f" {stdout.strip()[-_OUTPUT_TAIL_CHARS:]!r}"
            ),
        )
    return RunnerEnvCheck(valid=True)


ENV_CHECK_BUDGET_OWNER = "wm:env-version-check"
"""Process-budget owner id for the WM's own env version checks (not an ER)."""


async def check_runner_within_budget(
    ws_context: context.WorkspaceContext, runner_dir: Path, env_name: str
) -> RunnerEnvCheck:
    """:func:`check_runner`, holding one process-budget work slot for its interpreter.

    prepare-envs checks every project's env at once. Unbounded, dozens of
    interpreters start together, overload the machine the WM shares, and the
    checks time out on healthy envs. The lease is non-nested: the WM holds no
    other slot while it waits, so waiting cannot deadlock (ADR-0090).
    """
    lease = await ws_context.process_budget.lease(
        runner_id=ENV_CHECK_BUDGET_OWNER, requested=1
    )
    try:
        return await check_runner(runner_dir=runner_dir, env_name=env_name)
    finally:
        await ws_context.process_budget.release(lease.lease_id)


async def remove_runner_env(runner_dir: Path, env_name: str) -> None:
    venv_dir_path = finecode_cmd.get_venv_dir_path(
        project_path=runner_dir, env_name=env_name
    )
    if venv_dir_path.exists():
        logger.debug(f"Remove venv {venv_dir_path}")
        # A venv holds thousands of files: deleting it on the loop blocks every
        # RPC the WM owes its clients for seconds, and prepare-envs may delete
        # dozens at once.
        await asyncio.to_thread(shutil.rmtree, venv_dir_path)


async def restart_extension_runners(
    runner_working_dir_path: Path, ws_context: context.WorkspaceContext
) -> None:
    """Restart every runner of a project.

    Raises:
        RunnerNotFoundError: the workspace has no runners for that project.
    """
    try:
        runners_by_env = ws_context.ws_projects_extension_runners[
            runner_working_dir_path
        ]
    except KeyError as exception:
        raise errors.RunnerNotFoundError(
            f"Cannot find runner for {runner_working_dir_path}"
        ) from exception

    # TODO: parallel?
    for runner in runners_by_env.values():
        await restart_extension_runner(
            runner_working_dir_path=runner.working_dir_path,
            env_name=runner.env_name,
            ws_context=ws_context,
        )


async def restart_extension_runner(
    runner_working_dir_path: Path,
    env_name: str,
    ws_context: context.WorkspaceContext,
    debug: bool = False,
) -> None:
    """Restart a single runner of a project.

    Raises:
        RunnerNotFoundError: the workspace has no runner for that project and env.
        RunnerFailedToStart: the runner was stopped but did not come back up.
    """
    # TODO: reload config?
    try:
        runners_by_env = ws_context.ws_projects_extension_runners[
            runner_working_dir_path
        ]
    except KeyError as exception:
        raise errors.RunnerNotFoundError(
            f"Cannot find runner for {runner_working_dir_path}"
        ) from exception

    try:
        runner = runners_by_env[env_name]
    except KeyError as exception:
        raise errors.RunnerNotFoundError(
            f"Cannot find runner for env {env_name} in {runner_working_dir_path}"
        ) from exception

    await stop_extension_runner(runner, ws_context)

    project_def = ws_context.ws_projects[runner.working_dir_path]

    await start_runner(
        project_def=project_def,
        env_name=runner.env_name,
        handlers_to_initialize=None,
        ws_context=ws_context,
        debug=debug,
    )
