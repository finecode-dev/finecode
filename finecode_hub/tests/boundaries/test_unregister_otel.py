"""Unregistration removes the stopped otel stack and its volumes."""

from __future__ import annotations

import json
import typing
from pathlib import Path

from finecode_hub.boundaries.engine import ContainerInfo, ContainerStatus
from finecode_hub.boundaries.service_templates import (
    SERVICE_LABEL,
    SERVICE_PRODUCT_LABEL,
    SERVICE_TEMPLATE_LABEL,
    service_project,
)
from finecode_hub.catalogue import release_catalogue
from finecode_hub.engine import Engine
from finecode_hub.model import CallRequest, Started
from finecode_hub.paths import HubPaths
from finecode_hub.records import read_registry
from tests.support.boundary_hub import (
    make_layout,
    make_paths,
    register_product,
    wait_for_outcome,
)
from tests.support.fake_engine import FakeEngine

PRODUCT = "finecode"


def _stack(cid: str, name: str, status: ContainerStatus) -> ContainerInfo:
    return ContainerInfo(
        id=cid,
        name=f"svc-{cid}",
        status=status,
        project=service_project(PRODUCT, name),
        mounts=(),
        image_id="sha256:x",
        hub_labels=(
            (SERVICE_LABEL, name),
            (SERVICE_PRODUCT_LABEL, PRODUCT),
            (SERVICE_TEMPLATE_LABEL, "1"),
        ),
    )


def _setup(
    tmp_path: Path, *, otel_on: bool = False
) -> tuple[HubPaths, Path, FakeEngine, Engine]:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    if otel_on:
        data = json.loads(paths.registry_path.read_text(encoding="utf-8"))
        data["products"][PRODUCT]["otel_on"] = True
        _ = paths.registry_path.write_text(json.dumps(data), encoding="utf-8")
    fake = FakeEngine(paths)
    engine = Engine(
        paths=paths,
        catalogue=release_catalogue(paths, container_engine=fake),
        release="0.1.0",
    )
    return paths, layout_root, fake, engine


async def _call(
    engine: Engine,
    paths: HubPaths,
    operation: str,
    params: dict[str, typing.Any] | None = None,
) -> typing.Any:
    started = await engine.call(
        CallRequest(
            operation=operation,
            target={"product": PRODUCT, "workspace": None},
            params=params or {},
            subscribe=False,
        ),
        subscriber=None,
    )
    assert isinstance(started, Started)
    return await wait_for_outcome(paths, PRODUCT)


def _seed_stopped_stack(fake: FakeEngine) -> tuple[str, str]:
    otel_id = "otel-1"
    jaeger_id = "jaeger-1"
    _ = fake.add_container(_stack(otel_id, "otel", ContainerStatus.EXITED))
    _ = fake.add_container(_stack(jaeger_id, "jaeger", ContainerStatus.EXITED))
    _ = fake.add_container(_stack("svc-1", "falkordb", ContainerStatus.EXITED))
    otel_project = service_project(PRODUCT, "otel")
    fake.volumes.add(f"{otel_project}_data")
    fake.volumes.add(f"{otel_project}_otelcol")
    falkor_project = service_project(PRODUCT, "falkordb")
    fake.volumes.add(f"{falkor_project}_data")
    return otel_id, jaeger_id


async def test_running_otel_or_jaeger_refuses_unregistration_naming_it(
    tmp_path: Path,
) -> None:
    """A running otel container refuses unregistration, naming otel."""
    paths, _layout, fake, engine = _setup(tmp_path)
    _ = fake.add_container(_stack("otel-1", "otel", ContainerStatus.RUNNING))
    outcome = await _call(engine, paths, "unregister_product")
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "service-running"
    assert "otel" in outcome["concerns"]["services"]
    assert PRODUCT in read_registry(paths.registry_path).products


async def test_unregistration_removes_the_stopped_stack_and_its_volumes(
    tmp_path: Path,
) -> None:
    """A stopped stack is removed with its volumes; FalkorDB keeps its own."""
    paths, _layout, fake, engine = _setup(tmp_path)
    otel_id, jaeger_id = _seed_stopped_stack(fake)
    outcome = await _call(engine, paths, "unregister_product")
    assert outcome["status"] == "done", outcome
    assert "otel-stack" in outcome["result"]["removed"]
    assert otel_id not in fake.containers
    assert jaeger_id not in fake.containers
    assert "svc-1" in fake.containers
    otel_project = service_project(PRODUCT, "otel")
    assert f"{otel_project}_data" not in fake.volumes
    assert f"{otel_project}_otelcol" not in fake.volumes
    falkor_project = service_project(PRODUCT, "falkordb")
    assert f"{falkor_project}_data" in fake.volumes
    assert PRODUCT not in read_registry(paths.registry_path).products


async def test_stack_removal_failure_keeps_the_product_registered(
    tmp_path: Path,
) -> None:
    """A stack removal failure refuses service-failed; the product stays."""
    paths, _layout, fake, engine = _setup(tmp_path)
    _ = _seed_stopped_stack(fake)
    fake.fail_on.add("remove")
    outcome = await _call(engine, paths, "unregister_product")
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "service-failed"
    assert PRODUCT in read_registry(paths.registry_path).products


async def test_register_again_shows_no_stale_otel(tmp_path: Path) -> None:
    """Re-registering after unregistration starts otel fresh, volumes anew."""
    paths, layout_root, fake, engine = _setup(tmp_path)
    otel_id, _jaeger_id = _seed_stopped_stack(fake)
    outcome = await _call(engine, paths, "unregister_product")
    assert outcome["status"] == "done", outcome

    _ = register_product(paths, layout_root)
    data = json.loads(paths.registry_path.read_text(encoding="utf-8"))
    data["products"][PRODUCT]["otel_on"] = True
    _ = paths.registry_path.write_text(json.dumps(data), encoding="utf-8")
    started = await _call(engine, paths, "start_services")
    assert started["status"] == "done", started
    by_service = {s["service"]: s for s in started["result"]["services"]}
    assert by_service["otel"]["container"] != otel_id
    otel_project = service_project(PRODUCT, "otel")
    assert f"{otel_project}_data" in fake.volumes
