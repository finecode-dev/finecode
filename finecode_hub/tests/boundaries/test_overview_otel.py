"""The overview shows the otel setting and the stack's loopback URLs."""

from __future__ import annotations

import json
from pathlib import Path

from finecode_hub.boundaries.engine import (
    ContainerInfo,
    ContainerStatus,
    PublishedPort,
)
from finecode_hub.boundaries.ops import boundary_specs
from finecode_hub.boundaries.service_templates import (
    SERVICE_LABEL,
    SERVICE_PRODUCT_LABEL,
    SERVICE_TEMPLATE_LABEL,
    service_project,
)
from finecode_hub.engine import Engine, OperationCatalogue
from finecode_hub.paths import HubPaths
from tests.support.boundary_hub import make_layout, make_paths, register_product
from tests.support.fake_engine import FakeEngine


def _service(
    cid: str,
    name: str,
    status: ContainerStatus,
    *,
    published: tuple[PublishedPort, ...] = (),
) -> ContainerInfo:
    return ContainerInfo(
        id=cid,
        name=f"svc-{cid}",
        status=status,
        project=service_project("finecode", name),
        mounts=(),
        image_id="sha256:x",
        hub_labels=(
            (SERVICE_LABEL, name),
            (SERVICE_PRODUCT_LABEL, "finecode"),
            (SERVICE_TEMPLATE_LABEL, "1"),
        ),
        published=published,
    )


def _engine(paths: HubPaths, fake: FakeEngine) -> Engine:
    return Engine(
        paths=paths,
        catalogue=OperationCatalogue(boundary_specs(paths, fake)),
        release="0.1.0",
        container_engine=fake,
    )


async def test_overview_lists_the_setting_and_stack_states_with_urls(
    tmp_path: Path,
) -> None:
    """Status data shows otel on/off and each running stack service's URL."""
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    data = json.loads(paths.registry_path.read_text(encoding="utf-8"))
    data["products"]["finecode"]["otel_on"] = True
    _ = paths.registry_path.write_text(json.dumps(data), encoding="utf-8")
    fake = FakeEngine(paths)
    _ = fake.add_container(
        _service(
            "otel-1",
            "otel",
            ContainerStatus.RUNNING,
            published=(
                PublishedPort(
                    private_port=3000,
                    protocol="tcp",
                    host_ip="127.0.0.1",
                    host_port=49153,
                ),
            ),
        )
    )
    _ = fake.add_container(
        _service(
            "jaeger-1",
            "jaeger",
            ContainerStatus.RUNNING,
            published=(
                PublishedPort(
                    private_port=16686,
                    protocol="tcp",
                    host_ip="127.0.0.1",
                    host_port=49154,
                ),
            ),
        )
    )
    _ = fake.add_container(_service("svc-1", "falkordb", ContainerStatus.RUNNING))
    overview = await _engine(paths, fake).overview_with_boundaries()
    product = overview.products[0]
    assert product.otel_on is True
    views = {view.service: view for view in overview.services}
    assert views["otel"].state == "running"
    assert views["otel"].url == "http://127.0.0.1:49153"
    assert views["jaeger"].url == "http://127.0.0.1:49154"
    assert views["falkordb"].url is None

    off_paths = make_paths(tmp_path / "off")
    off_layout = make_layout(tmp_path / "off")
    _ = register_product(off_paths, off_layout)
    off_overview = await _engine(
        off_paths, FakeEngine(off_paths)
    ).overview_with_boundaries()
    assert off_overview.products[0].otel_on is False
    off_views = {view.service: view for view in off_overview.services}
    assert off_views["otel"].state == "not-started"
    assert off_views["otel"].url is None
    assert off_views["jaeger"].state == "not-started"
