"""Real-engine otel stack tests (owner's host run, Task 4o.9).

One otel instance per product, started with a workspace start while the
setting is on and stopped only by the product operation (D5.G33 as
delivered). Grafana and Jaeger publish only on loopback and are not
reachable from inside a workspace.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
import typing
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from finecode_hub.boundaries.docker import DockerEngine
from finecode_hub.boundaries.otel_template import COLLECTOR_CONFIG
from finecode_hub.boundaries.service_templates import (
    service_project,
    services_network,
)
from finecode_hub.catalogue import release_catalogue
from finecode_hub.engine import Engine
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


def _exec(
    container_id: str, *argv: str, timeout: float = 60.0
) -> subprocess.CompletedProcess[str]:
    return _docker("exec", container_id, *argv, timeout=timeout)


def _unique_product() -> str:
    return f"hubotel{uuid.uuid4().hex[:10]}"


def _set_otel(paths: HubPaths, product: str, on: bool) -> None:
    data = json.loads(paths.registry_path.read_text(encoding="utf-8"))
    if on:
        data["products"][product]["otel_on"] = True
    else:
        data["products"][product].pop("otel_on", None)
    _ = paths.registry_path.write_text(json.dumps(data), encoding="utf-8")


def _setup(tmp_path: Path, product: str) -> tuple[HubPaths, Path, Engine]:
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )
    ensure_state_dir(paths)
    layout_root = tmp_path / "layout"
    (layout_root / ".shared").mkdir(parents=True)
    settings = container_settings(
        image="python:3.14-alpine",
        user=f"{os.getuid()}:{os.getgid()}",
        capabilities=(),
        prepare=(("sh", "-c", "echo prepared > /tmp/p"),),
        start=(("sh", "-c", "true"),),
    )
    _ = register_product(paths, layout_root, product=product, settings=settings)
    _ = make_workspace(paths, layout_root, product, "main")
    engine = DockerEngine.for_server(paths)
    hub = Engine(
        paths=paths,
        catalogue=release_catalogue(paths, container_engine=engine),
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
    paths: HubPaths,
    hub: Engine,
    operation: str,
    product: str,
    workspace: str | None,
    params: dict[str, typing.Any] | None = None,
) -> typing.Any:
    started = await hub.call(
        CallRequest(
            operation=operation,
            target={"product": product, "workspace": workspace},
            params=params or {},
            subscribe=False,
        ),
        subscriber=None,
    )
    assert isinstance(started, Started)
    key = product if workspace is None else f"{product}/{workspace}"
    for _ in range(900):
        found = _outcomes(paths).get(key)
        if found is not None:
            return found
        await asyncio.sleep(0.2)
    raise AssertionError(f"no outcome for {operation} {key}")


_BUILTIN_NETWORKS = frozenset({"bridge", "host", "none"})


def _network_names_of(container_id: str) -> set[str]:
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
        for service, volume_key in (
            ("falkordb", "data"),
            ("otel", "data"),
            ("otel", "otelcol"),
        ):
            _ = _docker(
                "volume",
                "rm",
                f"{service_project(product, service)}_{volume_key}",
                timeout=60,
            )
        networks.add(services_network(product))
        for network in sorted(networks):
            _ = _docker("network", "rm", network, timeout=60)


def _inspect(container_id: str) -> dict[str, typing.Any]:
    result = _docker_ok("inspect", container_id)
    parsed = json.loads(result.stdout)
    assert isinstance(parsed, list) and parsed
    return typing.cast(dict[str, typing.Any], parsed[0])


def _published_port(container: dict[str, typing.Any], private: str) -> tuple[str, str]:
    # `HostConfig.PortBindings` holds the request (an ephemeral port is ""); the
    # port Docker picked is in `NetworkSettings.Ports`.
    bindings = container["NetworkSettings"]["Ports"][private]
    return bindings[0]["HostIp"], bindings[0]["HostPort"]


def _service_container(start_result: dict[str, typing.Any], service: str) -> str:
    for report in start_result["services"]:
        if report["service"] == service:
            assert report["container"] is not None, report
            return typing.cast(str, report["container"])
    raise AssertionError(f"no service report for {service}: {start_result}")


_POST_LOG_SCRIPT = """
import json, time, urllib.request
marker = __MARKER__
payload = {"resourceLogs": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "finecode"}}]}, "scopeLogs": [{"scope": {"name": "hub-otel-real"}, "logRecords": [{"timeUnixNano": str(time.time_ns()), "severityText": "INFO", "body": {"stringValue": marker}}]}]}]}
request = urllib.request.Request("http://otel-lgtm:4318/v1/logs", data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST")
with urllib.request.urlopen(request, timeout=15) as response:
    print(response.status)
"""


def _post_log(container_id: str, marker: str) -> None:
    script = _POST_LOG_SCRIPT.replace("__MARKER__", repr(marker))
    result = _exec(container_id, "python3", "-c", script)
    assert result.returncode == 0, result.stderr
    assert "200" in result.stdout


def _connects(container_id: str, host: str, port: int) -> bool:
    script = (
        "import socket, sys\n"
        "s = socket.socket()\n"
        "s.settimeout(3)\n"
        "try:\n"
        "    s.connect((sys.argv[1], int(sys.argv[2])))\n"
        "except OSError:\n"
        "    sys.exit(1)\n"
    )
    result = _exec(container_id, "python3", "-c", script, host, str(port), timeout=30)
    return result.returncode == 0


def _query_loki(grafana_port: str, marker: str, timeout_s: float = 180.0) -> bool:
    """True once Loki returns the marker; on timeout raise with the last answer."""
    query = '{service_name="finecode"} |= "' + marker + '"'
    start_ns = str(int(time.time() * 1_000_000_000) - 3_600_000_000_000)
    params = urllib.parse.urlencode({"query": query, "start": start_ns, "limit": "100"})
    url = (
        f"http://127.0.0.1:{grafana_port}/api/datasources/proxy/uid/loki"
        f"/loki/api/v1/query_range?{params}"
    )
    last = "no answer"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=10) as response:
                body = response.read().decode("utf-8", "replace")
            if marker in body:
                return True
            last = f"HTTP {response.status}: {body[:500]}"
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:500]}"
        except OSError as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(2.0)
    raise AssertionError(f"marker {marker!r} not found in {url}; last answer: {last}")


def _ping_falkordb(container_id: str) -> bool:
    script = (
        "import socket\n"
        "s = socket.create_connection(('falkordb', 6379), timeout=5)\n"
        "s.sendall(b'PING\\r\\n')\n"
        "print(s.recv(64).decode())\n"
    )
    result = _exec(container_id, "python3", "-c", script, timeout=30)
    return "+PONG" in result.stdout


async def test_otel_mounts_only_the_copy_and_config_is_copied(tmp_path: Path) -> None:
    """Otel mounts one read-only bind; its copied collector equals the constant."""
    product = _unique_product()
    paths, _layout, hub = _setup(tmp_path, product)
    _set_otel(paths, product, True)
    try:
        start = await _call(paths, hub, "start", product, "main")
        assert start["status"] == "done", start
        otel_id = _service_container(start["result"], "otel")
        jaeger_id = _service_container(start["result"], "jaeger")
        otel = _inspect(otel_id)
        mounts = otel.get("Mounts") or []
        binds = [m for m in mounts if m.get("Type") == "bind"]
        assert len(binds) == 1, mounts
        assert binds[0]["Destination"] == "/hub-telemetry"
        assert binds[0]["Source"] == str(paths.telemetry_dir(product))
        assert binds[0].get("RW") is False
        assert all(m.get("Type") == "volume" for m in mounts if m is not binds[0])
        bindings = otel["HostConfig"].get("PortBindings") or {}
        assert set(bindings) == {"3000/tcp"}
        host_ip, _host_port = _published_port(otel, "3000/tcp")
        assert host_ip == "127.0.0.1"
        assert set(otel["NetworkSettings"]["Networks"]) == {services_network(product)}
        listed = _exec(otel_id, "ls", "/hub-telemetry")
        assert listed.returncode == 0, listed.stderr
        copied = _exec(otel_id, "cat", "/otel-lgtm/otelcol-config.yaml")
        assert copied.returncode == 0, copied.stderr
        assert copied.stdout == COLLECTOR_CONFIG

        jaeger = _inspect(jaeger_id)
        # The Hub gives Jaeger no mount; the image's own `VOLUME /tmp` makes one
        # anonymous volume, which is not a bind and has a 64-hex name.
        for mount in jaeger.get("Mounts") or []:
            assert mount.get("Type") == "volume", mount
            assert re.fullmatch(r"[0-9a-f]{64}", mount.get("Name", "")), mount
        jaeger_bindings = jaeger["HostConfig"].get("PortBindings") or {}
        assert set(jaeger_bindings) == {"16686/tcp"}
        assert _published_port(jaeger, "16686/tcp")[0] == "127.0.0.1"
    finally:
        _teardown([product])


async def test_workspace_reaches_otel_and_logs_are_queryable(tmp_path: Path) -> None:
    """A workspace posts OTLP logs the user can query; Grafana stays host-only."""
    product = _unique_product()
    paths, _layout, hub = _setup(tmp_path, product)
    _set_otel(paths, product, True)
    try:
        start = await _call(paths, hub, "start", product, "main")
        assert start["status"] == "done", start
        workspace_id = typing.cast(str, start["result"]["container"])
        otel_id = _service_container(start["result"], "otel")
        assert _connects(workspace_id, "otel-lgtm", 4317)
        assert _connects(workspace_id, "otel-lgtm", 4318)
        _post_log(workspace_id, "hubotelmarker42")
        grafana_port = _published_port(_inspect(otel_id), "3000/tcp")[1]
        assert _query_loki(grafana_port, "hubotelmarker42")

        # The forwarder does not forward Grafana's port into the workspace.
        assert not _connects(workspace_id, "otel-lgtm", 3000)
        # The host-published Grafana port is not reachable from inside either.
        networks = _inspect(workspace_id)["NetworkSettings"]["Networks"]
        gateway = next(
            info["Gateway"] for info in networks.values() if info.get("Gateway")
        )
        assert not _connects(workspace_id, gateway, int(grafana_port))
        # And from otel, a listener in the workspace is not reachable.
        _ = _docker_ok(
            "exec",
            "-d",
            workspace_id,
            "python3",
            "-c",
            "import socket; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(('0.0.0.0', 7777)); s.listen(1); s.accept()",
            timeout=30,
        )
        workspace_ip = next(
            info["IPAddress"] for info in networks.values() if info.get("IPAddress")
        )
        assert not _connects(otel_id, workspace_ip, 7777)
    finally:
        _teardown([product])


async def test_later_otel_start_and_restart_keep_a_running_workspace(
    tmp_path: Path,
) -> None:
    """Otel started later is reached without a restart; restart keeps the log."""
    product = _unique_product()
    paths, _layout, hub = _setup(tmp_path, product)
    try:
        start = await _call(paths, hub, "start", product, "main")
        assert start["status"] == "done", start
        workspace_id = typing.cast(str, start["result"]["container"])
        assert [s["service"] for s in start["result"]["services"]] == ["falkordb"]

        _set_otel(paths, product, True)
        turned_on = await _call(paths, hub, "set_otel", product, None, {"on": True})
        assert turned_on["status"] == "done", turned_on
        started = await _call(paths, hub, "start_services", product, None)
        assert started["status"] == "done", started
        otel_id = _service_container(started["result"], "otel")
        assert _connects(workspace_id, "otel-lgtm", 4318)
        _post_log(workspace_id, "hubotelmarker99")
        grafana_port = _published_port(_inspect(otel_id), "3000/tcp")[1]
        assert _query_loki(grafana_port, "hubotelmarker99")

        turned_off = await _call(paths, hub, "set_otel", product, None, {"on": False})
        assert turned_off["status"] == "done", turned_off
        stopped = await _call(
            paths,
            hub,
            "stop_services",
            product,
            None,
            {"services": ["otel", "jaeger"]},
        )
        assert stopped["status"] == "done", stopped
        assert _ping_falkordb(workspace_id)

        _set_otel(paths, product, True)
        restarted = await _call(paths, hub, "start_services", product, None)
        assert restarted["status"] == "done", restarted
        restarted_port = _published_port(
            _inspect(_service_container(restarted["result"], "otel")), "3000/tcp"
        )[1]
        assert _query_loki(restarted_port, "hubotelmarker99", timeout_s=60.0)

        # One otel instance per product: stopping the workspace leaves it up.
        stopped_ws = await _call(paths, hub, "stop", product, "main")
        assert stopped_ws["status"] == "done", stopped_ws
        assert _inspect(otel_id)["State"]["Running"] is True
    finally:
        _teardown([product])
