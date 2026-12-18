"""Services operations follow the otel setting: gating, stop rules, refresh."""

from __future__ import annotations

import json
import typing
from pathlib import Path

import pytest

from finecode_hub.boundaries.engine import ContainerInfo, ContainerStatus
from finecode_hub.boundaries.ops import boundary_specs
from finecode_hub.boundaries.otel_template import OTEL_IMAGE
from finecode_hub.boundaries.service_templates import (
    FORWARDER_PRODUCT_LABEL,
    FORWARDER_TEMPLATE_LABEL,
    FORWARDER_WORKSPACE_LABEL,
    SERVICE_LABEL,
    SERVICE_PRODUCT_LABEL,
    SERVICE_TEMPLATE_LABEL,
    forwarder_project,
    service_project,
)
from finecode_hub.catalogue import release_catalogue
from finecode_hub.engine import Engine, OperationContext
from finecode_hub.errors import HubRefusal
from finecode_hub.model import CallRequest, Started, Target
from finecode_hub.paths import HubPaths
from finecode_hub.records import read_registry
from tests.support.boundary_hub import (
    attach_container,
    layout_mounts,
    make_container,
    make_layout,
    make_paths,
    register_product,
    wait_for_outcome,
)
from tests.support.fake_engine import FakeEngine

PRODUCT = "finecode"


def _set_otel(paths: HubPaths, on: bool) -> None:
    data = json.loads(paths.registry_path.read_text(encoding="utf-8"))
    if on:
        data["products"][PRODUCT]["otel_on"] = True
    else:
        data["products"][PRODUCT].pop("otel_on", None)
    _ = paths.registry_path.write_text(json.dumps(data), encoding="utf-8")


def _setup(
    tmp_path: Path, *, otel_on: bool = False
) -> tuple[HubPaths, Path, FakeEngine, Engine]:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    if otel_on:
        _set_otel(paths, True)
    fake = FakeEngine(paths)
    engine = Engine(
        paths=paths,
        catalogue=release_catalogue(paths, container_engine=fake),
        release="0.1.0",
    )
    return paths, layout_root, fake, engine


def _service(
    cid: str, name: str, status: ContainerStatus, *, template: str | None = None
) -> ContainerInfo:
    labels: tuple[tuple[str, str], ...] = (
        (SERVICE_LABEL, name),
        (SERVICE_PRODUCT_LABEL, PRODUCT),
    )
    if template is not None:
        labels += ((SERVICE_TEMPLATE_LABEL, template),)
    return ContainerInfo(
        id=cid,
        name=f"svc-{cid}",
        status=status,
        project=service_project(PRODUCT, name),
        mounts=(),
        image_id="sha256:x",
        hub_labels=labels,
    )


def _forwarder(
    cid: str, workspace: str, status: ContainerStatus, template: str
) -> ContainerInfo:
    return ContainerInfo(
        id=cid,
        name=f"fwd-{cid}",
        status=status,
        project=forwarder_project("fch-proj"),
        mounts=(),
        image_id="sha256:y",
        hub_labels=(
            (FORWARDER_PRODUCT_LABEL, PRODUCT),
            (FORWARDER_TEMPLATE_LABEL, template),
            (FORWARDER_WORKSPACE_LABEL, workspace),
        ),
    )


