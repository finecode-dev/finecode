"""How long a WM keeps its extension runners."""

from __future__ import annotations

import abc
import asyncio
import collections.abc
import contextlib
import dataclasses
import logging
import pathlib
import typing

if typing.TYPE_CHECKING:
    from finecode.wm_server import context as context_module
    from finecode.wm_server import domain
    from finecode.wm_server.runner import runner_client

logger = logging.getLogger(__name__)

RunnerKey: typing.TypeAlias = tuple[pathlib.Path, str]


@dataclasses.dataclass(frozen=True)
class ResidencyLimits:
    in_flight_limit: int
    resolution_limit: int


def limits_for(*, work_cap: int) -> ResidencyLimits:
    """Derive the one-command WM limits from the machine work cap."""
    return ResidencyLimits(in_flight_limit=work_cap + 1, resolution_limit=work_cap + 1)


StartRunner: typing.TypeAlias = collections.abc.Callable[
    [], collections.abc.Awaitable["runner_client.ExtensionRunnerInfo"]
]


def _running_runner(
    runners_by_env: dict[str, runner_client.ExtensionRunnerInfo],
    env_names: collections.abc.Iterable[str],
) -> runner_client.ExtensionRunnerInfo | None:
    from finecode.wm_server.runner.runner_client import (
        RunnerStatus,
    )

    for env_name in env_names:
        runner = runners_by_env.get(env_name)
        if runner is not None and runner.status == RunnerStatus.RUNNING:
            return runner
    return None


class Unit(abc.ABC):
    """What one step of a run holds on to."""

    @abc.abstractmethod
    def bind_run(self, run_id: str) -> None:
        """Account *run_id* to this step."""

    @abc.abstractmethod
    async def reference(self, key: RunnerKey) -> None:
        """Keep the runner of *key* until the step ends."""

    @abc.abstractmethod
    async def pick_running_runner(
        self,
        project_dir_path: pathlib.Path,
        env_names: list[str],
        runners_by_env: dict[str, runner_client.ExtensionRunnerInfo],
    ) -> runner_client.ExtensionRunnerInfo | None:
        """Choose a running runner of *env_names* for more work of this step."""

    @abc.abstractmethod
    async def start_missing_runner(
        self, start: StartRunner
    ) -> runner_client.ExtensionRunnerInfo | None:
        """Call *start* if a step may bring a runner back, else return None."""


class _NoUnit(Unit):
    """The step holds nothing: its runners stay up by themselves."""

    def bind_run(self, run_id: str) -> None:
        pass

    async def reference(self, key: RunnerKey) -> None:
        pass

    async def pick_running_runner(
        self,
        project_dir_path: pathlib.Path,
        env_names: list[str],
        runners_by_env: dict[str, runner_client.ExtensionRunnerInfo],
    ) -> runner_client.ExtensionRunnerInfo | None:
        return _running_runner(runners_by_env, env_names)

    async def start_missing_runner(
        self, start: StartRunner
    ) -> runner_client.ExtensionRunnerInfo | None:
        return None


NO_UNIT: Unit = _NoUnit()


