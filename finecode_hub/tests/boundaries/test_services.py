"""ProductServices: FalkorDB and per-workspace forwarder lifecycle."""

from __future__ import annotations

import asyncio
from pathlib import Path

from finecode_hub.boundaries.definition import project_name
from finecode_hub.boundaries.engine import ContainerInfo, ContainerStatus
from finecode_hub.boundaries.observe import observe_containers
from finecode_hub.boundaries.service_templates import (
    FORWARDER_PRODUCT_LABEL,
    FORWARDER_TEMPLATE_LABEL,
    FORWARDER_WORKSPACE_LABEL,
    SERVICE_LABEL,
    SERVICE_PRODUCT_LABEL,
    forwarder_project,
    service_project,
    services_network,
)
from finecode_hub.boundaries.services import ProductServices, ServiceOutcome
from finecode_hub.paths import HubPaths, InstallIdentity
from tests.support.fake_engine import FakeEngine
from tests.support.workspaces import make_workspace


def _paths(tmp_path: Path) -> HubPaths:
    return HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )


def _engine() -> FakeEngine:
    fake = FakeEngine()
    fake.network_labels[services_network("p1")] = {SERVICE_PRODUCT_LABEL: "p1"}
    fake.networks.add(services_network("p1"))
    fake.networks.add(f"{project_name('p1', 'main')}_default")
    fake.networks.add(f"{project_name('p1', 'other')}_default")
    return fake


def _service_container(
    cid: str, status: ContainerStatus, service: str = "falkordb"
) -> ContainerInfo:
    return ContainerInfo(
        id=cid,
        name=f"svc-{cid}",
        status=status,
        project=service_project("p1", service),
        mounts=(),
        image_id="sha256:x",
        hub_labels=((SERVICE_LABEL, service), (SERVICE_PRODUCT_LABEL, "p1")),
    )


def _forwarder_container(
    cid: str, status: ContainerStatus, workspace: str = "main", template: str = "1"
) -> ContainerInfo:
    return ContainerInfo(
        id=cid,
        name=f"fwd-{cid}",
        status=status,
        project=forwarder_project(project_name("p1", workspace)),
        mounts=(),
        image_id="sha256:y",
        hub_labels=(
            (FORWARDER_PRODUCT_LABEL, "p1"),
            (FORWARDER_TEMPLATE_LABEL, template),
            (FORWARDER_WORKSPACE_LABEL, workspace),
        ),
    )


async def test_absent_stopped_and_running_falkordb(tmp_path: Path) -> None:
    """A start starts FalkorDB when absent or stopped and leaves it when running."""
    paths = _paths(tmp_path)
    fake = _engine()
    services = ProductServices(paths, fake)
    result = await services.ensure_for_workspace(
        "p1", "main", project_name("p1", "main")
    )
    assert result.services[0].outcome is ServiceOutcome.STARTED
    assert ("pull", "falkordb/falkordb:v4.18.4-alpine") in fake.calls
    # stopped existing
    fake2 = _engine()
    _ = fake2.add_container(_service_container("svc1", ContainerStatus.EXITED))
    result2 = await ProductServices(paths, fake2).ensure_for_workspace(
        "p1", "main", project_name("p1", "main")
    )
    assert result2.services[0].outcome is ServiceOutcome.STARTED
    assert ("start", "svc1") in fake2.calls
    # running existing: no start call for it
    fake3 = _engine()
    _ = fake3.add_container(_service_container("svc1", ContainerStatus.RUNNING))
    fake3.network_labels[services_network("p1")] = {SERVICE_PRODUCT_LABEL: "p1"}
    fake3.networks.add(services_network("p1"))
    result3 = await ProductServices(paths, fake3).ensure_for_workspace(
        "p1", "main", project_name("p1", "main")
    )
    assert result3.services[0].outcome is ServiceOutcome.ALREADY_RUNNING
    assert ("start", "svc1") not in fake3.calls


async def test_pull_or_start_failure_is_reported_not_raised(tmp_path: Path) -> None:
    """A failing service never fails the caller and never skips the forwarder."""
    paths = _paths(tmp_path)
    fake = _engine()
    fake.pull_failures.add("falkordb/falkordb:v4.18.4-alpine")
    result = await ProductServices(paths, fake).ensure_for_workspace(
        "p1", "main", project_name("p1", "main")
    )
    assert result.services[0].outcome is ServiceOutcome.FAILED
    assert (
        result.services[0].detail is not None
        and "pull failed" in result.services[0].detail
    )
    assert result.forwarder.outcome is not ServiceOutcome.FAILED


async def test_two_concurrent_starts_start_falkordb_once(tmp_path: Path) -> None:
    """Two starts at once start FalkorDB once; neither reports a failure."""
    paths = _paths(tmp_path)
    fake = _engine()
    services = ProductServices(paths, fake)
    results = await asyncio.gather(
        services.ensure_for_workspace("p1", "main", project_name("p1", "main")),
        services.ensure_for_workspace("p1", "other", project_name("p1", "other")),
    )
    starts = [
        c
        for c in fake.calls
        if len(c) > 1 and c[0] == "start" and str(c[1]).startswith("fake-container")
    ]
    outcomes = {r.services[0].outcome for r in results}
    assert outcomes == {ServiceOutcome.STARTED, ServiceOutcome.ALREADY_RUNNING}
    creates = [c for c in fake.calls if len(c) > 1 and c[0] == "create"]
    svc_creates = [c for c in creates if c[1] == service_project("p1", "falkordb")]
    assert len([c for c in creates if c[0] == "create"]) >= 1
    assert len(svc_creates) == 1
    assert len(starts) >= 1


