"""Minimal WM-side test harness for action-dispatch tests.

Not a general-purpose WM testing framework — it provides just enough fake
infrastructure (a fake ER-facing JSON-RPC client, an already-RUNNING runner,
a minimal single-action resolved project, and a wired-up ``WorkspaceContext``)
to exercise WM-side action dispatch and resolution without starting a real ER
subprocess.
"""

from __future__ import annotations

import dataclasses
import threading
import typing
from pathlib import Path

from finecode_jsonrpc.client import ResponseError

import finecode_jsonrpc
from finecode.wm_server import context, domain
from finecode.wm_server.runner import _internal_client_types, runner_client


class FakeErClient:
    """Fake ER-facing JSON-RPC client standing in for ``JsonRpcClient``.

    Must be configured with :meth:`configure_response` or
    :meth:`configure_error` before the code under test calls
    :meth:`send_request` — calling it unconfigured raises ``AssertionError``,
    to catch accidentally-unconfigured test calls rather than silently
    returning ``None``.
    """

    def __init__(self, readable_id: str = "fake-er") -> None:
        self.readable_id = readable_id
        self.pid: int | None = None
        self._response: typing.Any = None
        self._exception: BaseException | None = None
        self._configured = False
        self.sent_requests: list[tuple[str, typing.Any]] = []
        # Mirrors ``JsonRpcClient.server_process_stopped``: set once the real
        # ER subprocess has actually exited. Left unset by default so tests
        # exercising stop/exit flows must set it explicitly to simulate the
        # process terminating.
        self.server_process_stopped = threading.Event()
        # Mirrors ``JsonRpcClient.channel_failed``: set when the fake channel is
        # known dead, so recovery-path code can key the reap on it.
        self.channel_failed = False
        # Mirrors ``JsonRpcClient.force_kill()``: tests assert on this rather
        # than a real process, since there is no OS process behind a fake.
        self.force_kill_called = False

    def configure_response(self, response: typing.Any) -> None:
        self._response = response
        self._exception = None
        self._configured = True

    def configure_error(self, exception: BaseException) -> None:
        self._exception = exception
        self._response = None
        self._configured = True

    async def send_request(
        self,
        method: str,
        params: typing.Any = None,
        timeout: float | None = None,
        on_response: typing.Any | None = None,
        await_reply_after_cancel: typing.Any | None = None,
    ) -> typing.Any:
        assert self._configured, (
            "FakeErClient.send_request called without configure_response()/"
            "configure_error() — configure the fake before exercising code"
            " that calls send_request."
        )
        self.sent_requests.append((method, params))
        _ = timeout
        _ = await_reply_after_cancel
        # Mirror the transport: run the per-request response capture before
        # the request future resolves, without replacing the received runner
        # response/error. This covers both success and received-error
        # outcomes; capture faults are recorded on the completion. The fake
        # has no send-failure path, for which the real client drops hooks.
        if on_response is not None:
            try:
                on_response.capture()
            except Exception as error:
                on_response.error = error
        if self._exception is not None:
            raise self._exception
        return self._response

    def notify(self, method: str, params: typing.Any | None = None) -> None:
        self.sent_requests.append((method, params))

    async def notify_and_drain(
        self, method: str, params: typing.Any | None = None
    ) -> None:
        self.sent_requests.append((method, params))

    def force_kill(self) -> None:
        self.force_kill_called = True


def make_cancelled_error(message: str = "cancelled") -> finecode_jsonrpc.ErrorOnRequest:
    """Build the transport-level exception the ER client raises when the ER
    signals a genuine JSON-RPC cancellation (code == REQUEST_CANCELLED)."""
    return finecode_jsonrpc.ErrorOnRequest(
        error=ResponseError(code=finecode_jsonrpc.REQUEST_CANCELLED, message=message)
    )


def make_error_on_request(
    code: int, message: str = "boom"
) -> finecode_jsonrpc.ErrorOnRequest:
    """Build a transport-level exception carrying an arbitrary (non-cancellation) code."""
    return finecode_jsonrpc.ErrorOnRequest(
        error=ResponseError(code=code, message=message)
    )


