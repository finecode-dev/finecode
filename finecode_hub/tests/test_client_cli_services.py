"""Client and CLI services commands against a fake client."""

from __future__ import annotations

import collections.abc
import typing
from pathlib import Path

import pytest

from finecode_hub import cli as cli_module
from finecode_hub import model
from finecode_hub.api_types import OutcomeStatus
from finecode_hub.paths import HubPaths, InstallIdentity


class _FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[typing.Any, ...]] = []
        self.overview_value: model.Overview | None = None

    async def start(
        self, product: str, workspace: str, *, timeout: float | None = None
    ) -> dict[str, object]:
        _ = timeout
        self.calls.append(("start", product, workspace))
        return {
            "boundaryState": "running",
            "container": "cid-1",
            "created": True,
            "prepared": True,
            "startCommands": [],
            "repeated": False,
            "services": [
                {
                    "service": "falkordb",
                    "outcome": "started",
                    "container": "svc-1",
                    "state": "running",
                    "detail": None,
                }
            ],
            "forwarder": {
                "service": "forwarder",
                "outcome": "started",
                "container": "fwd-1",
                "state": "running",
                "detail": None,
            },
        }

    async def stop(
        self, product: str, workspace: str, *, timeout: float | None = None
    ) -> dict[str, object]:
        _ = timeout
        self.calls.append(("stop", product, workspace))
        return {
            "boundaryState": "stopped",
            "forwarder": {
                "service": "forwarder",
                "outcome": "stopped",
                "container": "fwd-1",
                "state": "stopped",
                "detail": None,
            },
        }

    async def start_services(
        self, product: str, services: typing.Any = None, *, timeout: float | None = None
    ) -> dict[str, object]:
        _ = timeout
        self.calls.append(("start_services", product, services))
        return {
            "services": [
                {
                    "service": "falkordb",
                    "outcome": "started",
                    "container": "svc-1",
                    "state": "running",
                    "detail": None,
                }
            ]
        }

    async def stop_services(
        self, product: str, services: typing.Any = None, *, timeout: float | None = None
    ) -> dict[str, object]:
        _ = timeout
        self.calls.append(("stop_services", product, services))
        return {
            "services": [
                {
                    "service": "falkordb",
                    "outcome": "stopped",
                    "container": "svc-1",
                    "state": "stopped",
                    "detail": None,
                }
            ]
        }

    async def overview(self, *, timeout: float | None = None) -> model.Overview:
        _ = timeout
        assert self.overview_value is not None
        return self.overview_value

    async def close(self) -> None:
        return None


def _paths(tmp_path: Path) -> HubPaths:
    return HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )


def _install(fake_client: _FakeClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_ensure(
        paths: HubPaths,
        *,
        release: str,
        server_command: collections.abc.Sequence[str] | None = None,
    ) -> _FakeClient:
        _ = paths, release, server_command
        return fake_client

    monkeypatch.setattr(cli_module, "ensure_server", fake_ensure)


def test_services_commands_call_the_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`services start/stop` call the product operations with the named services."""
    fake = _FakeClient()
    _install(fake, monkeypatch)
    paths = _paths(tmp_path)
    assert (
        cli_module.main(
            ["services", "start", "finecode", "--service", "falkordb"],
            paths=paths,
            server_command=[],
        )
        == 0
    )
    assert ("start_services", "finecode", ["falkordb"]) in fake.calls
    assert "service falkordb started running svc-1" in capsys.readouterr().out
    assert (
        cli_module.main(
            ["services", "stop", "finecode"], paths=paths, server_command=[]
        )
        == 0
    )
    assert ("stop_services", "finecode", None) in fake.calls


def test_start_and_stop_print_service_and_forwarder_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Workspace start/stop print each service and forwarder report line."""
    fake = _FakeClient()
    _install(fake, monkeypatch)
    paths = _paths(tmp_path)
    assert (
        cli_module.main(["start", "finecode", "main"], paths=paths, server_command=[])
        == 0
    )
    out = capsys.readouterr().out
    assert "service falkordb started running svc-1" in out
    assert "service forwarder started running fwd-1" in out
    assert (
        cli_module.main(["stop", "finecode", "main"], paths=paths, server_command=[])
        == 0
    )
    out2 = capsys.readouterr().out
    assert "service forwarder stopped stopped fwd-1" in out2


def _overview_with_failed_start() -> model.Overview:
    install = model.InstallRef(
        id="0" * 16, prefix="/own", command="/own/bin/finecode-hub", socket="/own/sock"
    )
    outcome = model.Outcome(
        operation_id="op-1",
        operation="start",
        target=model.Target(product="finecode", workspace="main"),
        status=OutcomeStatus.DONE,
        reason=None,
        concerns={},
        result={
            "boundaryState": "running",
            "container": "cid-1",
            "created": True,
            "prepared": True,
            "startCommands": [],
            "repeated": False,
            "services": [
                {
                    "service": "falkordb",
                    "outcome": "failed",
                    "container": None,
                    "state": "not-started",
                    "detail": "pull failed for falkordb",
                }
            ],
            "forwarder": {
                "service": "forwarder",
                "outcome": "started",
                "container": "fwd-1",
                "state": "running",
                "detail": None,
            },
        },
        started_at="2026-01-01T00:00:00+00:00",
        ended_at="2026-01-01T00:00:01+00:00",
    )
    return model.Overview(
        install=install,
        release="0.1.0",
        api_version=model.ApiVersion(major=1, minor=0),
        products=(),
        operations=(),
        outcomes=(outcome,),
        record_problems=(),
        services=(
            model.ServiceView(
                product="finecode",
                service="falkordb",
                state="not-started",
                container=None,
            ),
        ),
    )


def test_status_names_a_failed_service_of_a_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Status names a failed service from a start outcome and lists service views."""
    fake = _FakeClient()
    fake.overview_value = _overview_with_failed_start()
    _install(fake, monkeypatch)
    assert cli_module.main(["status"], paths=_paths(tmp_path), server_command=[]) == 0
    out = capsys.readouterr().out
    assert "service finecode/falkordb not-started container -" in out
    assert "  service falkordb failed: pull failed for falkordb" in out
