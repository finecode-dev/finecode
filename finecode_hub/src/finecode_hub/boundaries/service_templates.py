"""Pure generation of product-service and forwarder compose definitions."""

from __future__ import annotations

import enum
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final, Literal, NotRequired, TypedDict

from finecode_hub.paths import HubPaths

from .engine import ComposeProject
from .forwarder_program import FORWARDER_SOURCE
from .otel_template import (
    COLLECTOR_CONFIG,
    COLLECTOR_TARGET,
    DATASOURCES_TARGET,
    GRAFANA_DATASOURCES,
    JAEGER_IMAGE,
    JAEGER_TEMPLATE_VERSION,
    OTEL_ENVIRONMENT,
    OTEL_IMAGE,
    OTEL_TEMPLATE_VERSION,
    TELEMETRY_MOUNT,
)

SERVICE_PRODUCT_LABEL: Final = "dev.finecode.hub.service-product"
SERVICE_LABEL: Final = "dev.finecode.hub.service"
FORWARDER_PRODUCT_LABEL: Final = "dev.finecode.hub.forwarder-product"
FORWARDER_WORKSPACE_LABEL: Final = "dev.finecode.hub.forwarder-workspace"
FORWARDER_TEMPLATE_LABEL: Final = "dev.finecode.hub.forwarder-template"
SERVICE_TEMPLATE_LABEL: Final = "dev.finecode.hub.service-template"
FORWARDER_TEMPLATE_VERSION: Final = 2
FALKORDB_IMAGE: Final = "falkordb/falkordb:v4.18.4-alpine"
FORWARDER_IMAGE: Final = "python:3.14-alpine"


class KnownService(enum.StrEnum):
    FALKORDB = "falkordb"
    JAEGER = "jaeger"
    OTEL = "otel"


@dataclass(frozen=True)
class ServiceTemplate:
    service: KnownService
    compose_key: str
    image: str
    port: int
    template_version: int | None = None
    published_port: int | None = None
    environment: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType[str, str]({})
    )
    telemetry_mount: bool = False
    volumes: tuple[tuple[str, str], ...] = (("data", "/data"),)
    config_files: tuple[tuple[str, str], ...] = ()


OTEL_STACK: Final = frozenset({KnownService.JAEGER, KnownService.OTEL})

KNOWN_SERVICES: Final[tuple[ServiceTemplate, ...]] = (
    ServiceTemplate(
        service=KnownService.FALKORDB,
        compose_key="hub-falkordb",
        image=FALKORDB_IMAGE,
        port=6379,
    ),
    ServiceTemplate(
        service=KnownService.JAEGER,
        compose_key="hub-jaeger",
        image=JAEGER_IMAGE,
        port=16686,
        template_version=JAEGER_TEMPLATE_VERSION,
        published_port=16686,
        volumes=(),
    ),
    ServiceTemplate(
        service=KnownService.OTEL,
        compose_key="hub-otel-lgtm",
        image=OTEL_IMAGE,
        port=4317,
        template_version=OTEL_TEMPLATE_VERSION,
        published_port=3000,
        environment=OTEL_ENVIRONMENT,
        telemetry_mount=True,
        volumes=(("data", "/data"), ("otelcol", "/var/lib/otelcol/file_storage")),
        config_files=(
            ("COLLECTOR_CONFIG", COLLECTOR_TARGET),
            ("GRAFANA_DATASOURCES", DATASOURCES_TARGET),
        ),
    ),
)


class NetworkAttachJson(TypedDict):
    aliases: NotRequired[list[str]]


class ExternalNetworkJson(TypedDict):
    name: str
    external: Literal[True]


class NamedVolumeJson(TypedDict):
    type: Literal["volume"]
    source: str
    target: str


class BindOptionsJson(TypedDict):
    create_host_path: Literal[False]


class BindVolumeJson(TypedDict):
    type: Literal["bind"]
    source: str
    target: str
    read_only: Literal[True]
    bind: BindOptionsJson


class PortJson(TypedDict):
    target: int
    host_ip: Literal["127.0.0.1"]
    protocol: Literal["tcp"]


class EmptyVolumeJson(TypedDict):
    pass


class ServiceComposeServiceJson(TypedDict):
    image: str
    restart: Literal["no"]
    labels: dict[str, str]
    networks: dict[str, NetworkAttachJson]
    command: NotRequired[list[str]]
    volumes: NotRequired[list[NamedVolumeJson | BindVolumeJson]]
    ports: NotRequired[list[PortJson]]
    environment: NotRequired[dict[str, str]]


