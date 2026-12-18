"""The remote-migration journal in the state directory.

The journal is the only record of an unfinished or refused migration,
so it must survive a rewrite without losing keys it does not own, and
a damaged journal must be refused by name instead of read as absent.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath

import pytest

from finecode_hub.boundaries.observe import BoundaryState
from finecode_hub.boundaries.records import list_workspace_records
from finecode_hub.boundaries.remote_migration import (
    CloneMigration,
    CloneMigrationState,
    MigrationJournal,
    journal_path,
    read_journal,
    write_journal,
)
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.remote_rename import RemoteRenameCause
from finecode_hub.paths import HubPaths, InstallIdentity, ensure_state_dir
from tests.support.workspaces import make_workspace


def _paths(tmp_path: Path) -> HubPaths:
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )
    ensure_state_dir(paths)
    return paths


def _journal() -> MigrationJournal:
    return MigrationJournal(
        product="finecode",
        workspace="main",
        clones={
            PurePosixPath("."): CloneMigration(
                repository=PurePosixPath("."),
                state=CloneMigrationState.MIGRATED,
                reason=None,
                cause=None,
                boundary_state=None,
                container=None,
                path=None,
                at="2026-12-18T00:00:00+00:00",
            ),
            PurePosixPath("sub"): CloneMigration(
                repository=PurePosixPath("sub"),
                state=CloneMigrationState.REFUSED,
                reason=ReasonName.BOUNDARY_NOT_STOPPED,
                cause=RemoteRenameCause.LOCKED,
                boundary_state=BoundaryState.RUNNING,
                container="cid-1",
                path="/somewhere/.git/config",
                at="2026-12-18T00:01:00+00:00",
            ),
        },
        extra={},
    )


def test_journal_round_trips_and_keeps_unknown_keys(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    journal = _journal()
    write_journal(paths, journal)
    loaded = read_journal(paths, "finecode", "main")
    assert loaded == journal

    path = journal_path(paths, "finecode", "main")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["futureKey"] = {"kept": True}
    _ = path.write_text(json.dumps(data), encoding="utf-8")
    loaded = read_journal(paths, "finecode", "main")
    assert loaded is not None
    write_journal(paths, loaded)
    rewritten = json.loads(path.read_text(encoding="utf-8"))
    assert rewritten["futureKey"] == {"kept": True}
    assert read_journal(paths, "finecode", "main") == loaded


@pytest.mark.parametrize(
    ("content", "case"),
    [
        pytest.param("{not json", "damaged", id="damaged"),
        pytest.param(
            json.dumps(
                {
                    "format": 999,
                    "product": "finecode",
                    "workspace": "main",
                    "clones": [],
                }
            ),
            "wrong-format",
            id="wrong-format",
        ),
        pytest.param(
            json.dumps(
                {
                    "format": 1,
                    "product": "finecode",
                    "workspace": "main",
                    "clones": [
                        {
                            "repository": ".",
                            "state": "sideways",
                            "reason": None,
                            "cause": None,
                            "boundaryState": None,
                            "container": None,
                            "path": None,
                            "at": "2026-12-18T00:00:00+00:00",
                        }
                    ],
                }
            ),
            "unknown-state",
            id="unknown-state",
        ),
    ],
)
def test_unreadable_journal_is_refused_with_its_path(
    tmp_path: Path, content: str, case: str
) -> None:
    paths = _paths(tmp_path)
    path = journal_path(paths, "finecode", "main")
    _ = path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(content, encoding="utf-8")
    with pytest.raises(HubRefusal) as exc_info:
        _ = read_journal(paths, "finecode", "main")
    assert exc_info.value.reason is ReasonName.RECORD_UNREADABLE
    assert exc_info.value.concerns.get("path") == str(path), case


def test_missing_journal_reads_none(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    assert read_journal(paths, "finecode", "main") is None


def test_workspace_listing_is_unaffected_by_journals(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    layout_root = tmp_path / "layout"
    record = make_workspace(paths, layout_root, "finecode", "main")
    before = list_workspace_records(paths)
    write_journal(paths, _journal())
    after = list_workspace_records(paths)
    assert after == before == (record,)
