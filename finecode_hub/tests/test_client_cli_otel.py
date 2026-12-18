"""Client and CLI otel commands against a fake client."""

from __future__ import annotations

import collections.abc
import typing
from pathlib import Path

import pytest

from finecode_hub import cli as cli_module
from finecode_hub import model
from finecode_hub.paths import HubPaths, InstallIdentity


class _FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[typing.Any, ...]] = []
        self.overview_value: model.Overview | None = None

    async def set_otel(
        self, product: str, on: bool, *, timeout: float | None = None
    ) -> dict[str, object]:
        _ = timeout
        self.calls.append(("set_otel", product, on))
        return {"on": on, "changed": True}

    async def start_services(
        self, product: str, services: typing.Any = None, *, timeout: float | None = None
    ) -> dict[str, object]:
        _ = timeout
        self.calls.append(("start_services", product, services))
        return {
            "services": [
                {
                    "service": "otel",
                    "outcome": "started",
                    "container": "otel-1",
                    "state": "running",
                    "detail": None,
                }
            ],
            "forwarders": [
                {
                    "workspace": "main",
                    "outcome": "started",
                    "container": "fwd-1",
                    "state": "running",
                    "detail": None,
                }
            ],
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


def test_otel_commands_call_set_otel_and_print_the_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`otel on/off` writes the setting and prints the next command."""
    fake = _FakeClient()
    _install(fake, monkeypatch)
    paths = _paths(tmp_path)
    assert (
        cli_module.main(["otel", "on", "finecode"], paths=paths, server_command=[]) == 0
    )
    assert ("set_otel", "finecode", True) in fake.calls
    out = capsys.readouterr().out
    assert "finecode-hub services start finecode" in out

    assert (
        cli_module.main(["otel", "off", "finecode"], paths=paths, server_command=[])
        == 0
    )
    assert ("set_otel", "finecode", False) in fake.calls
    out = capsys.readouterr().out
    assert "finecode-hub services stop finecode --service otel --service jaeger" in out


def _overview() -> model.Overview:
    install = model.InstallRef(
        id="0" * 16, prefix="/own", command="/own/bin/finecode-hub", socket="/own/sock"
    )
    return model.Overview(
        install=install,
        release="0.1.0",
        api_version=model.ApiVersion(major=1, minor=0),
        products=(
            model.ProductView(
                name="finecode",
                owner=install,
                owned_here=True,
                supported_hub_versions=">=0.1",
                otel_on=True,
            ),
        ),
        operations=(),
        outcomes=(),
        record_problems=(),
        services=(
            model.ServiceView(
                product="finecode",
                service="otel",
                state="running",
                container="otel-1",
                url="http://127.0.0.1:49153",
            ),
        ),
    )


def test_status_and_services_start_print_setting_urls_and_forwarders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Status prints the setting and URLs; services start prints forwarders."""
    fake = _FakeClient()
    fake.overview_value = _overview()
    _install(fake, monkeypatch)
    paths = _paths(tmp_path)
    assert cli_module.main(["status"], paths=paths, server_command=[]) == 0
    out = capsys.readouterr().out
    assert "otel on" in out
    assert "http://127.0.0.1:49153" in out

    assert (
        cli_module.main(
            ["services", "start", "finecode"], paths=paths, server_command=[]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "forwarder main started running fwd-1" in out
