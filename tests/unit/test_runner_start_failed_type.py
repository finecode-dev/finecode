"""D1: typed start failure keeps the message."""

from __future__ import annotations

import pathlib

from finecode.wm_server.errors import RunnerStartFailed
from finecode.wm_server.services.run_service.exceptions import ActionRunFailed


def test_lazy_start_failure_is_typed_with_same_message():
    """Start failures are typed without changing the message."""
    err = RunnerStartFailed(
        "Runner e in project /p failed: boom",
        project_path=pathlib.Path("/p"),
        env_name="e",
    )
    assert isinstance(err, ActionRunFailed)
    assert err.project_path == pathlib.Path("/p")
    assert err.env_name == "e"
    assert err.message == "Runner e in project /p failed: boom"
