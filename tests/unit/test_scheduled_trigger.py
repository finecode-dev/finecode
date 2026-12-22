"""Tests for RunActionTrigger.SCHEDULED and the CLI --trigger option."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from finecode.cli_app import cli as cli_module
from finecode.cli_app.commands import run_cmd
from finecode.wm_client import ActionListing
from finecode.wm_server._api_handlers import _helpers
from finecode.wm_server.runner import runner_client
from finecode_extension_api import code_action


@pytest.fixture
def _no_logs(monkeypatch) -> None:
    monkeypatch.setattr(cli_module.logger_utils, "init_logger", lambda *a, **k: None)


def test_scheduled_trigger_enum_parity() -> None:
    assert code_action.RunActionTrigger.SCHEDULED == "scheduled"
    assert runner_client.RunActionTrigger.SCHEDULED == "scheduled"
    assert {m.name: m.value for m in code_action.RunActionTrigger} == {
        m.name: m.value for m in runner_client.RunActionTrigger
    }
    assert cli_module._VALID_TRIGGERS == {
        m.value for m in code_action.RunActionTrigger
    }


@pytest.mark.parametrize(
    ("args", "expected_trigger"),
    [
        ([], "user"),
        (["--trigger=user"], "user"),
        (["--trigger=system"], "system"),
        (["--trigger=scheduled"], "scheduled"),
        (["--trigger=unknown"], "unknown"),
    ],
)
def test_cli_run_forwards_trigger(
    _no_logs, monkeypatch, tmp_path, args, expected_trigger
) -> None:
    monkeypatch.chdir(tmp_path)
    recorded: dict = {}

    async def _fake_run_actions(*a, **kwargs):
        recorded.update(kwargs)
        raise run_cmd.RunFailed("recorded")

    monkeypatch.setattr(run_cmd, "run_actions", _fake_run_actions)
    result = CliRunner().invoke(
        cli_module.run, [*args, "--no-save-results", "audit_code"]
    )

    assert result.exit_code == 1
    assert recorded["trigger"] == expected_trigger


@pytest.mark.parametrize("bad_arg", ["--trigger=invalid", "--trigger"])
def test_cli_run_rejects_invalid_trigger(
    _no_logs, monkeypatch, tmp_path, bad_arg
) -> None:
    monkeypatch.chdir(tmp_path)

    async def _unreachable(*a, **kwargs):
        raise AssertionError("run_actions reached")

    monkeypatch.setattr(run_cmd, "run_actions", _unreachable)
    result = CliRunner().invoke(cli_module.run, [bad_arg, "audit_code"])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "--trigger" in result.output


def test_parse_run_batch_params_accepts_scheduled() -> None:
    parsed = _helpers._parse_run_batch_params(
        {
            "actionSources": ["fine_audit_code.AuditCodeAction"],
            "options": {"trigger": "scheduled", "devEnv": "ci"},
        }
    )

    assert parsed.trigger is runner_client.RunActionTrigger.SCHEDULED
    assert parsed.dev_env is runner_client.DevEnv.CI


async def test_run_actions_sends_trigger_option(monkeypatch, tmp_path) -> None:
    recorded: dict = {}

    class _FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def configure_reconnect(self, *args, **kwargs) -> None:
            pass

        def on_notification(self, *args, **kwargs) -> None:
            pass

        def on_request(self, *args, **kwargs) -> None:
            pass

        async def connect(self, *args, **kwargs) -> None:
            pass

        async def add_dir(self, *args, **kwargs) -> dict:
            return {"projects": []}

        async def list_projects(self) -> list:
            return [{"name": "a", "path": str(tmp_path)}]

        async def list_actions(self, **kwargs):
            return ActionListing(actions=[], unresolved_projects=[])

        async def get_payload_schemas(self, *args, **kwargs) -> dict:
            return {}

        async def run_batch(self, *args, **kwargs) -> dict:
            recorded.update(kwargs)
            return {"results": {}, "returnCode": 0}

        async def close(self) -> None:
            pass

    async def _fake_wait_ready(*args, **kwargs) -> int:
        return 1234

    monkeypatch.setattr(run_cmd.wm_lifecycle, "ensure_running", lambda *a, **k: None)
    monkeypatch.setattr(run_cmd.wm_lifecycle, "wait_until_ready", _fake_wait_ready)
    monkeypatch.setattr(run_cmd, "ApiClient", _FakeClient)

    await run_cmd.run_actions(
        workdir_path=tmp_path,
        projects_names=None,
        actions=[],
        action_payload={},
        raw_action_payload={},
        concurrently=False,
        own_server=False,
        dev_env="ci",
        trigger="scheduled",
    )

    assert recorded["options"]["trigger"] == "scheduled"
    assert recorded["options"]["devEnv"] == "ci"
