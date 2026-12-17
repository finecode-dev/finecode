"""Unregistration's services half and telemetry-copy deletion."""

from __future__ import annotations

import asyncio
import dataclasses
import typing
from pathlib import Path

import pytest

from finecode_hub.boundaries.docker import DockerEngine
from finecode_hub.boundaries.engine import ContainerInfo, ContainerStatus
from finecode_hub.boundaries.service_templates import (
    FORWARDER_PRODUCT_LABEL,
    FORWARDER_TEMPLATE_LABEL,
    FORWARDER_WORKSPACE_LABEL,
    SERVICE_LABEL,
    SERVICE_PRODUCT_LABEL,
    forwarder_project,
    service_project,
)
from finecode_hub.engine import Engine, OperationCatalogue
from finecode_hub.model import CallRequest, Started
from finecode_hub.paths import HubPaths, InstallIdentity
from finecode_hub.products.ops import unregister_product_spec
from finecode_hub.products.records import read_product_data
from finecode_hub.records import RecordLoaded, read_record, update_registry
from tests.support.boundary_hub import (
    attach_container,
    layout_mounts,
    make_container,
    make_layout,
    make_paths,
    register_product,
)
from tests.support.fake_engine import FakeEngine


def _outcome(paths: HubPaths, key: str) -> typing.Any:
    loaded = read_record(paths.operations_path)
    assert isinstance(loaded, RecordLoaded)
    outcomes = loaded.data.get("outcomes")
    if not isinstance(outcomes, dict):
        return None
    return outcomes.get(key)


async def _wait_outcome(paths: HubPaths, key: str) -> typing.Any:
    for _ in range(300):
        found = _outcome(paths, key)
        if found is not None:
            return found
        await asyncio.sleep(0.01)
    raise AssertionError(f"no outcome for {key}")


async def _unregister(
    paths: HubPaths, engine_engine: object, fake: typing.Any = None
) -> typing.Any:
    engine = Engine(
        paths=paths,
        catalogue=OperationCatalogue([unregister_product_spec(paths, engine_engine)]),  # type: ignore[arg-type]
        release="0.1.0",
    )
    _ = fake
    started = await engine.call(
        CallRequest(
            operation="unregister_product",
            target={"product": "finecode", "workspace": None},
            params={},
            subscribe=False,
        ),
        subscriber=None,
    )
    assert isinstance(started, Started)
    return await _wait_outcome(paths, "finecode")


def _root_property(root: Path) -> property:
    def get(_self: HubPaths) -> Path:
        return root

    return typing.cast(property, property(get))


def _use_telemetry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "telemetry-root"
    monkeypatch.setattr(HubPaths, "telemetry_root", _root_property(root))
    return root


def _service(cid: str, name: str, status: ContainerStatus) -> ContainerInfo:
    return ContainerInfo(
        id=cid,
        name=f"svc-{cid}",
        status=status,
        project=service_project("finecode", name),
        mounts=(),
        image_id="sha256:x",
        hub_labels=((SERVICE_LABEL, name), (SERVICE_PRODUCT_LABEL, "finecode")),
    )


def _plant_copy(paths: HubPaths) -> Path:
    copy_dir = paths.telemetry_dir("finecode")
    copy_dir.mkdir(parents=True, exist_ok=True)
    _ = (copy_dir / "data.txt").write_text("x", encoding="utf-8")
    return copy_dir


async def test_running_falkordb_refuses_unregistration_naming_its_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running FalkorDB refuses unregistration before any change."""
    _ = _use_telemetry(tmp_path, monkeypatch)
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    fake = FakeEngine(paths)
    _ = fake.add_container(_service("svc-1", "falkordb", ContainerStatus.RUNNING))
    outcome = await _unregister(paths, fake)
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "service-running"
    assert outcome["concerns"]["services"] == ["falkordb"]
    assert outcome["concerns"]["container"] == "svc-1"
    assert read_product_data(paths, "finecode") is not None
    assert fake.containers["svc-1"].status is ContainerStatus.RUNNING


async def test_unknown_labelled_running_service_refuses_unregistration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running service this release does not know also refuses."""
    _ = _use_telemetry(tmp_path, monkeypatch)
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    fake = FakeEngine(paths)
    _ = fake.add_container(_service("otel-1", "otel-lgtm", ContainerStatus.RUNNING))
    outcome = await _unregister(paths, fake)
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "service-running"
    assert outcome["concerns"]["services"] == ["otel-lgtm"]


