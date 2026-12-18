"""finecode-hub migrate-remote and status migration lines (D11).

The CLI gives the same outcome and reason name as the API call, and
status prints the retry command for every refused or unfinished clone
so the operator never has to guess how to finish a migration.
"""

from __future__ import annotations

import collections.abc
import json
import typing
from pathlib import Path

import pytest

from finecode_hub import cli as cli_module
from finecode_hub import model
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.paths import HubPaths, InstallIdentity

OWN = model.InstallRef(
    id="0" * 16,
    prefix="/own",
    command="/own/bin/finecode-hub",
    socket="/own/sock",
)


class _FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[typing.Any, ...]] = []
        self.fail_by_workspace: dict[str, HubRefusal] = {}
        self.overview_value: model.Overview | None = None

    async def migrate_remote(
        self, product: str, workspace: str, *, timeout: float | None = None
    ) -> dict[str, object]:
        _ = timeout
        self.calls.append(("migrate_remote", product, workspace))
        refusal = self.fail_by_workspace.get(workspace)
        if refusal is not None:
            raise refusal
        return {
            "clones": [
                {
                    "repository": ".",
                    "state": "migrated",
                    "reason": None,
                    "cause": None,
                    "boundaryState": None,
                    "container": None,
                    "path": None,
                    "at": "2026-12-18T00:00:00+00:00",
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


def _overview_with_migration() -> model.Overview:
    view = model.WorkspaceView(
        product="finecode",
        workspace="main",
        phase="complete",
        boundary_state="stopped",
        container="cid-1",
        foreign=(),
        record_disagrees=False,
        image_id=None,
        repo_digest=None,
        prepared_under_definition=None,
        remote_migration=(
            model.CloneMigrationView(
                repository="sub",
                state="unfinished",
                reason="remote-migration-unfinished",
                cause="locked",
                boundary_state=None,
                container=None,
                path="/x/.git/packed-refs.lock",
            ),
        ),
    )
    return model.Overview(
        install=OWN,
        release="0.1.0",
        api_version=model.ApiVersion(major=1, minor=0),
        products=(
            model.ProductView(
                name="finecode",
                owner=OWN,
                owned_here=True,
                supported_hub_versions=">=0.1",
                otel_on=False,
            ),
        ),
        operations=(),
        outcomes=(),
        record_problems=(),
        workspaces=(view,),
    )


def test_migrate_remote_calls_the_operation_and_prints_each_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeClient()
    _install(fake, monkeypatch)
    code = cli_module.main(
        ["migrate-remote", "finecode", "main"],
        paths=_paths(tmp_path),
        server_command=[],
    )
    assert code == cli_module._EXIT_OK
    assert ("migrate_remote", "finecode", "main") in fake.calls
    out = capsys.readouterr().out
    assert "remote migration main .: migrated" in out


def test_migrate_remote_all_calls_once_per_workspace_and_reports_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeClient()
    fake.fail_by_workspace["main"] = HubRefusal(
        ReasonName.OPERATION_RUNNING,
        "already running",
        operation="migrate_remote",
        product="finecode",
        workspace="main",
    )
    overview = _overview_with_migration()
    other_view = model.WorkspaceView(
        product="finecode",
        workspace="other",
        phase="complete",
        boundary_state="stopped",
        container="cid-2",
        foreign=(),
        record_disagrees=False,
        image_id=None,
        repo_digest=None,
        prepared_under_definition=None,
    )
    fake.overview_value = model.Overview(
        install=overview.install,
        release=overview.release,
        api_version=overview.api_version,
        products=overview.products,
        operations=(),
        outcomes=(),
        record_problems=(),
        workspaces=(overview.workspaces[0], other_view),
    )
    _install(fake, monkeypatch)
    code = cli_module.main(
        ["migrate-remote", "finecode", "--all"],
        paths=_paths(tmp_path),
        server_command=[],
    )
    assert code == cli_module._EXIT_REFUSAL
    migrate_calls = [c for c in fake.calls if c[0] == "migrate_remote"]
    assert migrate_calls == [
        ("migrate_remote", "finecode", "main"),
        ("migrate_remote", "finecode", "other"),
    ]
    out = capsys.readouterr().out
    assert "operation-running" in out
    assert "remote migration other .: migrated" in out


def test_migrate_remote_outcome_and_reason_match_the_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeClient()
    refusal = HubRefusal(
        ReasonName.REMOTE_MIGRATION_REFUSED,
        "refused",
        product="finecode",
        workspace="main",
        repository="sub",
        cause="worktree-config",
    )
    fake.fail_by_workspace["main"] = refusal
    _install(fake, monkeypatch)
    code = cli_module.main(
        ["migrate-remote", "finecode", "main", "--json"],
        paths=_paths(tmp_path),
        server_command=[],
    )
    assert code == cli_module._EXIT_REFUSAL
    lines = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if line.strip()
    ]
    assert len(lines) == 1
    document = lines[0]
    assert document["workspace"] == "main"
    ref = document["refusal"]
    assert ref["reason"] == refusal.reason.value
    assert ref["concerns"]["repository"] == "sub"
    assert ref["concerns"]["cause"] == "worktree-config"


def test_status_prints_refused_migration_with_the_retry_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeClient()
    fake.overview_value = _overview_with_migration()
    _install(fake, monkeypatch)
    code = cli_module.main(["status"], paths=_paths(tmp_path), server_command=[])
    assert code == cli_module._EXIT_OK
    out = capsys.readouterr().out
    assert "sub" in out and "unfinished" in out
    assert "finecode-hub migrate-remote finecode main" in out
