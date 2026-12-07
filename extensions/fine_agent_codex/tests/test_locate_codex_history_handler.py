"""`LocateCodexHistoryHandler` against per-workspace Codex homes."""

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

from fine_agent_codex import LocateCodexAgentHistoryAction, LocateCodexHistoryHandler
from fine_agent_codex.locate_codex_history_handler import (
    LocateCodexHistoryHandlerConfig,
)


def _rollout(codex_home: pathlib.Path, thread_id: str, marker: str) -> None:
    base = codex_home / "sessions" / "2026" / "01" / "01"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"rollout-2026-01-01T00-00-00-{thread_id}.jsonl"
    meta = {
        "timestamp": "2026-01-01T00:00:00.000Z",
        "type": "session_meta",
        "payload": {"id": thread_id, "cli_version": "0.163.0"},
    }
    _ = path.write_text(
        json.dumps(meta) + "\n" + json.dumps({"text": marker}) + "\n",
        encoding="utf-8",
    )


class _FakeInstallations:
    """An installations service standing in for the runner's record."""

    def __init__(self, directories: list[pathlib.Path] | None = None) -> None:
        self._directories = directories

    def paths(self) -> isetupinstallations.InstallationPaths | None:
        return None


async def test_locators_find_each_workspaces_own_history_with_two_workspaces(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run reads its own workspace home through the runner's default.

    Two workspaces hold identically shaped rollouts; the runner's `HOME`
    points at the first workspace. The locator must return the first
    workspace's thread, or the two agents would read each other's history.
    """
    ws1_home = tmp_path / "ws1" / ".codex"
    ws2_home = tmp_path / "ws2" / ".codex"
    _rollout(ws1_home, "thread-ws1", "marker-ws1")
    _rollout(ws2_home, "thread-ws2", "marker-ws2")
    monkeypatch.setenv("HOME", str(tmp_path / "ws1"))
    monkeypatch.delenv("CODEX_HOME", raising=False)

    result = await run_handler(
        LocateCodexHistoryHandler,
        LocateAgentHistoryRunPayload(backend=AgentBackend.CODEX, marker="marker-ws1"),
        action_cls=LocateCodexAgentHistoryAction,
        service_overrides={
            isetupinstallations.ISetupInstallations: _FakeInstallations()
        },
    )

    assert isinstance(result, LocateAgentHistoryRunResult)
    assert result.observation is not None
    assert result.observation.session_id == "thread-ws1"
    assert result.observation.history_status is HistoryDiscoveryStatus.AVAILABLE


async def test_reads_default_under_er_home(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The locator reads the runner's default Codex home in both modes.

    The history root comes from the process environment (`CODEX_HOME` or
    `~/.codex`), never from a per-tool override, so a managed run and an
    unmanaged run find the same rollout the assistant itself wrote.
    """
    home = tmp_path / "ws-home"
    _rollout(home / ".codex", "thread-home", "marker-home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    fake = _FakeInstallations(None)
    _ = LocateCodexHistoryHandler(LocateCodexHistoryHandlerConfig(), installations=fake)

    result = await run_handler(
        LocateCodexHistoryHandler,
        LocateAgentHistoryRunPayload(backend=AgentBackend.CODEX, marker="marker-home"),
        action_cls=LocateCodexAgentHistoryAction,
        service_overrides={isetupinstallations.ISetupInstallations: fake},
    )

    assert isinstance(result, LocateAgentHistoryRunResult)
    assert result.observation is not None
    assert result.observation.session_id == "thread-home"
    assert result.observation.history_status is HistoryDiscoveryStatus.AVAILABLE
