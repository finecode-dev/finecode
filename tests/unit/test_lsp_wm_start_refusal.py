"""LSP reports a broken workspace instead of starting a server.

When the defined workspace environment cannot be built, the LSP client must
tell the editor exactly which variable is broken and start no WM server.
"""

from __future__ import annotations

import asyncio
import pathlib
from typing import Any

import pytest
from lsprotocol import types

from finecode.lsp_server import lsp_server
from finecode_common.workspace_environment import WorkspaceEnvironmentRefused


class _FakeServer:
    def __init__(self) -> None:
        self.messages: list[tuple[str, int]] = []
        self._workspace_folders: list[dict[str, str]] = []

    def show_message(self, message: str, msg_type: int) -> None:
        self.messages.append((message, msg_type))


def test_lsp_shows_workspace_environment_refusal(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build failure reaches the editor as one error and starts no server."""
    workdir = tmp_path / "ws"
    workdir.mkdir()

    def _raise(_workdir: pathlib.Path, _log_level: str = "INFO", **kwargs: Any) -> None:
        raise WorkspaceEnvironmentRefused("HOME", "workspace home missing: /none")

    started: list[bool] = []

    async def _wait() -> int:
        started.append(True)
        return 1

    monkeypatch.setattr(lsp_server.wm_lifecycle, "ensure_running", _raise)
    monkeypatch.setattr(lsp_server.wm_lifecycle, "wait_until_ready", _wait)
    server = _FakeServer()
    asyncio.run(lsp_server._on_initialized(server, None))  # type: ignore[arg-type]
    assert len(server.messages) == 1
    message, msg_type = server.messages[0]
    assert msg_type == types.MessageType.Error.value
    assert "workspace-environment: HOME" in message
    assert started == []
