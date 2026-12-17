"""Real-engine product-services tests (owner's host run, Task 4s.10)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import typing
import uuid
from pathlib import Path

from finecode_hub.boundaries.docker import DockerEngine
from finecode_hub.boundaries.ops import boundary_specs
from finecode_hub.boundaries.service_templates import (
    service_project,
    services_network,
)
from finecode_hub.engine import Engine, OperationCatalogue
from finecode_hub.model import CallRequest, Started
from finecode_hub.paths import HubPaths, InstallIdentity, ensure_state_dir
from finecode_hub.records import RecordLoaded, read_record
from tests.support.boundary_hub import container_settings, register_product
from tests.support.workspaces import make_workspace


def _docker(
    *args: str, input_text: str | None = None, timeout: float = 120.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        input=input_text,
    )


def _docker_ok(
    *args: str, input_text: str | None = None, timeout: float = 120.0
) -> subprocess.CompletedProcess[str]:
    result = _docker(*args, input_text=input_text, timeout=timeout)
    assert result.returncode == 0, f"docker {' '.join(args)}: {result.stderr.strip()}"
    return result


def _unique_product() -> str:
    return f"hubsvc{uuid.uuid4().hex[:10]}"


def _setup(tmp_path: Path, *products: str) -> tuple[HubPaths, Path, Engine]:
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )
    ensure_state_dir(paths)
    layout_root = tmp_path / "layout"
    (layout_root / ".shared").mkdir(parents=True)
    settings = container_settings(
        image="busybox:1.37",
        user=f"{os.getuid()}:{os.getgid()}",
        capabilities=(),
        prepare=(("sh", "-c", "echo prepared > /tmp/p"),),
        start=(("sh", "-c", "true"),),
    )
    for product in products:
        _ = register_product(paths, layout_root, product=product, settings=settings)
        _ = make_workspace(paths, layout_root, product, "main")
        _ = make_workspace(paths, layout_root, product, "other")
    engine = DockerEngine.for_server(paths)
    hub = Engine(
        paths=paths,
        catalogue=OperationCatalogue(boundary_specs(paths, engine)),
        release="0.1.0",
        container_engine=engine,
    )
    return paths, layout_root, hub


def _outcomes(paths: HubPaths) -> dict[str, typing.Any]:
    loaded = read_record(paths.operations_path)
    assert isinstance(loaded, RecordLoaded)
    data = loaded.data.get("outcomes")
    assert isinstance(data, dict)
    return data


async def _call(
    paths: HubPaths, hub: Engine, operation: str, product: str, workspace: str
) -> typing.Any:
    started = await hub.call(
        CallRequest(
            operation=operation,
            target={"product": product, "workspace": workspace},
            params={},
            subscribe=False,
        ),
        subscriber=None,
    )
    assert isinstance(started, Started)
    key = f"{product}/{workspace}"
    for _ in range(900):
        found = _outcomes(paths).get(key)
        if found is not None:
            return found
        await asyncio.sleep(0.2)
    raise AssertionError(f"no outcome for {operation} {key}")


_BUILTIN_NETWORKS = frozenset({"bridge", "host", "none"})


def _network_names_of(container_id: str) -> set[str]:
    """Names of the networks a container is attached to, for removal after it."""
    result = _docker(
        "inspect",
        "-f",
        "{{range $name, $_ := .NetworkSettings.Networks}}{{$name}}\n{{end}}",
        container_id,
        timeout=60,
    )
    return {
        name.strip()
        for name in result.stdout.splitlines()
        if name.strip() and name.strip() not in _BUILTIN_NETWORKS
    }


def _teardown(products: typing.Iterable[str]) -> None:
    """Remove everything a product's start created, workspace networks included.

    Each workspace start creates a `<project>_default` network. Removing only
    the containers leaks one network per test, and the engine's default address
    pool (about 30 networks) runs out after a few runs.
    """
    for product in products:
        networks: set[str] = set()
        for label in (
            f"dev.finecode.hub.service-product={product}",
            f"dev.finecode.hub.forwarder-product={product}",
            f"dev.finecode.hub.product={product}",
        ):
            listed = _docker("ps", "-aq", "--filter", f"label={label}", timeout=60)
            for container_id in listed.stdout.splitlines():
                if container_id.strip():
                    networks |= _network_names_of(container_id.strip())
                    _ = _docker("rm", "-f", container_id.strip(), timeout=60)
        _ = _docker(
            "volume", "rm", f"{service_project(product, 'falkordb')}_data", timeout=60
        )
        networks.add(services_network(product))
        for network in sorted(networks):
            _ = _docker("network", "rm", network, timeout=60)


def _redis(container_id: str, *commands: str, timeout: float = 20.0) -> str:
    payload = "".join(f"{command}\r\n" for command in commands)
    result = _docker(
        "exec",
        "-i",
        container_id,
        "nc",
        "-w",
        "5",
        "falkordb",
        "6379",
        input_text=payload,
        timeout=timeout,
    )
    return result.stdout + result.stderr


def _inspect(container_id: str) -> dict[str, typing.Any]:
    result = _docker_ok("inspect", container_id)
    parsed = json.loads(result.stdout)
    assert isinstance(parsed, list) and parsed
    return typing.cast(dict[str, typing.Any], parsed[0])


async def test_workspace_reaches_its_own_falkordb(tmp_path: Path) -> None:
    """A workspace answers PING through falkordb:6379; another product's data is separate."""
    p1, p2 = _unique_product(), _unique_product()
    paths, _layout, hub = _setup(tmp_path, p1, p2)
    try:
        start1 = await _call(paths, hub, "start", p1, "main")
        start2 = await _call(paths, hub, "start", p2, "main")
        assert start1["status"] == "done", start1
        assert start2["status"] == "done", start2
        cid1 = typing.cast(str, start1["result"]["container"])
        cid2 = typing.cast(str, start2["result"]["container"])
        assert "+PONG" in _redis(cid1, "PING")
        assert "+OK" in _redis(cid1, "SET hubtestkey hello")
        other = _redis(cid2, "GET hubtestkey")
        assert "hello" not in other
    finally:
        _teardown([p1, p2])


