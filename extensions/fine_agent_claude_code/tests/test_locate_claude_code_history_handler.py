"""`LocateClaudeCodeHistoryHandler` against a fake Claude config directory."""

from __future__ import annotations

import json
import pathlib

import pytest
from fine_agent.history_types import (
    AgentBackend,
    HistoryDiscoveryStatus,
    UsageSource,
)
from fine_agent.locate_agent_history_action import (
    LocateAgentHistoryRunPayload,
    LocateAgentHistoryRunResult,
)
from finecode_extension_api import code_action
from finecode_extension_api.interfaces import isetupinstallations
from finecode_extension_runner.testing import run_handler

from fine_agent_claude_code import (
    LocateClaudeCodeAgentHistoryAction,
    LocateClaudeCodeHistoryHandler,
)
from fine_agent_claude_code.locate_claude_code_history_handler import (
    LocateClaudeCodeHistoryHandlerConfig,
)


def _session(root: pathlib.Path, session_id: str, *lines: str) -> None:
    path = root / "projects" / "proj" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [json.dumps({"type": "user", "sessionId": session_id}), *lines]
    _ = path.write_text("\n".join(records) + "\n", encoding="utf-8")


async def _locate(payload: LocateAgentHistoryRunPayload) -> LocateAgentHistoryRunResult:
    result = await run_handler(
        LocateClaudeCodeHistoryHandler,
        payload,
        action_cls=LocateClaudeCodeAgentHistoryAction,
    )
    assert isinstance(result, LocateAgentHistoryRunResult)
    return result


async def test_session_without_id_is_found_by_its_marker(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _session(tmp_path, "sess-1", json.dumps({"content": "recorded fc-m-1"}))
    _session(tmp_path, "sess-2")

    result = await _locate(
        LocateAgentHistoryRunPayload(backend=AgentBackend.CLAUDE_CODE, marker="fc-m-1")
    )

    assert result.observation is not None
    assert result.observation.session_id == "sess-1"
    assert result.observation.history_status is HistoryDiscoveryStatus.AVAILABLE
    # Nobody drove this session, so no usage was observed.
    assert result.observation.usage_provenance.token_source is UsageSource.UNKNOWN


class _FakeInstallations:
    """An installations service standing in for the runner's record."""

    def paths(self) -> isetupinstallations.InstallationPaths | None:
        return None


async def test_locators_find_each_workspaces_own_history_with_two_workspaces(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A managed run reads its own workspace home, never the ambient config dir.

    Two workspaces hold identically marked sessions; the ambient
    `CLAUDE_CONFIG_DIR` points at the second workspace. The locator must
    return the first workspace's session, or the two agents would read each
    other's history.
    """
    ws1_home = tmp_path / "ws1" / ".claude"
    ws2_home = tmp_path / "ws2" / ".claude"
    _session(ws1_home, "sess-ws1", json.dumps({"content": "marker-ws1"}))
    _session(ws2_home, "sess-ws2", json.dumps({"content": "marker-ws2"}))
    monkeypatch.setenv("HOME", str(tmp_path / "ws1"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    result = await run_handler(
        LocateClaudeCodeHistoryHandler,
        LocateAgentHistoryRunPayload(
            backend=AgentBackend.CLAUDE_CODE, marker="marker-ws1"
        ),
        action_cls=LocateClaudeCodeAgentHistoryAction,
        service_overrides={
            isetupinstallations.ISetupInstallations: _FakeInstallations()
        },
    )

    assert isinstance(result, LocateAgentHistoryRunResult)
    assert result.observation is not None
    assert result.observation.session_id == "sess-ws1"


async def test_reads_default_under_er_home(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The locator reads the runner's default Claude config dir in both modes.

    The history root comes from the process environment (`CLAUDE_CONFIG_DIR`
    or `~/.claude`), never from the installations record, so a managed run
    and an unmanaged run find the same session the assistant itself wrote.
    """
    home = tmp_path / "ws-home"
    _session(home / ".claude", "sess-home", json.dumps({"content": "m"}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    fake = _FakeInstallations()
    _ = LocateClaudeCodeHistoryHandler(
        LocateClaudeCodeHistoryHandlerConfig(), installations=fake
    )

    result = await run_handler(
        LocateClaudeCodeHistoryHandler,
        LocateAgentHistoryRunPayload(backend=AgentBackend.CLAUDE_CODE, marker="m"),
        action_cls=LocateClaudeCodeAgentHistoryAction,
        service_overrides={isetupinstallations.ISetupInstallations: fake},
    )

    assert isinstance(result, LocateAgentHistoryRunResult)
    assert result.observation is not None
    assert result.observation.session_id == "sess-home"
    assert result.observation.history_status is HistoryDiscoveryStatus.AVAILABLE


async def test_given_id_is_used_as_is(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _session(tmp_path, "sess-2")

    result = await _locate(
        LocateAgentHistoryRunPayload(
            backend=AgentBackend.CLAUDE_CODE, session_id="sess-2", marker="unused"
        )
    )

    assert result.observation is not None
    assert result.observation.session_id == "sess-2"
    assert result.return_code is code_action.RunReturnCode.SUCCESS
