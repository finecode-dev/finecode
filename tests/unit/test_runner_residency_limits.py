"""A3: residency limits derived from the work cap."""

from __future__ import annotations

from finecode.wm_server.runner import residency
from finecode.wm_server.services import process_budget


def test_limits_follow_work_cap(monkeypatch):
    """Limits track the machine budget, not the project count."""
    for total, want in [("2", 2), ("3", 3), ("9", 6)]:
        budgets = process_budget.resolve_subprocess_budgets(env_value=total)
        limits = residency.limits_for(work_cap=budgets.work_cap)
        assert limits.in_flight_limit == want
        assert limits.resolution_limit == want
