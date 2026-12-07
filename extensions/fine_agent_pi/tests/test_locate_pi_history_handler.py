"""`LocatePiHistoryHandler` against per-workspace Pi agent directories."""

from __future__ import annotations

import json
import pathlib

import pytest
from fine_agent.history_types import AgentBackend, HistoryDiscoveryStatus
from fine_agent.locate_agent_history_action import (
    LocateAgentHistoryRunPayload,
    LocateAgentHistoryRunResult,
)
from finecode_extension_api.interfaces import isetupinstallations
from finecode_extension_runner.testing import run_handler

from fine_agent_pi import LocatePiAgentHistoryAction, LocatePiHistoryHandler


def _session(sessions_root: pathlib.Path, session_id: str, marker: str) -> None:
    sessions_root.mkdir(parents=True, exist_ok=True)
    path = sessions_root / f"{session_id}.jsonl"
    header = {"type": "session", "id": session_id, "version": 1}
    _ = path.write_text(
        json.dumps(header) + "\n" + json.dumps({"text": marker}) + "\n",
        encoding="utf-8",
    )


class _FakeInstallations:
    """An installations service standing in for the runner's record."""

    def paths(self) -> isetupinstallations.InstallationPaths | None:
        return None


async def test_locators_find_each_workspaces_own_history_with_two_workspaces(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A managed run reads its own workspace home, never the ambient sessions dir.

    Two workspaces hold sessions with distinct markers; the ambient
    `PI_CODING_AGENT_SESSION_DIR` points at the second workspace. The locator
    must return the first workspace's session, or the two agents would read
    each other's history.
    """
    ws1_home = tmp_path / "ws1" / ".pi"
    ws2_sessions = tmp_path / "ws2" / ".pi" / "agent" / "sessions"
    _session(ws1_home / "agent" / "sessions", "sess-ws1", "marker-ws1")
    _session(ws2_sessions, "sess-ws2", "marker-ws2")
    monkeypatch.setenv("HOME", str(tmp_path / "ws1"))
    monkeypatch.delenv("PI_CODING_AGENT_SESSION_DIR", raising=False)

    result = await run_handler(
        LocatePiHistoryHandler,
        LocateAgentHistoryRunPayload(backend=AgentBackend.PI, marker="marker-ws1"),
        action_cls=LocatePiAgentHistoryAction,
        service_overrides={
            isetupinstallations.ISetupInstallations: _FakeInstallations()
        },
    )

    assert isinstance(result, LocateAgentHistoryRunResult)
    assert result.observation is not None
    assert result.observation.session_id == "sess-ws1"
    assert result.observation.history_status is HistoryDiscoveryStatus.AVAILABLE


async def test_reads_pi_agent_dir_under_er_home(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The locator reads the runner's default Pi agent directory in both modes.

    The sessions root comes from the process environment (the session
    directory override or `~/.pi/agent/sessions`), never from a per-tool
    override, so a managed run and an unmanaged run find the same session
    the assistant itself wrote.
    """
    from finecode_extension_api.interfaces import isetupinstallations

    from fine_agent_pi.locate_pi_history_handler import (
        LocatePiHistoryHandler,
        LocatePiHistoryHandlerConfig,
    )

    home = tmp_path / "ws-home"
    _session(home / ".pi" / "agent" / "sessions", "sess-home", "marker-home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PI_CODING_AGENT_SESSION_DIR", raising=False)
    fake = _FakeInstallations()
    _ = LocatePiHistoryHandler(LocatePiHistoryHandlerConfig(), installations=fake)

    result = await run_handler(
        LocatePiHistoryHandler,
        LocateAgentHistoryRunPayload(backend=AgentBackend.PI, marker="marker-home"),
        action_cls=LocatePiAgentHistoryAction,
        service_overrides={isetupinstallations.ISetupInstallations: fake},
    )

    assert isinstance(result, LocateAgentHistoryRunResult)
    assert result.observation is not None
    assert result.observation.session_id == "sess-home"
    assert result.observation.history_status is HistoryDiscoveryStatus.AVAILABLE