def _running_boundary(
    paths: HubPaths, layout_root: Path, fake: FakeEngine, workspace: str = "main"
) -> None:
    _ = attach_container(
        paths,
        layout_root,
        workspace,
        container_id=f"cid-{workspace}",
        project="fch-proj",
    )
    _ = fake.add_container(
        make_container(
            f"cid-{workspace}",
            ContainerStatus.RUNNING,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )


async def _call_product(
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


def _engine_calls(fake: FakeEngine, name: str) -> list[tuple[object, ...]]:
    return [c for c in fake.calls if len(c) > 1 and c[0] == name]


async def test_start_services_with_otel_off_starts_falkordb_and_refuses_naming_otel(
    tmp_path: Path,
) -> None:
    """While off, a bare start starts FalkorDB only; naming otel is refused."""
    paths, _layout, fake, engine = _setup(tmp_path, otel_on=False)
    done = await _call_product(engine, paths, "start_services")
    assert done["status"] == "done", done
    assert [s["service"] for s in done["result"]["services"]] == ["falkordb"]

    calls_before = list(fake.calls)
    refused = await _call_product(
        engine, paths, "start_services", {"services": ["otel"]}
    )
    assert refused["status"] == "failed", refused
    assert refused["reason"] == "otel-off"
    assert refused["concerns"]["product"] == PRODUCT
    assert refused["concerns"]["services"] == ["otel"]
    assert not [
        c
        for c in fake.calls[len(calls_before) :]
        if len(c) > 1 and c[0] in ("pull", "create", "start", "stop", "remove")
    ]

    spec = next(s for s in boundary_specs(paths, fake) if s.name == "start_services")
    with pytest.raises(HubRefusal) as info:
        _ = await spec.run(
            OperationContext("op-test", Target(product=PRODUCT, workspace=None)),
            {"services": ["jaeger"]},
        )
    assert info.value.reason.value == "otel-off"
    assert f"finecode-hub otel on {PRODUCT}" in info.value.message


async def test_failing_otel_start_in_services_start_keeps_the_setting_on(
    tmp_path: Path,
) -> None:
    """A failing otel start fails only otel; the setting stays on."""
    paths, _layout, fake, engine = _setup(tmp_path, otel_on=True)
    fake.pull_failures.add(OTEL_IMAGE)
    failed = await _call_product(engine, paths, "start_services")
    assert failed["status"] == "failed", failed
    assert failed["reason"] == "service-failed"
    assert failed["concerns"]["services"] == ["otel"]
    assert read_registry(paths.registry_path).products[PRODUCT].otel_on is True

    fake.pull_failures.discard(OTEL_IMAGE)
    done = await _call_product(engine, paths, "start_services")
    assert done["status"] == "done", done
    assert [s["service"] for s in done["result"]["services"]] == [
        "falkordb",
        "jaeger",
        "otel",
    ]
    assert len(fake.copies) == 2


async def test_stop_of_the_stack_while_off_is_allowed_while_boundaries_run(
    tmp_path: Path,
) -> None:
    """While off, stopping only the stack succeeds beside running boundaries."""
    paths, layout_root, fake, engine = _setup(tmp_path, otel_on=False)
    _running_boundary(paths, layout_root, fake)
    _ = fake.add_container(_service("svc-1", "falkordb", ContainerStatus.RUNNING))
    _ = fake.add_container(
        _service("otel-1", "otel", ContainerStatus.RUNNING, template="1")
    )
    _ = fake.add_container(
        _service("jaeger-1", "jaeger", ContainerStatus.RUNNING, template="1")
    )
    outcome = await _call_product(
        engine, paths, "stop_services", {"services": ["otel", "jaeger"]}
    )
    assert outcome["status"] == "done", outcome
    assert fake.containers["otel-1"].status is ContainerStatus.EXITED
    assert fake.containers["jaeger-1"].status is ContainerStatus.EXITED
    assert fake.containers["svc-1"].status is ContainerStatus.RUNNING
    assert fake.containers["cid-main"].status is ContainerStatus.RUNNING


async def test_stop_of_the_stack_while_on_is_refused_naming_the_workspace(
    tmp_path: Path,
) -> None:
    """While on, stopping the stack beside a running boundary is refused."""
    paths, layout_root, fake, engine = _setup(tmp_path, otel_on=True)
    _running_boundary(paths, layout_root, fake)
    _ = fake.add_container(
        _service("otel-1", "otel", ContainerStatus.RUNNING, template="1")
    )
    outcome = await _call_product(
        engine, paths, "stop_services", {"services": ["otel", "jaeger"]}
    )
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "boundary-not-stopped"
    assert outcome["concerns"]["workspaces"] == ["main"]
    assert fake.containers["otel-1"].status is ContainerStatus.RUNNING


async def test_stop_naming_falkordb_and_otel_is_refused_before_any_engine_stop(
    tmp_path: Path,
) -> None:
    """A stop naming FalkorDB is refused whole, before any engine stop."""
    paths, layout_root, fake, engine = _setup(tmp_path, otel_on=False)
    _running_boundary(paths, layout_root, fake)
    _ = fake.add_container(_service("svc-1", "falkordb", ContainerStatus.RUNNING))
    _ = fake.add_container(
        _service("otel-1", "otel", ContainerStatus.RUNNING, template="1")
    )
    outcome = await _call_product(
        engine, paths, "stop_services", {"services": ["falkordb", "otel"]}
    )
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "boundary-not-stopped"
    assert _engine_calls(fake, "stop") == []


async def test_failed_otel_stop_is_named_and_a_repeat_stops_it(tmp_path: Path) -> None:
    """A stop that leaves otel running is named; repeating it stops otel."""
    paths, _layout, fake, engine = _setup(tmp_path, otel_on=False)
    _ = fake.add_container(
        _service("otel-1", "otel", ContainerStatus.RUNNING, template="1")
    )
    fake.stop_leaves_running.add("otel-1")
    failed = await _call_product(engine, paths, "stop_services", {"services": ["otel"]})
    assert failed["status"] == "failed", failed
    assert failed["reason"] == "service-failed"
    assert failed["concerns"]["services"] == ["otel"]
    fake.stop_leaves_running.discard("otel-1")
    done = await _call_product(engine, paths, "stop_services", {"services": ["otel"]})
    assert done["status"] == "done", done
    assert fake.containers["otel-1"].status is ContainerStatus.EXITED


async def test_services_start_refreshes_forwarders_of_running_boundaries(
    tmp_path: Path,
) -> None:
    """A services start brings running boundaries' forwarders to template 2."""
    paths, layout_root, fake, engine = _setup(tmp_path, otel_on=True)
    fake.networks.add("fch-proj_default")
    _running_boundary(paths, layout_root, fake, "main")
    _ = attach_container(
        paths, layout_root, "other", container_id="cid-other", project="fch-proj2"
    )
    _ = fake.add_container(
        make_container(
            "cid-other",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root),
            project="fch-proj2",
        )
    )
    _ = fake.add_container(_forwarder("fwd-old", "main", ContainerStatus.RUNNING, "1"))
    outcome = await _call_product(engine, paths, "start_services")
    assert outcome["status"] == "done", outcome
    forwarders = outcome["result"]["forwarders"]
    assert [entry["workspace"] for entry in forwarders] == ["main"]
    entry = forwarders[0]
    assert entry["outcome"] == "started"
    assert entry["container"] != "fwd-old"
    refreshed = fake.containers[entry["container"]]
    assert (FORWARDER_TEMPLATE_LABEL, "2") in refreshed.hub_labels
    assert "fwd-old" not in fake.containers
    assert not any(
        container.project == forwarder_project("fch-proj2")
        for container in fake.containers.values()
    )
    assert fake.containers["cid-main"].status is ContainerStatus.RUNNING
    assert fake.containers["cid-other"].status is ContainerStatus.EXITED
    assert not any(
        len(c) > 1 and c[0] in ("stop", "remove") and c[1] in ("cid-main", "cid-other")
        for c in fake.calls
    )


async def test_setting_changes_touch_no_container(tmp_path: Path) -> None:
    """Turning otel off and on changes no container; IDs survive a restart."""
    paths, _layout, fake, engine = _setup(tmp_path, otel_on=True)
    started = await _call_product(engine, paths, "start_services")
    assert started["status"] == "done", started
    first_ids = {s["service"]: s["container"] for s in started["result"]["services"]}
    calls_before = list(fake.calls)
    off = await _call_product(engine, paths, "set_otel", {"on": False})
    assert off["status"] == "done", off
    assert fake.containers[first_ids["otel"]].status is ContainerStatus.RUNNING
    assert not [
        c
        for c in fake.calls[len(calls_before) :]
        if len(c) > 1 and c[0] in ("stop", "remove", "create", "start")
    ]
    on = await _call_product(engine, paths, "set_otel", {"on": True})
    assert on["status"] == "done", on
    stopped = await _call_product(
        engine, paths, "stop_services", {"services": ["otel"]}
    )
    assert stopped["status"] == "done", stopped
    restarted = await _call_product(
        engine, paths, "start_services", {"services": ["otel"]}
    )
    assert restarted["status"] == "done", restarted
    second_ids = {s["service"]: s["container"] for s in restarted["result"]["services"]}
    assert second_ids["otel"] == first_ids["otel"]
