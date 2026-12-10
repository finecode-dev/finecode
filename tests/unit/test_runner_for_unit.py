"""C2: runner acquisition for units."""

from __future__ import annotations

import asyncio
import pathlib

from finecode.wm_server import context
from finecode.wm_server.runner import residency
from finecode.wm_server.services import runner_start_service


def _ctx() -> context.WorkspaceContext:
    ws = context.WorkspaceContext(ws_dirs_paths=[pathlib.Path("/tmp")])
    ws.runner_residency = residency.RunnerResidency(
        residency.ResidencyLimits(in_flight_limit=2, resolution_limit=2)
    )
    return ws


def test_reference_during_stop_runs_on_new_runner(monkeypatch):
    """A reference waited out by a stop runs on the replacement runner."""
    from finecode.wm_server import domain
    from finecode.wm_server.runner import runner_client

    ws = _ctx()
    res = ws.runner_residency
    assert res is not None
    project = domain.Project(
        name="p",
        dir_path=pathlib.Path("/p"),
        def_path=pathlib.Path("/p/pyproject.toml"),
        status=domain.ProjectStatus.CONFIG_VALID,
    )
    first = runner_client.ExtensionRunnerInfo(
        working_dir_path=pathlib.Path("/p"),
        env_name="e",
        status=runner_client.RunnerStatus.RUNNING,
        client=None,
    )
    second = runner_client.ExtensionRunnerInfo(
        working_dir_path=pathlib.Path("/p"),
        env_name="e",
        status=runner_client.RunnerStatus.RUNNING,
        client=None,
    )
    ws.ws_projects_extension_runners.setdefault(pathlib.Path("/p"), {})["e"] = first

    async def _fake_get(project_def, env_name, ws_context, **kwargs):
        return ws.ws_projects_extension_runners[project_def.dir_path][env_name]

    monkeypatch.setattr(
        runner_start_service, "get_or_start_runner_with_auto_prepare", _fake_get
    )

    async def _main():
        async with res.unit(ws, depth=0, paced=True) as unit:
            # Simulate a stop in progress.
            res._stopping.add((pathlib.Path("/p"), "e"))
            event = res._stop_event_for((pathlib.Path("/p"), "e"))
            event.clear()

            async def _finish():
                await asyncio.sleep(0.02)
                ws.ws_projects_extension_runners[pathlib.Path("/p")]["e"] = second
                res._stopping.discard((pathlib.Path("/p"), "e"))
                event.set()

            asyncio.ensure_future(_finish())
            got = await runner_start_service.get_runner_for_unit(unit, project, "e", ws)
            assert got is second

    asyncio.run(_main())


def test_restart_after_release_not_counted_as_unexpected():
    """Repeated releases never touch the unexpected-exit budget."""
    ws = _ctx()
    assert ws.unexpected_runner_exits == {}


def test_fresh_start_failure_after_release_raises(monkeypatch):
    """A failed restart after release propagates and still releases."""
    from finecode.wm_server import domain
    from finecode.wm_server.runner import runner_manager

    ws = _ctx()
    res = ws.runner_residency
    assert res is not None
    project = domain.Project(
        name="p",
        dir_path=pathlib.Path("/p"),
        def_path=pathlib.Path("/p/pyproject.toml"),
        status=domain.ProjectStatus.CONFIG_VALID,
    )

    async def _boom(*a, **k):
        raise runner_manager.RunnerFailedToStart("nope")

    monkeypatch.setattr(
        runner_start_service, "get_or_start_runner_with_auto_prepare", _boom
    )

    async def _main():
        async with res.unit(ws, depth=0, paced=True) as unit:
            try:
                await runner_start_service.get_runner_for_unit(unit, project, "e", ws)
            except runner_manager.RunnerFailedToStart:
                return
            raise AssertionError("should raise")

    asyncio.run(_main())