class ServiceComposeFileJson(TypedDict):
    services: dict[str, ServiceComposeServiceJson]
    networks: dict[str, ExternalNetworkJson]
    volumes: NotRequired[dict[str, EmptyVolumeJson]]


@dataclass(frozen=True)
class GeneratedService:
    project: ComposeProject
    compose: ServiceComposeFileJson


def services_network(product: str) -> str:
    digest = hashlib.sha256(product.encode()).hexdigest()[:20]
    return f"fchs-{digest}"


def service_project(product: str, service: str) -> str:
    digest = hashlib.sha256(product.encode()).hexdigest()[:20]
    return f"fchs-{digest}-{service}"


def forwarder_project(workspace_project: str) -> str:
    return f"{workspace_project}-fwd"


def service_definition(
    paths: HubPaths, product: str, template: ServiceTemplate
) -> GeneratedService:
    project = service_project(product, template.service.value)
    directory = paths.boundaries_dir / project
    network = services_network(product)
    labels = {
        SERVICE_PRODUCT_LABEL: product,
        SERVICE_LABEL: template.service.value,
    }
    if template.template_version is not None:
        labels[SERVICE_TEMPLATE_LABEL] = str(template.template_version)
    service: ServiceComposeServiceJson = {
        "image": template.image,
        "restart": "no",
        "labels": labels,
        "networks": {network: {}},
    }
    volumes: list[NamedVolumeJson | BindVolumeJson] = []
    if template.telemetry_mount:
        volumes.append(
            {
                "type": "bind",
                "source": str(paths.telemetry_dir(product)),
                "target": TELEMETRY_MOUNT,
                "read_only": True,
                "bind": {"create_host_path": False},
            }
        )
    for key, target in template.volumes:
        volumes.append({"type": "volume", "source": key, "target": target})
    if volumes:
        service["volumes"] = volumes
    if template.published_port is not None:
        service["ports"] = [
            {
                "target": template.published_port,
                "host_ip": "127.0.0.1",
                "protocol": "tcp",
            }
        ]
    if template.environment:
        service["environment"] = dict(template.environment)
    compose: ServiceComposeFileJson = {
        "services": {template.compose_key: service},
        "networks": {network: {"name": network, "external": True}},
    }
    if template.volumes:
        compose["volumes"] = {key: {} for key, _target in template.volumes}
    return GeneratedService(
        project=ComposeProject(
            name=project, file=directory / "compose.json", directory=directory
        ),
        compose=compose,
    )


def service_volume_names(product: str, template: ServiceTemplate) -> tuple[str, ...]:
    project = service_project(product, template.service.value)
    return tuple(f"{project}_{key}" for key, _target in template.volumes)


_CONFIG_CONTENTS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "COLLECTOR_CONFIG": COLLECTOR_CONFIG,
        "GRAFANA_DATASOURCES": GRAFANA_DATASOURCES,
    }
)


def service_config_files(
    template: ServiceTemplate,
) -> tuple[tuple[str, str], ...]:
    """The (content, container path) pairs a service template copies in."""
    return tuple(
        (_CONFIG_CONTENTS[name], target) for name, target in template.config_files
    )


def forwarder_definition(
    paths: HubPaths, product: str, workspace: str, workspace_project: str
) -> GeneratedService:
    project = forwarder_project(workspace_project)
    directory = paths.boundaries_dir / project
    workspace_network = f"{workspace_project}_default"
    network = services_network(product)
    service: ServiceComposeServiceJson = {
        "image": FORWARDER_IMAGE,
        "restart": "no",
        "labels": {
            FORWARDER_PRODUCT_LABEL: product,
            FORWARDER_WORKSPACE_LABEL: workspace,
            FORWARDER_TEMPLATE_LABEL: str(FORWARDER_TEMPLATE_VERSION),
        },
        "networks": {
            workspace_network: {"aliases": ["falkordb", "otel-lgtm"]},
            network: {},
        },
        "command": [
            "python",
            "-c",
            FORWARDER_SOURCE,
            "6379=hub-falkordb:6379",
            "4317=hub-otel-lgtm:4317",
            "4318=hub-otel-lgtm:4318",
        ],
    }
    compose: ServiceComposeFileJson = {
        "services": {"forwarder": service},
        "networks": {
            workspace_network: {"name": workspace_network, "external": True},
            network: {"name": network, "external": True},
        },
    }
    return GeneratedService(
        project=ComposeProject(
            name=project, file=directory / "compose.json", directory=directory
        ),
        compose=compose,
    )