def make_run_action_response(
    *,
    return_code: int = 0,
    result_by_format: dict | None = None,
    status: str | None = None,
    error: str | None = None,
) -> _internal_client_types.ErRunActionResponse:
    """Build an ER run-action response, hiding the wire-protocol id/jsonrpc
    fields callers never need to vary."""
    return _internal_client_types.ErRunActionResponse(
        id=1,
        jsonrpc="2.0",
        result=_internal_client_types.ErRunActionResult(
            return_code=return_code,
            result_by_format=result_by_format,
            status=status,
            error=error,
        ),
    )


def make_running_runner(
    *,
    working_dir_path: Path,
    env_name: str = "test_env",
    client: typing.Any | None = None,
) -> runner_client.ExtensionRunnerInfo:
    """Build an already-RUNNING ``ExtensionRunnerInfo``.

    Register it in a ``WorkspaceContext`` (see :func:`make_workspace_context`)
    so ``runner_manager.get_or_start_runner`` finds it immediately without
    starting a real subprocess.
    """
    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=working_dir_path,
        env_name=env_name,
        status=domain.ExtensionRunnerStatus.RUNNING,
        client=client if client is not None else FakeErClient(),
    )
    runner.initialized_event.set()
    return runner


def make_initializing_runner(
    *,
    working_dir_path: Path,
    env_name: str = "test_env",
    client: typing.Any | None = None,
) -> runner_client.ExtensionRunnerInfo:
    """Build an ``ExtensionRunnerInfo`` still ``INITIALIZING``.

    Mirrors :func:`make_running_runner`, but for tests exercising the window
    where a start attempt is in flight (or has stalled): the runner is
    registered and has a client attached — matching production, where
    ``runner.client`` is set immediately after construction, before
    ``client.start()`` is even called — but never reached ``RUNNING``.
    """
    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=working_dir_path,
        env_name=env_name,
        status=domain.ExtensionRunnerStatus.INITIALIZING,
        client=client if client is not None else FakeErClient(),
    )
    return runner


def make_single_action_project(
    *,
    dir_path: Path,
    action_name: str,
    handler_env: str = "test_env",
    action_source: str = "test.actions.TestAction",
    handler_source: str = "test.handlers.TestHandler",
) -> domain.ResolvedProject:
    """Build a minimal resolved project with a single action and single
    handler — just enough for the single-env dispatch path in
    ``proxy_utils.run_action``.
    """
    handler = domain.ActionHandler(
        name="test_handler",
        source=handler_source,
        config={},
        env=handler_env,
        dependencies=[],
    )
    action = domain.Action(
        name=action_name,
        source=action_source,
        handlers=[handler],
        config={},
    )
    collected = domain.CollectedProject(
        name="test_project",
        dir_path=dir_path,
        def_path=dir_path / "pyproject.toml",
        status=domain.ProjectStatus.CONFIG_VALID,
        env_configs={
            handler_env: domain.EnvConfig(
                runner_config=domain.RunnerConfig(debug=False)
            )
        },
        actions=[action],
        services=[],
        action_handler_configs={},
    )
    return domain.ResolvedProject.from_collected(collected)


def make_multi_env_action_project(
    *,
    dir_path: Path,
    action_name: str,
    handler_envs: list[str],
    action_source: str = "test.actions.TestAction",
    handler_source: str = "test.handlers.TestHandler",
) -> domain.ResolvedProject:
    """Build a minimal resolved project with one action whose handlers are
    spread across *handler_envs* (one handler per env, named ``handler_<env>``)
    — just enough for the multi-env concurrent dispatch path in
    ``proxy_utils._run_multi_env_concurrent``.
    """
    handlers = [
        domain.ActionHandler(
            name=f"handler_{env_name}",
            source=handler_source,
            config={},
            env=env_name,
            dependencies=[],
        )
        for env_name in handler_envs
    ]
    action = domain.Action(
        name=action_name,
        source=action_source,
        handlers=handlers,
        config={},
    )
    collected = domain.CollectedProject(
        name="test_project",
        dir_path=dir_path,
        def_path=dir_path / "pyproject.toml",
        status=domain.ProjectStatus.CONFIG_VALID,
        env_configs={
            env_name: domain.EnvConfig(runner_config=domain.RunnerConfig(debug=False))
            for env_name in handler_envs
        },
        actions=[action],
        services=[],
        action_handler_configs={},
    )
    return domain.ResolvedProject.from_collected(collected)


