"""Service template literals and the fixed telemetry place."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import pwd
from pathlib import Path
from types import ModuleType

from finecode_hub.boundaries.definition import definition_digest, generate, project_name
from finecode_hub.boundaries.otel_template import COLLECTOR_CONFIG
from finecode_hub.paths import HubPaths, InstallIdentity
from finecode_hub.products.definition import Capability, ContainerSettings


def templates() -> ModuleType:
    return importlib.import_module("finecode_hub.boundaries.service_templates")


def _paths(tmp_path: Path, prefix: Path) -> HubPaths:
    return HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=prefix),
    )


def test_service_labels_and_telemetry_place_are_fixed(tmp_path: Path) -> None:
    """Labels and the telemetry place never change between releases or installs."""
    mod = templates()
    assert mod.SERVICE_PRODUCT_LABEL == "dev.finecode.hub.service-product"
    assert mod.SERVICE_LABEL == "dev.finecode.hub.service"
    assert mod.FORWARDER_PRODUCT_LABEL == "dev.finecode.hub.forwarder-product"
    assert mod.FORWARDER_WORKSPACE_LABEL == "dev.finecode.hub.forwarder-workspace"
    assert mod.FORWARDER_TEMPLATE_LABEL == "dev.finecode.hub.forwarder-template"
    expected_network = "fchs-" + hashlib.sha256(b"p1").hexdigest()[:20]
    assert mod.services_network("p1") == expected_network
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    one = _paths(tmp_path, tmp_path / "install-one")
    two = _paths(tmp_path / "other", tmp_path / "install-two")
    assert (
        one.telemetry_dir("p1")
        == home / ".local" / "state" / "finecode-hub-telemetry" / "p1"
    )
    assert one.telemetry_dir("p1") == two.telemetry_dir("p1")
    assert one.telemetry_root == home / ".local" / "state" / "finecode-hub-telemetry"
    assert one.telemetry_trash_dir == one.telemetry_root / ".trash"


def test_falkordb_definition_has_no_port_no_bind_and_only_the_services_network(
    tmp_path: Path,
) -> None:
    """FalkorDB is reachable only inside the product, with no host port."""
    mod = templates()
    template = mod.KNOWN_SERVICES[0]
    assert template.service.value == "falkordb"
    assert template.image == "falkordb/falkordb:v4.18.4-alpine"
    gen = mod.service_definition(_paths(tmp_path, tmp_path), "p1", template)
    assert gen.project.name == mod.service_project("p1", "falkordb")
    assert (
        gen.project.file
        == tmp_path / "state" / "boundaries" / gen.project.name / "compose.json"
    )
    compose = gen.compose
    assert set(compose["services"]) == {"hub-falkordb"}
    service = compose["services"]["hub-falkordb"]
    assert service["image"] == "falkordb/falkordb:v4.18.4-alpine"
    assert service["restart"] == "no"
    assert "ports" not in service
    assert "command" not in service
    assert service["labels"] == {
        "dev.finecode.hub.service-product": "p1",
        "dev.finecode.hub.service": "falkordb",
    }
    assert service["volumes"] == [
        {"type": "volume", "source": "data", "target": "/data"}
    ]
    network = mod.services_network("p1")
    assert set(service["networks"]) == {network}
    assert compose["networks"] == {network: {"name": network, "external": True}}
    assert compose["volumes"] == {"data": {}}


def test_forwarder_joins_exactly_the_workspace_and_services_networks(
    tmp_path: Path,
) -> None:
    """The forwarder sits on the workspace network as falkordb and only forwards onward."""
    mod = templates()
    workspace_project = project_name("p1", "main")
    gen = mod.forwarder_definition(
        _paths(tmp_path, tmp_path), "p1", "main", workspace_project
    )
    assert gen.project.name == f"{workspace_project}-fwd"
    service = gen.compose["services"]["forwarder"]
    assert service["image"] == "python:3.14-alpine"
    assert service["restart"] == "no"
    assert "ports" not in service
    assert "volumes" not in service
    assert service["labels"] == {
        "dev.finecode.hub.forwarder-product": "p1",
        "dev.finecode.hub.forwarder-workspace": "main",
        "dev.finecode.hub.forwarder-template": "2",
    }
    workspace_network = f"{workspace_project}_default"
    services_network = mod.services_network("p1")
    assert service["networks"][workspace_network] == {
        "aliases": ["falkordb", "otel-lgtm"]
    }
    assert service["networks"][services_network] == {}
    assert set(gen.compose["networks"]) == {workspace_network, services_network}
    command = service["command"]
    assert command is not None
    assert command[:2] == ["python", "-c"]
    assert command[3:] == [
        "6379=hub-falkordb:6379",
        "4317=hub-otel-lgtm:4317",
        "4318=hub-otel-lgtm:4318",
    ]


def test_service_definition_depends_on_the_product_name_only(tmp_path: Path) -> None:
    """Nothing in a product definition configures a service."""
    mod = templates()
    paths = _paths(tmp_path, tmp_path)
    for template in mod.KNOWN_SERVICES:
        first = mod.service_definition(paths, "alpha", template)
        second = mod.service_definition(paths, "beta", template)

        def normalized(
            gen: object, product: str, service: str = template.service.value
        ) -> str:
            text = json.dumps(gen.compose, sort_keys=True)  # type: ignore[attr-defined]
            text = text.replace(mod.services_network(product), "NETWORK")
            text = text.replace(mod.service_project(product, service), "PROJECT")
            return text.replace(product, "PRODUCT")

        assert normalized(first, "alpha") == normalized(second, "beta")


def test_workspace_definition_is_unchanged(tmp_path: Path) -> None:
    """Services never change a workspace container's definition or digest."""
    settings = ContainerSettings(
        image="example.invalid/hub-test:1",
        user="vscode",
        capabilities=(Capability.SYS_PTRACE,),
        prepare=(("sh", "prepare.sh"),),
        start=(("sh", "start.sh"),),
    )
    layout_root = Path("/layout")
    assert (
        definition_digest(layout_root, "finecode", "main", settings)
        == "9b93156ff748fa8d647d97581288b643242526b574b9cd9b4b0f9d7df02cda59"
    )
    gen = generate(
        _paths(tmp_path, tmp_path),
        layout_root=layout_root,
        product="finecode",
        workspace="main",
        settings=settings,
        hidden=(),
    )
    assert (
        gen.digest == "9b93156ff748fa8d647d97581288b643242526b574b9cd9b4b0f9d7df02cda59"
    )
    assert set(gen.compose["services"]) == {"workspace"}