async def test_several_labelled_containers_are_reported_and_left(
    tmp_path: Path,
) -> None:
    """Several containers for one service are named and none is started."""
    paths = _paths(tmp_path)
    fake = _engine()
    _ = fake.add_container(_service_container("svc-a", ContainerStatus.EXITED))
    _ = fake.add_container(_service_container("svc-b", ContainerStatus.EXITED))
    result = await ProductServices(paths, fake).ensure_for_workspace(
        "p1", "main", project_name("p1", "main")
    )
    report = result.services[0]
    assert report.outcome is ServiceOutcome.FAILED
    assert (
        report.detail is not None
        and "svc-a" in report.detail
        and "svc-b" in report.detail
    )
    assert ("start", "svc-a") not in fake.calls


async def test_partly_stopped_service_is_reported_not_started(tmp_path: Path) -> None:
    """A partly stopped service is reported, not started blindly."""
    paths = _paths(tmp_path)
    fake = _engine()
    _ = fake.add_container(_service_container("svc1", ContainerStatus.PAUSED))
    result = await ProductServices(paths, fake).ensure_for_workspace(
        "p1", "main", project_name("p1", "main")
    )
    assert result.services[0].outcome is ServiceOutcome.FAILED
    assert result.services[0].state.value == "partly-stopped"
    assert ("start", "svc1") not in fake.calls


async def test_forwarder_is_its_own_project_and_neither_leftover_nor_foreign(
    tmp_path: Path,
) -> None:
    """The forwarder does not pollute the workspace boundary's observation."""
    paths = _paths(tmp_path)
    fake = _engine()
    services = ProductServices(paths, fake)
    await services.ensure_for_workspace("p1", "main", project_name("p1", "main"))
    containers = await fake.list_containers()
    record = make_workspace(paths, tmp_path / "layout", "p1", "main")
    obs = observe_containers(containers, paths, record, tmp_path / "layout")
    fwd_ids = {
        c.id
        for c in containers
        if c.project == forwarder_project(project_name("p1", "main"))
    }
    assert fwd_ids
    assert {c.id for c in obs.leftover}.isdisjoint(fwd_ids)
    assert {c.id for c in obs.foreign}.isdisjoint(fwd_ids)


async def test_old_template_or_failed_start_recreates_the_forwarder_once(
    tmp_path: Path,
) -> None:
    """An old-template or failed-start forwarder is removed and created again once."""
    paths = _paths(tmp_path)
    fake = _engine()
    fake.network_labels[services_network("p1")] = {SERVICE_PRODUCT_LABEL: "p1"}
    fake.networks.add(services_network("p1"))
    _ = fake.add_container(
        _forwarder_container("fwd-old", ContainerStatus.RUNNING, template="0")
    )
    ws_project = project_name("p1", "main")
    result = await ProductServices(paths, fake).ensure_for_workspace(
        "p1", "main", ws_project
    )
    assert result.forwarder.outcome is ServiceOutcome.STARTED
    assert ("remove", "fwd-old") in fake.calls
    # failed start once -> recreated
    fake2 = _engine()
    fake2.network_labels[services_network("p1")] = {SERVICE_PRODUCT_LABEL: "p1"}
    fake2.networks.add(services_network("p1"))
    _ = fake2.add_container(_forwarder_container("fwd1", ContainerStatus.EXITED))
    fake2.start_failures_once.add(forwarder_project(ws_project))
    result2 = await ProductServices(paths, fake2).ensure_for_workspace(
        "p1", "main", ws_project
    )
    assert result2.forwarder.outcome is ServiceOutcome.STARTED
    assert ("remove", "fwd1") in fake2.calls
    # failing twice -> FAILED
    fake3 = _engine()
    fake3.network_labels[services_network("p1")] = {SERVICE_PRODUCT_LABEL: "p1"}
    fake3.networks.add(services_network("p1"))
    _ = fake3.add_container(_forwarder_container("fwd1", ContainerStatus.EXITED))
    fake3.start_failures.add(forwarder_project(ws_project))
    result3 = await ProductServices(paths, fake3).ensure_for_workspace(
        "p1", "main", ws_project
    )
    assert result3.forwarder.outcome is ServiceOutcome.FAILED


async def test_unknown_labelled_service_is_left_alone(tmp_path: Path) -> None:
    """A service this release does not know gets no start call."""
    paths = _paths(tmp_path)
    fake = _engine()
    _ = fake.add_container(
        _service_container("otel1", ContainerStatus.EXITED, service="otel-lgtm")
    )
    await ProductServices(paths, fake).ensure_for_workspace(
        "p1", "main", project_name("p1", "main")
    )
    assert ("start", "otel1") not in fake.calls