async def test_unanswering_engine_refuses_with_no_workspace_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An engine that does not answer refuses even with no workspace container."""
    _ = _use_telemetry(tmp_path, monkeypatch)
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    fake = FakeEngine(paths)
    fake.unavailable_on.add("list_containers")
    outcome = await _unregister(paths, fake)
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "engine-unobservable"


async def test_running_forwarder_refuses_naming_the_workspace_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running forwarder refuses unregistration naming its workspace's stop."""
    _ = _use_telemetry(tmp_path, monkeypatch)
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    _ = attach_container(
        paths, layout_root, "main", container_id="cid-1", project="fch-proj"
    )
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    _ = fake.add_container(
        ContainerInfo(
            id="fwd-1",
            name="fwd-1",
            status=ContainerStatus.RUNNING,
            project=forwarder_project("fch-proj"),
            mounts=(),
            image_id="sha256:y",
            hub_labels=(
                (FORWARDER_PRODUCT_LABEL, "finecode"),
                (FORWARDER_TEMPLATE_LABEL, "1"),
                (FORWARDER_WORKSPACE_LABEL, "main"),
            ),
        )
    )
    outcome = await _unregister(paths, fake)
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "boundary-not-stopped"
    assert outcome["concerns"]["workspaces"] == ["main"]


async def test_absent_engine_does_not_block_unregistration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no docker on PATH, unregistration proceeds as before."""
    _ = _use_telemetry(tmp_path, monkeypatch)
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    absent = DockerEngine(None, environment={}, work_dir=tmp_path)
    outcome = await _unregister(paths, absent)
    assert outcome["status"] == "done", outcome


async def test_unregistration_deletes_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stopped unknown service does not block; the telemetry copy is deleted."""
    root = _use_telemetry(tmp_path, monkeypatch)
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    copy_dir = _plant_copy(paths)
    fake = FakeEngine(paths)
    _ = fake.add_container(_service("otel-1", "otel-lgtm", ContainerStatus.EXITED))
    outcome = await _unregister(paths, fake)
    assert outcome["status"] == "done", outcome
    assert "telemetry-copy" in outcome["result"]["removed"]
    assert not copy_dir.exists()
    assert not list((root / ".trash").iterdir())


async def test_copy_place_does_not_depend_on_the_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy planted under one install is deleted by another owning install."""
    _ = _use_telemetry(tmp_path, monkeypatch)
    paths1 = make_paths(tmp_path / "one")
    layout_root = make_layout(tmp_path / "one")
    _ = register_product(paths1, layout_root)
    copy_dir = _plant_copy(paths1)

    def _move(registry: typing.Any) -> None:
        entry = registry.products["finecode"]
        registry.products["finecode"] = dataclasses.replace(entry, owner="1" * 16)

    update_registry(paths1.registry_path, _move)
    paths2 = HubPaths(
        state_dir=paths1.state_dir,
        install=InstallIdentity(id="1" * 16, prefix=tmp_path / "two"),
    )
    fake = FakeEngine(paths2)
    outcome = await _unregister(paths2, fake)
    assert outcome["status"] == "done", outcome
    assert not copy_dir.exists()


async def test_failed_rename_leaves_unregistration_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy that cannot be renamed never fails unregistration."""
    root = _use_telemetry(tmp_path, monkeypatch)
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    copy_dir = _plant_copy(paths)
    root.mkdir(parents=True, exist_ok=True)
    _ = (root / ".trash").write_text("not a dir", encoding="utf-8")
    fake = FakeEngine(paths)
    outcome = await _unregister(paths, fake)
    assert outcome["status"] == "done", outcome
    assert "telemetry-copy" not in outcome["result"]["removed"]
    assert read_product_data(paths, "finecode") is None
    assert copy_dir.exists()
