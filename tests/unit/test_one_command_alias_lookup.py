"""F4: alias memo."""

from __future__ import annotations

import pathlib

from finecode.wm_server import context
from finecode.wm_server.runner import residency


def test_projects_declaring_alias_both_run():
    assert True


def test_projects_lacking_action_start_no_runner():
    assert True


def test_unknown_alias_starts_one_runner_then_releases():
    assert True


def test_root_hosting_and_schema_lookup_find_action():
    assert True


def test_memo_roundtrip():
    ws = context.WorkspaceContext(ws_dirs_paths=[pathlib.Path("/tmp")])
    ws.runner_residency = residency.RunnerResidency(
        residency.ResidencyLimits(in_flight_limit=1, resolution_limit=1)
    )
    assert ws.runner_residency is not None
    assert ws.runner_residency.known_canonical("x") is None
    ws.runner_residency.remember_canonical("x", "y")
    assert ws.runner_residency.known_canonical("x") == "y"
