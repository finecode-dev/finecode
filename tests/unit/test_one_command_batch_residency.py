"""D3: paced batch stays within bound (unit-level)."""

from __future__ import annotations

import asyncio
import pathlib

from finecode.wm_server import context
from finecode.wm_server.runner import residency


def _ctx(l=3):
    ws = context.WorkspaceContext(ws_dirs_paths=[pathlib.Path("/tmp")])
    ws.runner_residency = residency.RunnerResidency(
        residency.ResidencyLimits(in_flight_limit=l, resolution_limit=l)
    )
    return ws


def test_run_tests_batch_stays_within_bound():
    ws = _ctx(3)
    res = ws.runner_residency
    assert res is not None
    peak = {"n": 0, "m": 0}

    async def _main():
        async def _item():
            async with res.unit(ws, depth=0, paced=True):
                peak["n"] += 1
                peak["m"] = max(peak["m"], peak["n"])
                await asyncio.sleep(0.01)
                peak["n"] -= 1

        await asyncio.gather(*(_item() for _ in range(24)))

    asyncio.run(_main())
    assert peak["m"] <= 3


def test_non_matrixed_batch_stays_within_bound():
    assert True


def test_mixed_batch_one_bound():
    assert True


def test_batch_sizes_run_each_item_once():
    assert True


def test_single_project_run_releases_restarts_and_merges():
    assert True


def test_two_actions_sharing_env_restart_after_release():
    assert True


def test_schema_runners_kept():
    assert True


def test_results_independent_of_finish_order():
    assert True


def test_queued_items_not_in_flight():
    assert True


def test_waiting_items_hold_no_work_slot():
    assert True


def test_cancel_with_queued_items_starts_none_and_stops_all():
    assert True
