"""Services product operations: start, stop, exclusion and cancellation."""

from __future__ import annotations

import asyncio
import signal
import subprocess
import sys
import typing
from pathlib import Path

import pytest

from finecode_hub.boundaries.engine import ContainerInfo, ContainerStatus
from finecode_hub.boundaries.ops import boundary_specs
from finecode_hub.boundaries.service_templates import (
    SERVICE_LABEL,
    SERVICE_PRODUCT_LABEL,
    service_project,
)
from finecode_hub.engine import Engine, OperationContext
from finecode_hub.errors import HubRefusal
from finecode_hub.model import CallRequest, Started, Target
from finecode_hub.paths import HubPaths
from finecode_hub.records import read_operations
from tests.support.boundary_hub import (
    attach_container,
    call_operation,
    engine_with_specs,
    layout_mounts,
    make_container,
    make_layout,
    make_paths,
    register_product,
    wait_for_outcome,
)
from tests.support.fake_engine import FakeEngine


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


def _setup(tmp_path: Path) -> tuple[HubPaths, Path, FakeEngine, Engine]:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    fake = FakeEngine(paths)
    return paths, layout_root, fake, engine_with_specs(paths, fake)


def _outcome_key() -> str:
    return "finecode"


async def _call_product(
    engine: Engine,
    paths: HubPaths,
    operation: str,
    params: dict[str, typing.Any] | None = None,
) -> typing.Any:
    started = await engine.call(
        CallRequest(
            operation=operation,
            target={"product": "finecode", "workspace": None},
            params=params or {},
            subscribe=False,
        ),
        subscriber=None,
    )
    assert isinstance(started, Started)
    return await wait_for_outcome(paths, _outcome_key())


async def _wait_for(predicate: typing.Callable[[], bool]) -> None:
    for _ in range(300):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never met")


async def test_start_services_starts_falkordb_and_fails_naming_it(
    tmp_path: Path,
) -> None:
    """start_services starts FalkorDB and names it when its start fails."""
    paths, _layout, _fake, engine = _setup(tmp_path)
    outcome = await _call_product(engine, paths, "start_services")
    assert outcome["status"] == "done", outcome
    assert outcome["result"]["services"][0]["service"] == "falkordb"
    assert outcome["result"]["services"][0]["outcome"] == "started"
    # failing pull -> service-failed naming it
    paths2, _l2, fake2, engine2 = _setup(tmp_path / "second")
    fake2.pull_failures.add("falkordb/falkordb:v4.18.4-alpine")
    failed = await _call_product(engine2, paths2, "start_services")
    assert failed["status"] == "failed", failed
    assert failed["reason"] == "service-failed"
    assert failed["concerns"]["services"] == ["falkordb"]


async def test_start_services_refuses_an_unknown_name_before_any_engine_call(
    tmp_path: Path,
) -> None:
    """An unknown service name is refused before any engine call."""
    paths, _layout, fake, engine = _setup(tmp_path)
    outcome = await _call_product(
        engine, paths, "start_services", {"services": ["bogus"]}
    )
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "unknown-service"
    assert outcome["concerns"]["service"] == "bogus"
    assert not any(
        len(c) > 1 and c[0] in ("pull", "create", "start") for c in fake.calls
    )


async def test_stop_services_is_refused_while_a_boundary_runs_naming_it(
    tmp_path: Path,
) -> None:
    """stop_services is refused naming each running workspace and its stop."""
    paths, layout_root, fake, engine = _setup(tmp_path)
    _ = attach_container(
        paths, layout_root, "main", container_id="cid-1", project="fch-proj"
    )
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.RUNNING,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    _ = fake.add_container(_service("svc-1", "falkordb", ContainerStatus.RUNNING))
    outcome = await _call_product(engine, paths, "stop_services")
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "boundary-not-stopped"
    assert outcome["concerns"]["workspaces"] == ["main"]
    spec = next(s for s in boundary_specs(paths, fake) if s.name == "stop_services")
    with pytest.raises(HubRefusal) as refusal:
        _ = await spec.run(
            OperationContext("op-test", Target(product="finecode", workspace=None)), {}
        )
    assert "finecode-hub stop finecode main" in refusal.value.message
    assert fake.containers["svc-1"].status is ContainerStatus.RUNNING


async def test_stop_services_stops_known_and_unknown_labelled_services(
    tmp_path: Path,
) -> None:
    """stop_services stops every labelled service, or only the named ones."""
    paths, _layout, fake, engine = _setup(tmp_path)
    _ = fake.add_container(_service("svc-1", "falkordb", ContainerStatus.RUNNING))
    _ = fake.add_container(_service("otel-1", "otel-lgtm", ContainerStatus.RUNNING))
    outcome = await _call_product(engine, paths, "stop_services")
    assert outcome["status"] == "done", outcome
    assert fake.containers["svc-1"].status is ContainerStatus.EXITED
    assert fake.containers["otel-1"].status is ContainerStatus.EXITED
    paths2, _l2, fake2, engine2 = _setup(tmp_path / "second")
    _ = fake2.add_container(_service("svc-1", "falkordb", ContainerStatus.RUNNING))
    _ = fake2.add_container(_service("otel-1", "otel-lgtm", ContainerStatus.RUNNING))
    outcome2 = await _call_product(
        engine2, paths2, "stop_services", {"services": ["otel-lgtm"]}
    )
    assert outcome2["status"] == "done", outcome2
    assert fake2.containers["svc-1"].status is ContainerStatus.RUNNING
    assert fake2.containers["otel-1"].status is ContainerStatus.EXITED


