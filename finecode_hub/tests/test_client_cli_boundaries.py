"""Client and CLI boundary commands against a fake client (Task 4.16)."""

from __future__ import annotations

import collections.abc
import io
import json
import typing
from pathlib import Path

import pytest

from finecode_hub import cli as cli_module
from finecode_hub import model
from finecode_hub.api_types import InstallRef
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.paths import HubPaths, InstallIdentity


class _FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[typing.Any, ...]] = []
        self.fail_reason: ReasonName | None = None
        self.overview_value: model.Overview | None = None

    async def start(
        self, product: str, workspace: str, *, timeout: float | None = None
    ) -> dict[str, object]:
        _ = timeout
        self.calls.append(("start", product, workspace))
        if self.fail_reason is not None:
            raise HubRefusal(
                self.fail_reason, "boom", product=product, workspace=workspace
            )
        return {
            "boundaryState": "running",
            "container": "cid-1",
            "created": True,
            "prepared": True,
            "startCommands": [
                {
                    "command": ["sh", "go"],
                    "outcome": "exited-zero",
                    "exitStatus": 0,
                    "outputTail": "",
                }
            ],
            "repeated": False,
        }

    async def stop(
        self, product: str, workspace: str, *, timeout: float | None = None
    ) -> dict[str, object]:
        _ = timeout
        self.calls.append(("stop", product, workspace))
        if self.fail_reason is not None:
            raise HubRefusal(
                self.fail_reason, "boom", product=product, workspace=workspace
            )
        return {"boundaryState": "stopped"}

    async def recreate(
        self,
        product: str,
        workspace: str,
        *,
        layer_loss_acknowledged: bool,
        timeout: float | None = None,
    ) -> dict[str, object]:
        _ = timeout
        self.calls.append(("recreate", product, workspace, layer_loss_acknowledged))
        if self.fail_reason is not None:
            raise HubRefusal(
                self.fail_reason, "boom", product=product, workspace=workspace
            )
        return {
            "boundaryState": "stopped",
            "container": "cid-2",
            "imageId": "sha256:img",
            "repoDigest": None,
            "prepareCommands": [],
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
        fake_client.calls.append(("ensure",))
        return fake_client

    monkeypatch.setattr(cli_module, "ensure_server", fake_ensure)


def test_cli_start_stop_recreate_match_the_api_outcome_and_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each boundary command's exit code and printed reason equal the API's."""
    fake = _FakeClient()
    _install(fake, monkeypatch)
    paths = _paths(tmp_path)
    assert (
        cli_module.main(["start", "finecode", "main"], paths=paths, server_command=[])
        == 0
    )
    out = capsys.readouterr().out
    assert "sh go" in out and "exited-zero" in out
    assert (
        cli_module.main(["stop", "finecode", "main"], paths=paths, server_command=[])
        == 0
    )
    assert (
        cli_module.main(
            ["recreate", "finecode", "main", "--yes"], paths=paths, server_command=[]
        )
        == 0
    )
    assert ("recreate", "finecode", "main", True) in fake.calls

    fake.fail_reason = ReasonName.ENGINE_UNOBSERVABLE
    assert (
        cli_module.main(["start", "finecode", "main"], paths=paths, server_command=[])
        == 1
    )
    captured = capsys.readouterr()
    assert "engine-unobservable" in captured.out + captured.err
    assert (
        cli_module.main(["stop", "finecode", "main"], paths=paths, server_command=[])
        == 1
    )
    assert (
        cli_module.main(
            ["recreate", "finecode", "main", "--yes"], paths=paths, server_command=[]
        )
        == 1
    )


def test_cli_recreate_without_tty_or_yes_acts_on_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeClient()
    _install(fake, monkeypatch)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    code = cli_module.main(
        ["recreate", "finecode", "main"], paths=_paths(tmp_path), server_command=[]
    )
    assert code == 2
    assert ("ensure",) in fake.calls
    assert all(call[0] != "recreate" for call in fake.calls)


def _overview() -> model.Overview:
    install: InstallRef = {
        "id": "0" * 16,
        "prefix": "/own",
        "command": "/own/bin/finecode-hub",
        "socket": "/own/sock",
    }
    return model.Overview(
        install=model.InstallRef(
            id=install["id"],
            prefix=install["prefix"],
            command=install["command"],
            socket=install["socket"],
        ),
        release="0.1.0",
        api_version=model.ApiVersion(major=1, minor=0),
        products=(),
        operations=(),
        outcomes=(),
        record_problems=(),
        workspaces=(
            model.WorkspaceView(
                product="finecode",
                workspace="main",
                phase="complete",
                boundary_state="running",
                container="cid-1",
                foreign=(),
                record_disagrees=False,
                image_id="sha256:img",
                repo_digest="img@sha256:x",
                prepared_under_definition=None,
            ),
        ),
        unregistered_wrappers=(),
        made_paths=(
            model.MadePathView(
                path="/layout/finecode/gone",
                product="finecode",
                workspace="main",
                operation_id="op-9",
                phase="starting",
            ),
        ),
    )


def test_cli_status_prints_made_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeClient()
    fake.overview_value = _overview()
    _install(fake, monkeypatch)
    paths = _paths(tmp_path)
    assert cli_module.main(["status"], paths=paths, server_command=[]) == 0
    out = capsys.readouterr().out
    assert "/layout/finecode/gone" in out
    assert "main" in out and "op-9" in out
    assert cli_module.main(["status", "--json"], paths=paths, server_command=[]) == 0
    doc = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert doc["madePaths"][0]["path"] == "/layout/finecode/gone"
    assert doc["workspaces"][0]["workspace"] == "main"
