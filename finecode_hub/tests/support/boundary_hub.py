"""Shared harness for boundary operation tests (Tasks 4.11-4.16)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import typing
from pathlib import Path, PurePosixPath

from finecode_hub.boundaries import ops as _boundary_ops
from finecode_hub.boundaries.definition import definition_digest as _definition_digest
from finecode_hub.boundaries.engine import ContainerInfo, MountInfo, MountKind
from finecode_hub.boundaries.ops import boundary_specs
from finecode_hub.boundaries.records import (
    ContainerRecord,
    PrepareState,
    WorkspaceRecord,
    write_workspace_record,
)
from finecode_hub.engine import Engine, OperationCatalogue
from finecode_hub.gitsafe.urls import parse_remote_url
from finecode_hub.model import CallRequest, Started
from finecode_hub.paths import HubPaths, InstallIdentity, ensure_state_dir
from finecode_hub.products.definition import (
    Capability,
    ContainerSettings,
    ProductDefinition,
    RepositoryDef,
)
from finecode_hub.products.records import (
    ProductData,
    Source,
    SourceKind,
    write_product_data,
)
from finecode_hub.records import RecordLoaded, read_record
from tests.support.fake_engine import FakeEngine
from tests.support.workspaces import make_workspace

OWN_ID = "0" * 16
PRODUCT = "finecode"


def make_paths(tmp_path: Path) -> HubPaths:
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id=OWN_ID, prefix=tmp_path),
    )
    ensure_state_dir(paths)
    return paths


def make_layout(tmp_path: Path) -> Path:
    layout_root = tmp_path / "layout"
    (layout_root / ".shared").mkdir(parents=True, exist_ok=True)
    return layout_root


def container_settings(**overrides: typing.Any) -> ContainerSettings:
    values: dict[str, typing.Any] = {
        "image": "example.invalid/hub-test:1",
        "user": "vscode",
        "capabilities": (Capability.SYS_PTRACE,),
        "prepare": (("sh", "prepare.sh"),),
        "start": (("sh", "start.sh"),),
    }
    values.update(overrides)
    return ContainerSettings(**values)


def register_product(
    paths: HubPaths,
    layout_root: Path,
    *,
    product: str = PRODUCT,
    settings: ContainerSettings | None = None,
    digest: str = "d" * 64,
) -> ProductData:
    if settings is None:
        settings = container_settings()
    definition = ProductDefinition(
        format=1,
        repositories=(
            RepositoryDef(
                path=PurePosixPath("."),
                url=parse_remote_url("git@example.com:a/b.git"),
                optional=False,
            ),
        ),
        personal_files=(),
        templates=(),
        setup=(),
        unknown_keys=(),
        container=settings,
    )
    data = ProductData(
        format=1,
        product=product,
        layout_root=layout_root,
        source=Source(kind=SourceKind.HOST_FILE, url=None, path="/p.toml", ref=None),
        commit="c" * 40,
        definition_digest=digest,
        definition=definition,
        credentials=(),
        templates_host_dir=None,
        stores=(),
        registered_at="2026-12-17T00:00:00+00:00",
        updated_at="2026-12-17T00:00:00+00:00",
    )
    write_product_data(paths, product, data)
    paths.shared_dir.mkdir(parents=True, exist_ok=True)
    registry: dict[str, typing.Any] = {"format": 1, "installs": {}, "products": {}}
    if paths.registry_path.exists():
        loaded = read_record(paths.registry_path)
        if isinstance(loaded, RecordLoaded):
            registry = dict(loaded.data)
    installs = dict(registry.get("installs", {}))
    installs[OWN_ID] = {
        "prefix": "/own",
        "command": "/own/bin/finecode-hub",
        "socket": "/own/sock",
        "release": "0.1.0",
    }
    products = dict(registry.get("products", {}))
    products[product] = {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}
    payload = {"format": 1, "installs": installs, "products": products}
    _ = paths.registry_path.write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )
    if not paths.operations_path.exists():
        _ = paths.operations_path.write_text(
            json.dumps({"format": 1, "entries": [], "outcomes": {}}), encoding="utf-8"
        )
    return data


def attach_container(
    paths: HubPaths,
    layout_root: Path,
    workspace: str,
    *,
    container_id: str | None = "cid-1",
    prepare: PrepareState = PrepareState.COMPLETED,
    product: str = PRODUCT,
    project: str = "fch-proj",
    definition_digest: str | None = None,
    hidden: tuple[Path, ...] = (),
    product_digest: str = "d" * 64,
) -> WorkspaceRecord:
    base = make_workspace(paths, layout_root, product, workspace)
    if container_id is None:
        return base
    if definition_digest is None:
        definition_digest = _definition_digest(
            layout_root, product, workspace, container_settings()
        )
    container = ContainerRecord(
        project=project,
        container_id=container_id,
        definition_digest=definition_digest,
        hidden=hidden,
        image="example.invalid/hub-test:1",
        image_id="sha256:img",
        repo_digest="example.invalid/hub-test@sha256:img",
        prepare=prepare,
        product_definition_digest=product_digest,
        created_at="2026-12-17T00:00:00+00:00",
        prepared_at="2026-12-17T00:01:00+00:00",
    )
    record = dataclasses.replace(base, container=container)
    write_workspace_record(paths, record)
    return record


def layout_mounts(
    layout_root: Path, hidden: tuple[Path, ...] = ()
) -> tuple[MountInfo, ...]:
    mounts = [MountInfo(MountKind.BIND, str(layout_root), str(layout_root))]
    mounts.extend(MountInfo(MountKind.TMPFS, None, str(h)) for h in hidden)
    mounts.append(MountInfo(MountKind.BIND, "/endpoint", "/run/finecode-hub"))
    return tuple(mounts)


def make_container(
    container_id: str,
    status: typing.Any,
    *,
    mounts: tuple[MountInfo, ...] = (),
    project: str | None = "fch-proj",
) -> ContainerInfo:
    return ContainerInfo(
        id=container_id,
        name=f"name-{container_id}",
        status=status,
        project=project,
        mounts=mounts,
        image_id="sha256:img",
    )


def engine_with_specs(paths: HubPaths, fake: FakeEngine) -> Engine:
    _ = _boundary_ops.start_spec
    _ = _boundary_ops.recreate_spec
    return Engine(
        paths=paths,
        catalogue=OperationCatalogue(boundary_specs(paths, fake)),
        release="0.1.0",
    )


def outcomes(paths: HubPaths) -> typing.Any:
    loaded = read_record(paths.operations_path)
    assert isinstance(loaded, RecordLoaded)
    return loaded.data.get("outcomes") or {}


def entries(paths: HubPaths) -> typing.Any:
    loaded = read_record(paths.operations_path)
    assert isinstance(loaded, RecordLoaded)
    return loaded.data.get("entries") or []


async def wait_for_outcome(paths: HubPaths, key: str) -> typing.Any:
    for _ in range(300):
        found = outcomes(paths).get(key)
        if found is not None:
            return found
        await asyncio.sleep(0.01)
    raise AssertionError(f"no outcome for {key}")


async def call_operation(
    engine: Engine,
    paths: HubPaths,
    operation: str,
    workspace: str,
    params: dict[str, typing.Any] | None = None,
) -> typing.Any:
    request = CallRequest(
        operation=operation,
        target={"product": PRODUCT, "workspace": workspace},
        params=params or {},
        subscribe=False,
    )
    started = await engine.call(request, subscriber=None)
    assert isinstance(started, Started)
    return await wait_for_outcome(paths, f"{PRODUCT}/{workspace}")