def _all_strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        out: list[str] = []
        for key, item in value.items():
            out += _all_strings(key)
            out += _all_strings(item)
        return out
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            out += _all_strings(item)
        return out
    return []


def test_otel_definition_mounts_only_the_copy_read_only(tmp_path: Path) -> None:
    """Otel mounts exactly one host path: the telemetry copy, read-only."""
    mod = templates()
    template = next(t for t in mod.KNOWN_SERVICES if t.service is mod.KnownService.OTEL)
    paths = _paths(tmp_path, tmp_path)
    gen = mod.service_definition(paths, "p1", template)
    service = gen.compose["services"]["hub-otel-lgtm"]
    assert service["image"] == "grafana/otel-lgtm:0.28.0"
    assert service["restart"] == "no"
    assert service["labels"] == {
        "dev.finecode.hub.service-product": "p1",
        "dev.finecode.hub.service": "otel",
        "dev.finecode.hub.service-template": "1",
    }
    assert service["environment"] == {
        "GF_AUTH_ANONYMOUS_ENABLED": "true",
        "GF_AUTH_ANONYMOUS_ORG_ROLE": "Admin",
        "GF_AUTH_DISABLE_LOGIN_FORM": "true",
        "ENABLE_LOGS_OTELCOL": "true",
        "ENABLE_LOGS_LOKI": "true",
    }
    volumes = service["volumes"]
    binds = [v for v in volumes if v["type"] == "bind"]
    assert len(binds) == 1
    bind = binds[0]
    assert bind["source"] == str(paths.telemetry_dir("p1"))
    assert bind["target"] == "/hub-telemetry"
    assert bind["read_only"] is True
    assert bind["bind"] == {"create_host_path": False}
    named = [v for v in volumes if v["type"] == "volume"]
    assert {(v["source"], v["target"]) for v in named} == {
        ("data", "/data"),
        ("otelcol", "/var/lib/otelcol/file_storage"),
    }
    assert set(service["networks"]) == {mod.services_network("p1")}
    assert gen.compose["volumes"] == {"data": {}, "otelcol": {}}
    repo_root = Path(__file__).resolve().parents[3]
    for text in _all_strings(gen.compose):
        assert not text.startswith(str(tmp_path)), text
        assert not text.startswith(str(repo_root)), text
        assert "/workspace" not in text, text