async def test_no_connection_reaches_another_workspace_through_falkordb(
    tmp_path: Path,
) -> None:
    """REPLICAOF through FalkorDB never reaches a listener in workspace B."""
    product = _unique_product()
    paths, _layout, hub = _setup(tmp_path, product)
    try:
        start_a = await _call(paths, hub, "start", product, "main")
        start_b = await _call(paths, hub, "start", product, "other")
        assert start_a["status"] == "done", start_a
        assert start_b["status"] == "done", start_b
        cid_a = typing.cast(str, start_a["result"]["container"])
        cid_b = typing.cast(str, start_b["result"]["container"])
        b_ip = _docker_ok(
            "inspect",
            "-f",
            "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
            cid_b,
        ).stdout.split()[0]
        _ = _docker_ok(
            "exec", "-d", cid_b, "sh", "-c", "nc -l -p 7777 > /tmp/heard.txt"
        )
        await asyncio.sleep(1.0)
        _ = _redis(cid_a, f"REPLICAOF {b_ip} 7777", "REPLICAOF NO ONE", timeout=30.0)
        await asyncio.sleep(3.0)
        heard = _docker("exec", cid_b, "cat", "/tmp/heard.txt", timeout=30)
        assert heard.stdout.strip() == ""
        assert "+PONG" in _redis(cid_a, "PING")
    finally:
        _teardown([product])


async def test_stop_of_a_keeps_falkordb_for_b(tmp_path: Path) -> None:
    """Stopping A leaves FalkorDB and B's falkordb:6379 working."""
    product = _unique_product()
    paths, _layout, hub = _setup(tmp_path, product)
    try:
        start_a = await _call(paths, hub, "start", product, "main")
        start_b = await _call(paths, hub, "start", product, "other")
        assert start_a["status"] == "done", start_a
        assert start_b["status"] == "done", start_b
        falkordb_id = typing.cast(str, start_a["result"]["services"][0]["container"])
        cid_b = typing.cast(str, start_b["result"]["container"])
        stop_a = await _call(paths, hub, "stop", product, "main")
        assert stop_a["status"] == "done", stop_a
        assert "+PONG" in _redis(cid_b, "PING")
        inspected = _inspect(falkordb_id)
        assert inspected["State"]["Running"] is True
    finally:
        _teardown([product])


async def test_service_and_forwarder_definitions_on_the_engine(tmp_path: Path) -> None:
    """On a real engine the definitions publish nothing and join only their networks."""
    product = _unique_product()
    paths, _layout, hub = _setup(tmp_path, product)
    try:
        start = await _call(paths, hub, "start", product, "main")
        assert start["status"] == "done", start
        service_report = start["result"]["services"][0]
        forwarder_report = start["result"]["forwarder"]
        assert service_report["container"] is not None, service_report
        assert forwarder_report["container"] is not None, forwarder_report
        falkordb_id = typing.cast(str, service_report["container"])
        forwarder_id = typing.cast(str, forwarder_report["container"])
        falk = _inspect(falkordb_id)
        assert not falk["HostConfig"].get("PortBindings")
        assert falk["HostConfig"]["RestartPolicy"]["Name"] == "no"
        assert set(falk["NetworkSettings"]["Networks"]) == {services_network(product)}
        mounts = falk.get("Mounts") or []
        assert mounts and all(mount.get("Type") == "volume" for mount in mounts)
        assert all(mount.get("Destination") == "/data" for mount in mounts)
        fwd = _inspect(forwarder_id)
        assert fwd["HostConfig"]["RestartPolicy"]["Name"] == "no"
        assert not (fwd.get("Mounts") or [])
        networks = set(fwd["NetworkSettings"]["Networks"])
        assert services_network(product) in networks
        assert len(networks) == 2
    finally:
        _teardown([product])