def make_workspace_context(
    *,
    project: domain.Project,
    runner: runner_client.ExtensionRunnerInfo,
    env_name: str = "test_env",
    extra_runners: dict[str, runner_client.ExtensionRunnerInfo] | None = None,
) -> context.WorkspaceContext:
    """Build a ``WorkspaceContext`` with *project* and *runner* pre-registered
    so ``runner_manager.get_or_start_runner`` finds the runner immediately.

    *extra_runners* registers additional env -> runner entries for the same
    project, for tests that exercise multi-env dispatch.
    """
    ws_context = context.WorkspaceContext(ws_dirs_paths=[project.dir_path])
    ws_context.ws_projects[project.dir_path] = project
    runners_by_env = {env_name: runner}
    if extra_runners is not None:
        runners_by_env.update(extra_runners)
    ws_context.ws_projects_extension_runners[project.dir_path] = runners_by_env
    return ws_context


@dataclasses.dataclass
class FakeRunnerFleet:
    """In-memory fleet of RUNNING runners for residency tests."""

    alive: int = 0
    peak_alive: int = 0
    starts: list[tuple[Path, str]] = dataclasses.field(default_factory=list)
    fail_starts: set[tuple[Path, str]] = dataclasses.field(default_factory=set)
    ignore_exit: set[tuple[Path, str]] = dataclasses.field(default_factory=set)

    async def start_runner(
        self, **kwargs: typing.Any
    ) -> runner_client.ExtensionRunnerInfo:
        project = kwargs.get("project_def", kwargs.get("project"))
        env_name = kwargs.get("env_name", "test_env")
        dir_path = project.dir_path if project is not None else Path("/fake")
        key = (dir_path, env_name)
        if key in self.fail_starts:
            from finecode.wm_server.runner import runner_manager

            raise runner_manager.RunnerFailedToStart(f"start failed for {env_name}")
        client = FakeErClient(readable_id=f"{dir_path}:{env_name}")
        client.configure_response(make_run_action_response())
        runner = runner_client.ExtensionRunnerInfo(
            working_dir_path=dir_path,
            env_name=env_name,
            status=domain.ExtensionRunnerStatus.RUNNING,
            client=client,
        )
        runner.initialized_event.set()
        orig_exit = client.notify

        def _exit_notify(method: str, params: typing.Any | None = None) -> None:
            orig_exit(method, params)
            if method == "exit" and key not in self.ignore_exit:
                try:
                    client.server_process_stopped.set()
                except Exception:
                    pass
                if runner.status == domain.ExtensionRunnerStatus.RUNNING:
                    runner.status = domain.ExtensionRunnerStatus.EXITED
                    self.alive -= 1

        client.notify = _exit_notify  # type: ignore[method-assign]
        orig_kill = client.force_kill

        def _kill() -> None:
            orig_kill()
            try:
                client.server_process_stopped.set()
            except Exception:
                pass
            if runner.status == domain.ExtensionRunnerStatus.RUNNING:
                runner.status = domain.ExtensionRunnerStatus.EXITED
                self.alive -= 1

        client.force_kill = _kill  # type: ignore[method-assign]
        client.server_process_stopped.set()
        # Alive counts from start until simulated exit; reset the event so
        # stop waits behave like a live process.
        client.server_process_stopped.clear()
        self.starts.append(key)
        self.alive += 1
        self.peak_alive = max(self.peak_alive, self.alive)
        return runner

    def install(self, monkeypatch: typing.Any) -> None:
        from finecode.wm_server.runner import runner_manager

        monkeypatch.setattr(runner_manager, "start_runner", self.start_runner)
