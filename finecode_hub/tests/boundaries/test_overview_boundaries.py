"""Status overview: workspaces, foreign, disagreement, made paths (4.16)."""

from __future__ import annotations

import dataclasses
import json
import shutil
from pathlib import Path

from finecode_hub.boundaries.engine import ContainerStatus, MountInfo, MountKind
from finecode_hub.boundaries.ops import boundary_specs
from finecode_hub.boundaries.records import (
    PrepareState,
    write_workspace_record,
)
from finecode_hub.engine import Engine, OperationCatalogue
from finecode_hub.paths import HubPaths
from tests.support.boundary_hub import (
    attach_container,
    layout_mounts,
    make_container,
    make_layout,
    make_paths,
    register_product,
)
from tests.support.fake_engine import FakeEngine
from tests.support.workspaces import make_workspace


def _engine(paths: HubPaths, fake: FakeEngine) -> Engine:
    return Engine(
        paths=paths,
        catalogue=OperationCatalogue(boundary_specs(paths, fake)),
        release="0.1.0",
        container_engine=fake,
    )


async def test_status_shows_states_foreign_disagreement_and_unregistered_wrappers(
    tmp_path: Path,
) -> None:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    record = attach_container(
        paths, layout_root, "main", container_id="cid-1", project="fch-proj"
    )
    gone = attach_container(
        paths, layout_root, "gone", container_id="cid-gone", project="fch-gone"
    )
    _ = gone
    orphan = layout_root / "finecode" / "orphan"
    orphan.mkdir(parents=True)
    wrapper = layout_root / "finecode" / "main"
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.RUNNING,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    _ = fake.add_container(
        make_container(
            "foreign-1",
            ContainerStatus.RUNNING,
            mounts=(MountInfo(MountKind.BIND, str(wrapper), str(wrapper)),),
            project="other",
        )
    )
    engine = _engine(paths, fake)
    overview = await engine.overview_with_boundaries()
    by_name = {view.workspace: view for view in overview.workspaces}
    assert by_name["main"].boundary_state == "running"
    assert by_name["main"].container == "cid-1"
    assert "name-foreign-1" in by_name["main"].foreign
    assert by_name["gone"].record_disagrees is True
    assert by_name["gone"].boundary_state == "not-started"
    assert [(w.product, w.path) for w in overview.unregistered_wrappers] == [
        ("finecode", str(orphan))
    ]
    _ = record


async def test_status_marks_an_older_preparation_and_the_image_digest(
    tmp_path: Path,
) -> None:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root, digest="d" * 64)
    record = attach_container(
        paths, layout_root, "main", container_id="cid-1", product_digest="0" * 64
    )
    record = dataclasses.replace(
        record,
        container=dataclasses.replace(record.container, repo_digest="img@sha256:abc"),  # type: ignore[union-attr]
    )
    write_workspace_record(paths, record)
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container("cid-1", ContainerStatus.EXITED, project="fch-proj")
    )
    overview = await _engine(paths, fake).overview_with_boundaries()
    (view,) = overview.workspaces
    assert view.prepared_under_definition == "0" * 64
    assert view.repo_digest == "img@sha256:abc"
    assert view.image_id == "sha256:img"


async def test_status_shows_hub_made_paths_as_their_operations_never_as_wrappers(
    tmp_path: Path,
) -> None:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    _ = make_workspace(paths, layout_root, "finecode", "main")
    gone = layout_root / "finecode" / "gone"
    gone.mkdir(parents=True)
    with_file = layout_root / "finecode" / "withfile"
    with_file.mkdir(parents=True)
    _ = (with_file / "x.txt").write_text("x", encoding="utf-8")
    unlisted = layout_root / "finecode" / "unlisted"
    unlisted.mkdir(parents=True)
    entry = {
        "id": "entry-1",
        "install": "0" * 16,
        "operationId": "op-9",
        "product": "finecode",
        "workspace": "main",
        "containerId": "cid-1",
        "phase": "starting",
        "paths": [{"path": str(gone)}],
        "recordedAt": "2026-12-17T00:00:00+00:00",
    }
    _ = paths.made_paths_path.write_text(
        json.dumps({"format": 1, "windows": [entry]}), encoding="utf-8"
    )
    fake = FakeEngine(paths)
    overview = await _engine(paths, fake).overview_with_boundaries()
    assert [(m.path, m.workspace, m.operation_id) for m in overview.made_paths] == [
        (str(gone), "main", "op-9")
    ]
    unwrapped = {w.path for w in overview.unregistered_wrappers}
    assert str(gone) not in unwrapped
    assert str(with_file) in unwrapped
    assert str(unlisted) in unwrapped
    _ = shutil.which("true")


async def test_status_with_an_unreadable_made_paths_record_reports_it(
    tmp_path: Path,
) -> None:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    _ = make_workspace(paths, layout_root, "finecode", "main")
    orphan = layout_root / "finecode" / "orphan"
    orphan.mkdir(parents=True)
    _ = paths.made_paths_path.write_text("{broken", encoding="utf-8")
    fake = FakeEngine(paths)
    overview = await _engine(paths, fake).overview_with_boundaries()
    assert overview.made_paths == ()
    assert overview.unregistered_wrappers == ()
    assert any(
        problem.reason.value == "record-unreadable"
        and "made-paths.json" in problem.message
        for problem in overview.record_problems
    )
    _ = PrepareState.COMPLETED
    _ = OperationCatalogue