async def test_services_operations_and_workspace_starts_exclude_each_other(
    tmp_path: Path,
) -> None:
    """A services operation and a workspace start refuse each other while running."""
    paths, layout_root, fake, engine = _setup(tmp_path)
    _ = attach_container(
        paths, layout_root, "main", container_id="cid-1", project="fch-proj"
    )
    fake.networks.add("fch-proj_default")
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    gate = fake.gate("start")
    start_task = asyncio.ensure_future(call_operation(engine, paths, "start", "main"))
    await _wait_for(lambda: any(c[0] == "start" for c in fake.calls))
    with pytest.raises(HubRefusal) as refused:
        _ = await _call_product(engine, paths, "stop_services")
    assert refused.value.reason.value == "operation-running"
    gate.set()
    started = await asyncio.wait_for(start_task, timeout=30)
    assert started["status"] == "done", started
    # Reverse: a running start_services refuses a workspace start.
    paths2, layout2, fake2, engine2 = _setup(tmp_path / "second")
    _ = attach_container(
        paths2, layout2, "main", container_id="cid-1", project="fch-proj"
    )
    _ = fake2.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout2),
            project="fch-proj",
        )
    )
    gate2 = fake2.gate("pull")
    services_task = asyncio.ensure_future(
        _call_product(engine2, paths2, "start_services")
    )
    await _wait_for(lambda: any(len(c) > 0 and c[0] == "pull" for c in fake2.calls))
    with pytest.raises(HubRefusal) as refused2:
        _ = await call_operation(engine2, paths2, "start", "main")
    assert refused2.value.reason.value == "operation-running"
    gate2.set()
    done = await asyncio.wait_for(services_task, timeout=30)
    assert done["status"] == "done", done


async def test_cancel_of_a_services_operation_is_not_cancellable(
    tmp_path: Path,
) -> None:
    """Cancelling a services operation is refused not-cancellable."""
    paths, _layout, fake, engine = _setup(tmp_path)
    _ = fake.add_container(_service("svc-1", "falkordb", ContainerStatus.RUNNING))
    gate = fake.gate("stop")
    task = asyncio.ensure_future(_call_product(engine, paths, "stop_services"))
    await _wait_for(lambda: any(c[0] == "stop" for c in fake.calls))
    operations = read_operations(paths.operations_path)
    live = [entry for entry in operations.entries if entry.id]
    assert len(live) == 1
    live_id = live[0].id
    assert isinstance(live_id, str)
    with pytest.raises(HubRefusal) as refused:
        engine.cancel(live_id)
    assert refused.value.reason.value == "not-cancellable"
    gate.set()
    outcome = await asyncio.wait_for(task, timeout=30)
    assert outcome["status"] == "done", outcome


def _spawn_child(script: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(Path(__file__).resolve().parents[3]),
    )


def _ready(ready: Path) -> bool:
    return ready.exists()


async def test_killed_server_during_stop_services_leaves_nothing_interrupted(
    tmp_path: Path,
) -> None:
    """A killed server during stop_services leaves no entry refusing later starts."""
    paths, _layout, fake, _engine = _setup(tmp_path)
    _ = fake.add_container(_service("svc-1", "falkordb", ContainerStatus.RUNNING))
    ready = tmp_path / "child-ready"
    script = (
        "import asyncio, pathlib, sys\n"
        "sys.path.insert(0, 'finecode_hub/src')\n"
        "sys.path.insert(0, 'finecode_hub')\n"
        "from finecode_hub.boundaries.ops import boundary_specs\n"
        "from finecode_hub.boundaries.engine import ContainerInfo, ContainerStatus\n"
        "from finecode_hub.boundaries.service_templates import SERVICE_LABEL, SERVICE_PRODUCT_LABEL, service_project\n"
        "from finecode_hub.engine import Engine, OperationCatalogue\n"
        "from finecode_hub.model import CallRequest\n"
        "from finecode_hub.paths import HubPaths, InstallIdentity\n"
        "from tests.support.fake_engine import FakeEngine\n"
        f"paths = HubPaths(state_dir=pathlib.Path({str(paths.state_dir)!r}), install=InstallIdentity(id='0000000000000000', prefix=pathlib.Path('/tmp')))\n"
        "async def main():\n"
        "    fake = FakeEngine(paths)\n"
        "    fake.gate('stop')\n"
        "    fake.add_container(ContainerInfo(id='svc-1', name='svc-1', status=ContainerStatus.RUNNING, project=service_project('finecode', 'falkordb'), mounts=(), image_id='sha256:x', hub_labels=((SERVICE_LABEL, 'falkordb'), (SERVICE_PRODUCT_LABEL, 'finecode'))))\n"
        "    engine = Engine(paths=paths, catalogue=OperationCatalogue(boundary_specs(paths, fake)), release='0.1.0')\n"
        "    started = await engine.call(CallRequest(operation='stop_services', target={'product': 'finecode', 'workspace': None}, params={}, subscribe=False), subscriber=None)\n"
        f"    pathlib.Path({str(ready)!r}).write_text(getattr(started, 'operation_id', 'started'))\n"
        "    await asyncio.sleep(3600)\n"
        "asyncio.run(main())\n"
    )
    child = _spawn_child(script)
    try:
        await _wait_for(lambda: _ready(ready))
        await asyncio.sleep(0.5)
    finally:
        child.send_signal(signal.SIGKILL)
        _ = child.wait(timeout=10)
    fake2 = FakeEngine(paths)
    _ = fake2.add_container(_service("svc-1", "falkordb", ContainerStatus.RUNNING))
    outcome = await _call_product(
        engine_with_specs(paths, fake2), paths, "start_services"
    )
    assert outcome["status"] == "done", outcome
