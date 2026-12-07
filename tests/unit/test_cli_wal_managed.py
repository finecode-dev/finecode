"""The CLI's WAL variable is ignored in managed workspaces (R2.4).

In a managed workspace the WM enables WAL from its defined environment; the
client's own FINECODE_WAL_ENABLED must not leak into the spawn. An explicit
--wal flag still applies, and unmanaged checkouts keep today's behavior.
"""

from __future__ import annotations

import pathlib
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from finecode.cli_app import cli as cli_app
from finecode.cli_app.commands import run_cmd


def _managed(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    wrapper = tmp_path / "wrapper"
    wrapper.mkdir(exist_ok=True)
    monkeypatch.setattr(
        "finecode_common.env_layout.workspace_of_interpreter",
        lambda prefix: SimpleNamespace(wrapper=wrapper, layout_root=wrapper.parent),
    )


def _unmanaged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "finecode_common.env_layout.workspace_of_interpreter",
        lambda prefix: None,
    )


def _capture_run_actions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> dict:
    captured: dict = {}

    async def _fake_run_actions(*args, **kwargs):  # type: ignore[no-untyped-def]
        captured.update(kwargs)
        raise run_cmd.RunFailed("stop-after-capture")

    monkeypatch.setattr(run_cmd, "run_actions", _fake_run_actions)
    monkeypatch.chdir(tmp_path)
    return captured


def test_env_wal_ignored_when_managed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A managed CLI never turns WAL on from its own environment."""
    _managed(monkeypatch, tmp_path)
    monkeypatch.setenv("FINECODE_WAL_ENABLED", "1")
    captured = _capture_run_actions(monkeypatch, tmp_path)
    result = CliRunner().invoke(cli_app.run, ["some-action"])
    assert result.exit_code == 1
    assert captured.get("wal_enabled") is False, (
        f"--wal reached the WM command line from the client env: {captured!r}"
    )


def test_wal_flag_still_applies_when_managed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit --wal flag still enables WAL in a managed workspace."""
    _managed(monkeypatch, tmp_path)
    monkeypatch.delenv("FINECODE_WAL_ENABLED", raising=False)
    captured = _capture_run_actions(monkeypatch, tmp_path)
    result = CliRunner().invoke(cli_app.run, ["--wal", "some-action"])
    assert result.exit_code == 1
    assert captured.get("wal_enabled") is True


def test_env_wal_still_applies_when_unmanaged(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unmanaged checkouts keep honoring the client's WAL variable."""
    _unmanaged(monkeypatch)
    monkeypatch.setenv("FINECODE_WAL_ENABLED", "1")
    captured = _capture_run_actions(monkeypatch, tmp_path)
    result = CliRunner().invoke(cli_app.run, ["some-action"])
    assert result.exit_code == 1
    assert captured.get("wal_enabled") is True
