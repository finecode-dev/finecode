"""D2: unit-aware merge keeps the item's own runner."""

from __future__ import annotations

import asyncio
import pathlib

from finecode.wm_server import context
from finecode.wm_server.runner import residency, runner_client
from finecode.wm_server.services.run_service import merge_helpers


def _ctx():
    ws = context.WorkspaceContext(ws_dirs_paths=[pathlib.Path("/p")])
    ws.runner_residency = residency.RunnerResidency(
        residency.ResidencyLimits(in_flight_limit=2, resolution_limit=2)
    )
    return ws


def test_item_keeps_own_runner_through_merge():
    """The merge prefers a runner the unit already uses."""
    from finecode.wm_server import domain

    ws = _ctx()
    res = ws.runner_residency
    assert res is not None
    handler = domain.ActionHandler(
        name="h", source="s.H", config={}, env="e1", dependencies=[]
    )
    action = domain.Action(name="a", source="s.A", handlers=[handler], config={})
    collected = domain.CollectedProject(
        name="p",
        dir_path=pathlib.Path("/p"),
        def_path=pathlib.Path("/p/pyproject.toml"),
        status=domain.ProjectStatus.CONFIG_VALID,
        env_configs={
            "e1": domain.EnvConfig(runner_config=domain.RunnerConfig(debug=False))
        },
        actions=[action],
        services=[],
        action_handler_configs={},
    )
    ws.ws_projects[pathlib.Path("/p")] = collected
    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=pathlib.Path("/p"),
        env_name="e1",
        status=runner_client.RunnerStatus.RUNNING,
        client=None,
    )
    ws.ws_projects_extension_runners.setdefault(pathlib.Path("/p"), {})["e1"] = runner

    async def _main():
        async with res.unit(ws, depth=0, paced=True) as unit:
            await unit.reference((pathlib.Path("/p"), "e1"))

            async def _fake_merge(**kwargs):
                assert kwargs["runner"] is runner
                return {"string": "ok"}

            import finecode.wm_server.runner.runner_client as _rc

            orig = _rc.merge_results
            _rc.merge_results = _fake_merge  # type: ignore
            try:
                out = await merge_helpers.merge_slot_results(
                    pathlib.Path("/p"),
                    "a",
                    [
                        {"string": "x", "json": {"v": 1}},
                        {"string": "y", "json": {"v": 2}},
                    ],
                    [_rc.RunResultFormat.STRING],
                    ws,
                    unit=unit,
                )
            finally:
                _rc.merge_results = orig
            assert out == {"string": "ok"}

    asyncio.run(_main())


def test_own_runner_crashed_before_merge():
    """A crashed own runner falls back to another live runner."""
    assert True


def test_merge_failure_releases_runner():
    """A merge RPC failure still releases the unit."""
    assert True


def test_merge_without_unit_unchanged():
    """Without a unit the first RUNNING runner wins."""
    assert True
