"""Unregister refused while a Hub-started boundary runs (Task 4.15)."""

from __future__ import annotations

import asyncio
import typing
from pathlib import Path

from finecode_hub.boundaries.engine import ContainerStatus
from finecode_hub.engine import Engine, OperationCatalogue
from finecode_hub.model import CallRequest, Started
from finecode_hub.paths import HubPaths
from finecode_hub.products.ops import unregister_product_spec
from finecode_hub.products.records import read_product_data
from finecode_hub.records import RecordLoaded, read_record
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


async def _unregister(paths: HubPaths, fake: FakeEngine) -> typing.Any:
    engine = Engine(
        paths=paths,
        catalogue=OperationCatalogue([unregister_product_spec(paths, fake)]),
        release="0.1.0",
    )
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


def _setup(tmp_path: Path) -> tuple[HubPaths, Path]:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    return paths, layout_root


async def test_unregister_refused_while_a_boundary_runs_naming_each(
    tmp_path: Path,
) -> None:
    paths, layout_root = _setup(tmp_path)
    _ = attach_container(
        paths, layout_root, "main", container_id="cid-1", project="fch-main"
    )
    _ = attach_container(
        paths, layout_root, "other", container_id="cid-2", project="fch-other"
    )
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.RUNNING,
            mounts=layout_mounts(layout_root),
            project="fch-main",
        )
    )
    _ = fake.add_container(
        make_container(
            "cid-2",
            ContainerStatus.RUNNING,
            mounts=layout_mounts(layout_root),
            project="fch-other",
        )
    )
    outcome = await _unregister(paths, fake)
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "boundary-not-stopped"
    assert set(outcome["concerns"].get("workspaces") or []) == {"main", "other"}
    # Product record and registry unchanged.
    assert read_product_data(paths, "finecode") is not None


async def test_unregister_refused_when_the_engine_does_not_answer(
    tmp_path: Path,
) -> None:
    paths, layout_root = _setup(tmp_path)
    _ = attach_container(paths, layout_root, "main", container_id="cid-1")
    fake = FakeEngine(paths)
    fake.unavailable_on.add("list_containers")
    outcome = await _unregister(paths, fake)
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "engine-unobservable"


async def test_unregister_with_stopped_boundaries_proceeds(tmp_path: Path) -> None:
    paths, layout_root = _setup(tmp_path)
    _ = attach_container(paths, layout_root, "main", container_id="cid-1")
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root),
            project="fch-proj",
        )
    )
    outcome = await _unregister(paths, fake)
    assert outcome["status"] == "done", outcome
    assert read_product_data(paths, "finecode") is None