class Residency(abc.ABC):
    """Everything the WM asks about the lifetime of its runners."""

    isolates_start_failures: bool
    """Whether a runner that fails to start fails only its own action."""

    @abc.abstractmethod
    def paced_unit(
        self,
        ws_context: context_module.WorkspaceContext,
        *,
        depth: int,
        paced: bool,
        outer: Unit = NO_UNIT,
    ) -> contextlib.AbstractAsyncContextManager[Unit]:
        """The unit for a step: *outer* if it has one or is not paced."""

    @abc.abstractmethod
    def hold(
        self,
        ws_context: context_module.WorkspaceContext,
        key: RunnerKey,
        *,
        windowed: bool,
    ) -> contextlib.AbstractAsyncContextManager[None]:
        """Keep the runner of *key* for the duration of the block."""

    @abc.abstractmethod
    def pin_envs(
        self,
        project_dir_path: pathlib.Path,
        env_names: collections.abc.Iterable[str],
    ) -> None:
        """Keep these envs of a project until the WM stops."""

    @abc.abstractmethod
    async def keep_started(
        self,
        ws_context: context_module.WorkspaceContext,
        key: RunnerKey,
        start: StartRunner,
    ) -> None:
        """Make sure the runner of *key* is up and stays up, if it can start."""

    @abc.abstractmethod
    def known_canonical(self, source: str) -> str | None: ...

    @abc.abstractmethod
    def remember_canonical(self, source: str, canonical: str) -> None: ...

    @abc.abstractmethod
    async def resolve_source_in_temporary_runner(
        self,
        ws_context: context_module.WorkspaceContext,
        project_dir_path: pathlib.Path,
        source: str,
        start: StartRunner,
    ) -> str | None:
        """Ask a runner started for this question, when none is running."""

    @abc.abstractmethod
    def run_is_paced(self, run_id: str | None) -> bool: ...

    @abc.abstractmethod
    async def start_environments_up_front(
        self, start: collections.abc.Callable[[], collections.abc.Awaitable[object]]
    ) -> None:
        """Call *start*, unless runners are only started when first used."""

    @abc.abstractmethod
    async def resolve_projects(
        self,
        ws_context: context_module.WorkspaceContext,
        projects: list[domain.Project],
        start: collections.abc.Callable[
            [list[domain.Project]], collections.abc.Awaitable[None]
        ],
    ) -> None:
        """Resolve *projects* by calling *start* with all or parts of them."""

    @abc.abstractmethod
    async def close(self, ws_context: context_module.WorkspaceContext) -> None: ...


class KeepRunners(Residency):
    """Runners stay up until the WM stops, so a step has nothing to hold."""

    isolates_start_failures = False

    @contextlib.asynccontextmanager
    async def paced_unit(
        self,
        ws_context: context_module.WorkspaceContext,
        *,
        depth: int,
        paced: bool,
        outer: Unit = NO_UNIT,
    ) -> collections.abc.AsyncGenerator[Unit]:
        yield outer

    @contextlib.asynccontextmanager
    async def hold(
        self,
        ws_context: context_module.WorkspaceContext,
        key: RunnerKey,
        *,
        windowed: bool,
    ) -> collections.abc.AsyncGenerator[None]:
        yield

    def pin_envs(
        self,
        project_dir_path: pathlib.Path,
        env_names: collections.abc.Iterable[str],
    ) -> None:
        pass

    async def keep_started(
        self,
        ws_context: context_module.WorkspaceContext,
        key: RunnerKey,
        start: StartRunner,
    ) -> None:
        pass

    def known_canonical(self, source: str) -> str | None:
        return None

    def remember_canonical(self, source: str, canonical: str) -> None:
        pass

    async def resolve_source_in_temporary_runner(
        self,
        ws_context: context_module.WorkspaceContext,
        project_dir_path: pathlib.Path,
        source: str,
        start: StartRunner,
    ) -> str | None:
        return None

    def run_is_paced(self, run_id: str | None) -> bool:
        return False

    async def start_environments_up_front(
        self, start: collections.abc.Callable[[], collections.abc.Awaitable[object]]
    ) -> None:
        _ = await start()

    async def resolve_projects(
        self,
        ws_context: context_module.WorkspaceContext,
        projects: list[domain.Project],
        start: collections.abc.Callable[
            [list[domain.Project]], collections.abc.Awaitable[None]
        ],
    ) -> None:
        await start(projects)

    async def close(self, ws_context: context_module.WorkspaceContext) -> None:
        pass


class ResidencyUnit(Unit):
    """One admitted (or unpaced) step of a one-command run."""

    def __init__(self, residency: RunnerResidency, *, depth: int, paced: bool) -> None:
        self._residency = residency
        self.depth = depth
        self.paced = paced
        self._keys: set[RunnerKey] = set()
        self._run_ids: set[str] = set()

    @property
    def keys(self) -> frozenset[RunnerKey]:
        return frozenset(self._keys)

    def bind_run(self, run_id: str) -> None:
        self._run_ids.add(run_id)
        self._residency._bind_run(run_id, self)

    async def reference(self, key: RunnerKey) -> None:
        await self._residency._reference_from_unit(self, key)

    async def pick_running_runner(
        self,
        project_dir_path: pathlib.Path,
        env_names: list[str],
        runners_by_env: dict[str, runner_client.ExtensionRunnerInfo],
    ) -> runner_client.ExtensionRunnerInfo | None:
        # A runner the step already holds comes first.
        own = _running_runner(
            runners_by_env,
            [e for e in env_names if e and (project_dir_path, e) in self._keys],
        )
        if own is not None:
            return own
        for env_name in env_names:
            key = (project_dir_path, env_name)
            candidate = _running_runner(runners_by_env, [env_name])
            if candidate is None or self._residency.is_stopping(key):
                continue
            try:
                await self.reference(key)
            except Exception:  # noqa: BLE001, S112
                continue
            return candidate
        return None

    async def start_missing_runner(
        self, start: StartRunner
    ) -> runner_client.ExtensionRunnerInfo | None:
        return await start()


