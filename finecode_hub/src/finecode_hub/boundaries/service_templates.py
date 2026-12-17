"""Pure generation of product-service and forwarder compose definitions."""

from __future__ import annotations

import enum
import hashlib
from dataclasses import dataclass
from typing import Final, Literal, NotRequired, TypedDict

from finecode_hub.paths import HubPaths

from .engine import ComposeProject
from .forwarder_program import FORWARDER_SOURCE

SERVICE_PRODUCT_LABEL: Final = "dev.finecode.hub.service-product"
SERVICE_LABEL: Final = "dev.finecode.hub.service"
FORWARDER_PRODUCT_LABEL: Final = "dev.finecode.hub.forwarder-product"
FORWARDER_WORKSPACE_LABEL: Final = "dev.finecode.hub.forwarder-workspace"
FORWARDER_TEMPLATE_LABEL: Final = "dev.finecode.hub.forwarder-template"
FORWARDER_TEMPLATE_VERSION: Final = 1
FALKORDB_IMAGE: Final = "falkordb/falkordb:v4.18.4-alpine"
FORWARDER_IMAGE: Final = "python:3.14-alpine"


class KnownService(enum.StrEnum):
    FALKORDB = "falkordb"


@dataclass(frozen=True)
class ServiceTemplate:
    service: KnownService
    compose_key: str
    image: str
    port: int


KNOWN_SERVICES: Final[tuple[ServiceTemplate, ...]] = (
    ServiceTemplate(
        service=KnownService.FALKORDB,
        compose_key="hub-falkordb",
        image=FALKORDB_IMAGE,
        port=6379,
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


class EmptyVolumeJson(TypedDict):
    pass


class ServiceComposeServiceJson(TypedDict):
    image: str
    restart: Literal["no"]
    labels: dict[str, str]
    networks: dict[str, NetworkAttachJson]
    command: NotRequired[list[str]]
    volumes: NotRequired[list[NamedVolumeJson]]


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
    service: ServiceComposeServiceJson = {
        "image": template.image,
        "restart": "no",
        "labels": {
            SERVICE_PRODUCT_LABEL: product,
            SERVICE_LABEL: template.service.value,
        },
        "networks": {network: {}},
        "volumes": [{"type": "volume", "source": "data", "target": "/data"}],
    }
    compose: ServiceComposeFileJson = {
        "services": {template.compose_key: service},
        "networks": {network: {"name": network, "external": True}},
        "volumes": {"data": {}},
    }
    return GeneratedService(
        project=ComposeProject(
            name=project, file=directory / "compose.json", directory=directory
        ),
        compose=compose,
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
            workspace_network: {"aliases": ["falkordb"]},
            network: {},
        },
        "command": ["python", "-c", FORWARDER_SOURCE, "6379=hub-falkordb:6379"],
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