def test_otel_and_jaeger_publish_only_their_ui_on_loopback(tmp_path: Path) -> None:
    """Grafana and the Jaeger UI publish on loopback at unchosen ports."""
    mod = templates()
    jaeger = next(t for t in mod.KNOWN_SERVICES if t.service is mod.KnownService.JAEGER)
    otel = next(t for t in mod.KNOWN_SERVICES if t.service is mod.KnownService.OTEL)
    assert [t.service for t in mod.KNOWN_SERVICES] == [
        mod.KnownService.FALKORDB,
        mod.KnownService.JAEGER,
        mod.KnownService.OTEL,
    ]
    paths = _paths(tmp_path, tmp_path)
    jaeger_gen = mod.service_definition(paths, "p1", jaeger)
    jaeger_service = jaeger_gen.compose["services"]["hub-jaeger"]
    assert jaeger_service["image"] == "cr.jaegertracing.io/jaegertracing/jaeger:2.18.0"
    assert jaeger_service["restart"] == "no"
    assert jaeger_service["labels"]["dev.finecode.hub.service-template"] == "1"
    assert "volumes" not in jaeger_service
    assert jaeger_service["ports"] == [
        {"target": 16686, "host_ip": "127.0.0.1", "protocol": "tcp"}
    ]
    assert set(jaeger_service["networks"]) == {mod.services_network("p1")}
    otel_gen = mod.service_definition(paths, "p1", otel)
    otel_service = otel_gen.compose["services"]["hub-otel-lgtm"]
    assert otel_service["ports"] == [
        {"target": 3000, "host_ip": "127.0.0.1", "protocol": "tcp"}
    ]
    assert set(mod.OTEL_STACK) == {mod.KnownService.JAEGER, mod.KnownService.OTEL}


def test_collector_constant_reads_the_mount_and_exports_to_hub_jaeger() -> None:
    """The collector reads the mounted copy and exports traces to Jaeger."""
    lines = COLLECTOR_CONFIG.splitlines()
    assert any(line.strip() == "- /hub-telemetry/**/*.jsonl" for line in lines)
    assert any(line.strip() == "include_file_path: true" for line in lines)
    assert any(line.strip() == "endpoint: hub-jaeger:4317" for line in lines)
    assert "/workspace" not in COLLECTOR_CONFIG


def test_falkordb_definition_is_unchanged(tmp_path: Path) -> None:
    """FalkorDB's generated definition is byte-identical to Part 4s's."""
    mod = templates()
    template = mod.KNOWN_SERVICES[0]
    gen = mod.service_definition(_paths(tmp_path, tmp_path), "p1", template)
    network = mod.services_network("p1")
    assert gen.compose == {
        "services": {
            "hub-falkordb": {
                "image": "falkordb/falkordb:v4.18.4-alpine",
                "restart": "no",
                "labels": {
                    "dev.finecode.hub.service-product": "p1",
                    "dev.finecode.hub.service": "falkordb",
                },
                "networks": {network: {}},
                "volumes": [{"type": "volume", "source": "data", "target": "/data"}],
            }
        },
        "networks": {network: {"name": network, "external": True}},
        "volumes": {"data": {}},
    }
