"""The overview lists each owned product's services beside its workspaces."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from finecode_hub.boundaries.engine import ContainerInfo, ContainerStatus
from finecode_hub.boundaries.ops import boundary_specs
from finecode_hub.boundaries.service_templates import (
    SERVICE_LABEL,
    SERVICE_PRODUCT_LABEL,
    service_project,
)
from finecode_hub.engine import Engine, OperationCatalogue
from finecode_hub.paths import HubPaths
from finecode_hub.records import update_registry
from tests.support.boundary_hub import make_layout, make_paths, register_product
from tests.support.fake_engine import FakeEngine


def _engine(paths: HubPaths, fake: FakeEngine) -> Engine:
    return Engine(
        paths=paths,
        catalogue=OperationCatalogue(boundary_specs(paths, fake)),
        release="0.1.0",
        container_engine=fake,
    )


def _service(
    cid: str, product: str, name: str, status: ContainerStatus
) -> ContainerInfo:
    return ContainerInfo(
        id=cid,
        name=f"svc-{cid}",
        status=status,
        project=service_project(product, name),
        mounts=(),
        image_id="sha256:x",
        hub_labels=((SERVICE_LABEL, name), (SERVICE_PRODUCT_LABEL, product)),
    )


async def test_overview_lists_falkordb_state_per_owned_product(tmp_path: Path) -> None:
    """Each owned product lists FalkorDB's state; other installs' products do not appear."""
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root, product="finecode")
    _ = register_product(paths, layout_root, product="otherp")

    def _move(registry: object) -> None:
        entry = registry.products["otherp"]  # type: ignore[attr-defined]
        registry.products["otherp"] = dataclasses.replace(entry, owner="f" * 16)  # type: ignore[attr-defined]

    update_registry(paths.registry_path, _move)
    fake = FakeEngine(paths)
    _ = fake.add_container(
        _service("svc-1", "finecode", "falkordb", ContainerStatus.RUNNING)
    )
    _ = fake.add_container(
        _service("svc-2", "otherp", "falkordb", ContainerStatus.RUNNING)
    )
    overview = await _engine(paths, fake).overview_with_boundaries()
    views = {(view.product, view.service): view for view in overview.services}
    assert views[("finecode", "falkordb")].state == "running"
    assert views[("finecode", "falkordb")].container == "svc-1"
    assert all(product == "finecode" for product, _name in views)


async def test_overview_lists_unknown_labelled_services_and_unobservable(
    tmp_path: Path,
) -> None:
    """Unknown labelled services are listed; a failed listing reads unobservable."""
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    fake = FakeEngine(paths)
    _ = fake.add_container(
        _service("otel-1", "finecode", "otel-lgtm", ContainerStatus.EXITED)
    )
    overview = await _engine(paths, fake).overview_with_boundaries()
    by_service = {view.service: view for view in overview.services}
    assert by_service["falkordb"].state == "not-started"
    assert by_service["falkordb"].container is None
    assert by_service["otel-lgtm"].state == "stopped"
    assert by_service["otel-lgtm"].container == "otel-1"
    fake2 = FakeEngine(paths)
    fake2.unavailable_on.add("list_containers")
    overview2 = await _engine(paths, fake2).overview_with_boundaries()
    assert len(overview2.services) == 1
    assert overview2.services[0].state == "unobservable"