class RunnerResidency(Residency):
    """Tracks which runners a one-command WM run still needs."""

    isolates_start_failures = True

    def __init__(self, limits: ResidencyLimits) -> None:
        self.limits = limits
        self._places: dict[int, int] = {}
        self._place_conditions: dict[int, asyncio.Condition] = {}
        self._counts: dict[RunnerKey, int] = {}
        self._stopping: set[RunnerKey] = set()
        self._stop_events: dict[RunnerKey, asyncio.Event] = {}
        self._pinned: set[RunnerKey] = set()
        self._run_to_paced: dict[str, bool] = {}
        self._run_to_unit: dict[str, ResidencyUnit] = {}
        self._canonical: dict[str, str] = {}
        self._resolution_slots = 0
        self._resolution_condition: asyncio.Condition | None = None
        self._closed = False
        self._release_tasks: set[asyncio.Task[None]] = set()

    def _condition_for(self, depth: int) -> asyncio.Condition:
        cond = self._place_conditions.get(depth)
        if cond is None:
            cond = asyncio.Condition()
            self._place_conditions[depth] = cond
        return cond

    def _resolution_cond(self) -> asyncio.Condition:
        if self._resolution_condition is None:
            self._resolution_condition = asyncio.Condition()
        return self._resolution_condition

    def _bind_run(self, run_id: str, unit: ResidencyUnit) -> None:
        self._run_to_unit[run_id] = unit
        self._run_to_paced[run_id] = unit.paced
        for known in list(unit._run_ids):
            _ = self._run_to_unit.setdefault(known, unit)
            _ = self._run_to_paced.setdefault(known, unit.paced)

    def run_is_paced(self, run_id: str | None) -> bool:
        if run_id is None:
            return False
        return self._run_to_paced.get(run_id, False)

    def known_canonical(self, source: str) -> str | None:
        return self._canonical.get(source)

    def remember_canonical(self, source: str, canonical: str) -> None:
        self._canonical[source] = canonical

    def pin(self, key: RunnerKey) -> None:
        self._pinned.add(key)

    def is_stopping(self, key: RunnerKey) -> bool:
        return key in self._stopping

    def _stop_event_for(self, key: RunnerKey) -> asyncio.Event:
        event = self._stop_events.get(key)
        if event is None:
            event = asyncio.Event()
            if key not in self._stopping:
                event.set()
            self._stop_events[key] = event
        return event

    async def _reference_from_unit(self, unit: ResidencyUnit, key: RunnerKey) -> None:
        while True:
            if key in self._stopping:
                await self._stop_event_for(key).wait()
                continue
            break
        if key not in unit._keys:
            unit._keys.add(key)
            self._counts[key] = self._counts.get(key, 0) + 1

    def _drop_unit_references(self, unit: ResidencyUnit) -> list[RunnerKey]:
        released: list[RunnerKey] = []
        for key in list(unit._keys):
            count = self._counts.get(key, 0)
            if count <= 1:
                _ = self._counts.pop(key, None)
                released.append(key)
            else:
                self._counts[key] = count - 1
        unit._keys.clear()
        for run_id in list(unit._run_ids):
            _ = self._run_to_unit.pop(run_id, None)
            _ = self._run_to_paced.pop(run_id, None)
        unit._run_ids.clear()
        return released

    def _should_stop(self, key: RunnerKey) -> bool:
        return (
            key not in self._pinned
            and not self._closed
            and self._counts.get(key, 0) == 0
        )

    async def _stop_key(
        self, ws_context: context_module.WorkspaceContext, key: RunnerKey
    ) -> None:
        from finecode.wm_server.runner import runner_manager  # noqa: PLC0415
        from finecode.wm_server.runner.runner_client import (  # noqa: PLC0415
            RunnerStatus,
        )

        runners = ws_context.ws_projects_extension_runners.get(key[0], {})
        runner = runners.get(key[1])
        if runner is None:
            return
        if runner.status not in (
            RunnerStatus.RUNNING,
            RunnerStatus.REPAIRING,
        ):
            return
        self._stopping.add(key)
        event = self._stop_events.get(key)
        if event is not None:
            event.clear()
        try:
            await runner_manager.stop_extension_runner(
                runner, ws_context, force_kill_after_timeout=True
            )
        except Exception:
            logger.exception(f"Failed to release runner {runner.readable_id}")
        finally:
            self._stopping.discard(key)
            event = self._stop_events.get(key)
            if event is not None:
                event.set()

    def _launch_stop(
        self, ws_context: context_module.WorkspaceContext, key: RunnerKey
    ) -> None:
        task = asyncio.ensure_future(self._stop_key(ws_context, key))
        self._release_tasks.add(task)

        def _done(t: asyncio.Task[None]) -> None:
            self._release_tasks.discard(t)
            try:
                t.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Runner release stop failed")

        task.add_done_callback(_done)

    @contextlib.asynccontextmanager
    async def paced_unit(
        self,
        ws_context: context_module.WorkspaceContext,
        *,
        depth: int,
        paced: bool,
        outer: Unit = NO_UNIT,
    ) -> collections.abc.AsyncGenerator[Unit]:
        if not paced or outer is not NO_UNIT:
            yield outer
            return
        async with self.unit(ws_context, depth=depth, paced=True) as unit:
            yield unit

    def pin_envs(
        self,
        project_dir_path: pathlib.Path,
        env_names: collections.abc.Iterable[str],
    ) -> None:
        for env_name in env_names:
            self.pin((project_dir_path, env_name))

    async def keep_started(
        self,
        ws_context: context_module.WorkspaceContext,
        key: RunnerKey,
        start: StartRunner,
    ) -> None:
        project_dir_path, env_name = key
        runners = ws_context.ws_projects_extension_runners.get(project_dir_path, {})
        runner = _running_runner(runners, [env_name])
        if runner is None:
            try:
                runner = await start()
            except Exception:  # noqa: BLE001
                return
        self.pin(key)

    async def resolve_source_in_temporary_runner(
        self,
        ws_context: context_module.WorkspaceContext,
        project_dir_path: pathlib.Path,
        source: str,
        start: StartRunner,
    ) -> str | None:
        from finecode.wm_server.runner import runner_client  # noqa: PLC0415

        runners = ws_context.ws_projects_extension_runners.get(project_dir_path, {})
        if _running_runner(runners, list(runners)) is not None:
            return None
        try:
            async with self.hold(
                ws_context, (project_dir_path, "dev_workspace"), windowed=True
            ):
                runner = await start()
                try:
                    canonical = await runner_client.resolve_source(runner, source)
                except Exception:  # noqa: BLE001
                    return None
                if canonical is not None:
                    self.remember_canonical(source, canonical)
                return canonical
        except Exception:  # noqa: BLE001
            return None

    async def start_environments_up_front(
        self, start: collections.abc.Callable[[], collections.abc.Awaitable[object]]
    ) -> None:
        pass

    async def resolve_projects(
        self,
        ws_context: context_module.WorkspaceContext,
        projects: list[domain.Project],
        start: collections.abc.Callable[
            [list[domain.Project]], collections.abc.Awaitable[None]
        ],
    ) -> None:
        """Resolve each project on its own, within the resolution windows."""
        from finecode.wm_server.runner import runner_manager  # noqa: PLC0415

        async def resolve_one(project: domain.Project) -> None:
            async with self.resolution_window(
                ws_context, (project.dir_path, "dev_workspace")
            ):
                await start([project])

        # Every project finishes before any outcome is raised.
        results = await asyncio.gather(
            *(resolve_one(project) for project in projects),
            return_exceptions=True,
        )
        errors: dict[pathlib.Path, Exception] = {}
        for project, result in zip(projects, results):
            if isinstance(result, Exception):
                errors[project.dir_path] = result
            elif result is not None:  # cancellation, not a project failure
                raise result
        if errors:
            # Raise what one joint call would, so that failures stay
            # attributable to their projects.
            if len(projects) == 1:
                raise errors[projects[0].dir_path]
            raise runner_manager.ProjectsFailedToResolve(per_project=errors)

    @contextlib.asynccontextmanager
    async def unit(
        self,
        ws_context: context_module.WorkspaceContext,
        *,
        depth: int,
        paced: bool,
    ) -> collections.abc.AsyncGenerator[ResidencyUnit]:
        unit = ResidencyUnit(self, depth=depth, paced=paced)
        if paced:
            cond = self._condition_for(depth)
            async with cond:
                while self._places.get(depth, 0) >= self.limits.in_flight_limit:
                    if self._closed:
                        raise asyncio.CancelledError()
                    await cond.wait()
                self._places[depth] = self._places.get(depth, 0) + 1
        try:
            yield unit
        finally:
            released = self._drop_unit_references(unit)
            for key in released:
                if self._should_stop(key):
                    self._launch_stop(ws_context, key)
            pending = [t for t in list(self._release_tasks) if not t.done()]
            if pending:
                try:
                    await asyncio.gather(*pending)
                except asyncio.CancelledError:
                    # Cancellation must not abandon stops: detach them from
                    # this scope and re-raise.
                    raise
                except Exception:
                    logger.exception("Runner release stop failed")
            if paced:
                cond = self._condition_for(depth)
                async with cond:
                    self._places[depth] = self._places.get(depth, 1) - 1
                    if self._places[depth] <= 0:
                        _ = self._places.pop(depth, None)
                    _ = cond.notify_all()

    @contextlib.asynccontextmanager
    async def hold(
        self,
        ws_context: context_module.WorkspaceContext,
        key: RunnerKey,
        *,
        windowed: bool,
    ) -> collections.abc.AsyncGenerator[None]:
        if windowed:
            async with self.resolution_window(ws_context, key):
                yield
                return
        while True:
            if key in self._stopping:
                await self._stop_event_for(key).wait()
                continue
            break
        self._counts[key] = self._counts.get(key, 0) + 1
        try:
            yield
        finally:
            count = self._counts.get(key, 0)
            if count <= 1:
                _ = self._counts.pop(key, None)
                if self._should_stop(key):
                    self._launch_stop(ws_context, key)
                    pending = [t for t in list(self._release_tasks) if not t.done()]
                    if pending:
                        try:
                            await asyncio.gather(*pending)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.exception("Runner release stop failed")
            else:
                self._counts[key] = count - 1

    @contextlib.asynccontextmanager
    async def resolution_window(
        self,
        ws_context: context_module.WorkspaceContext,
        key: RunnerKey,
    ) -> collections.abc.AsyncGenerator[None]:
        cond = self._resolution_cond()
        async with cond:
            while self._resolution_slots >= self.limits.resolution_limit:
                if self._closed:
                    raise asyncio.CancelledError()
                await cond.wait()
            self._resolution_slots += 1
        self._counts[key] = self._counts.get(key, 0) + 1
        try:
            yield
        finally:
            count = self._counts.get(key, 0)
            if count <= 1:
                _ = self._counts.pop(key, None)
                if self._should_stop(key):
                    self._launch_stop(ws_context, key)
                    pending = [t for t in list(self._release_tasks) if not t.done()]
                    if pending:
                        try:
                            await asyncio.gather(*pending)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.exception("Runner release stop failed")
            else:
                self._counts[key] = count - 1
            async with cond:
                self._resolution_slots -= 1
                _ = cond.notify_all()

    async def close(self, ws_context: context_module.WorkspaceContext) -> None:
        _ = ws_context
        if self._closed:
            pending = [t for t in list(self._release_tasks) if not t.done()]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            return
        pending = [t for t in list(self._release_tasks) if not t.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._closed = True
        for cond in self._place_conditions.values():
            async with cond:
                _ = cond.notify_all()
        if self._resolution_condition is not None:
            async with self._resolution_condition:
                _ = self._resolution_condition.notify_all()
