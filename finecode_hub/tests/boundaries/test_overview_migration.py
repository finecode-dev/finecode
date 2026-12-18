"""The overview names refused and unfinished remote migrations.

A migration nobody can finish must stay visible from outside every
boundary, and a damaged journal must surface as a record problem
rather than hiding the clones it cannot name.
"""

from __future__ import annotations

import typing
from pathlib import Path, PurePosixPath

from finecode_hub.boundaries.engine import ContainerStatus
from finecode_hub.boundaries.observe import BoundaryState
from finecode_hub.boundaries.ops import boundary_specs
from finecode_hub.boundaries.remote_migration import (
    CloneMigration,
    CloneMigrationState,
    MigrationJournal,
    journal_path,
    write_journal,
)
from finecode_hub.engine import Engine, OperationCatalogue
from finecode_hub.errors import ReasonName
from finecode_hub.gitsafe.remote_rename import RemoteRenameCause
from tests.support.boundary_hub import (
    attach_container,
    layout_mounts,
    make_container,
    make_layout,
    make_paths,
    register_product,
)
from tests.support.fake_engine import FakeEngine


def _setup(tmp_path: Path) -> tuple[Engine, FakeEngine, typing.Any]:
    paths = make_paths(tmp_path)
    layout = make_layout(tmp_path)
    _ = register_product(paths, layout)
    _ = attach_container(paths, layout, "main", container_id="cid-1")
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout),
            project="fch-proj",
        )
    )
    engine = Engine(
        paths=paths,
        catalogue=OperationCatalogue(boundary_specs(paths, fake)),
        release="0.1.0",
        container_engine=fake,
    )
    return engine, fake, paths


async def test_overview_names_refused_and_unfinished_migrations(
    tmp_path: Path,
) -> None:
    engine, _fake, paths = _setup(tmp_path)
    journal = MigrationJournal(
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
                cause=None,
                boundary_state=BoundaryState.PARTLY_STOPPED,
                container="cid-9",
                path=None,
                at="2026-12-18T00:01:00+00:00",
            ),
            PurePosixPath("third"): CloneMigration(
                repository=PurePosixPath("third"),
                state=CloneMigrationState.UNFINISHED,
                reason=ReasonName.REMOTE_MIGRATION_UNFINISHED,
                cause=RemoteRenameCause.LOCKED,
                boundary_state=None,
                container=None,
                path="/x/.git/packed-refs.lock",
                at="2026-12-18T00:02:00+00:00",
            ),
        },
        extra={},
    )
    write_journal(paths, journal)
    overview = await engine.overview_with_boundaries()
    view = next(v for v in overview.workspaces if v.workspace == "main")
    assert [(m.repository, m.state) for m in view.remote_migration] == [
        ("sub", "refused"),
        ("third", "unfinished"),
    ]
    refused, unfinished = view.remote_migration
    assert refused.reason == "boundary-not-stopped"
    assert refused.boundary_state == "partly-stopped"
    assert refused.container == "cid-9"
    assert unfinished.reason == "remote-migration-unfinished"
    assert unfinished.cause == "locked"
    assert unfinished.path == "/x/.git/packed-refs.lock"


async def test_unreadable_journal_is_a_record_problem(tmp_path: Path) -> None:
    engine, _fake, paths = _setup(tmp_path)
    path = journal_path(paths, "finecode", "main")
    _ = path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("{damaged", encoding="utf-8")
    overview = await engine.overview_with_boundaries()
    problems = [
        p
        for p in overview.record_problems
        if p.reason is ReasonName.RECORD_UNREADABLE
        and p.concerns.get("path") == str(path)
    ]
    assert problems, overview.record_problems
    view = next(v for v in overview.workspaces if v.workspace == "main")
    assert view.remote_migration == ()
