"""A workspace start follows the product's otel setting."""

from __future__ import annotations

import dataclasses
import json
import typing
from pathlib import Path

from finecode_hub.boundaries.definition import definition_digest
from finecode_hub.boundaries.otel_template import OTEL_IMAGE
from finecode_hub.boundaries.service_templates import SERVICE_LABEL, service_project
from finecode_hub.boundaries.services import ProductServices
from finecode_hub.paths import HubPaths
from finecode_hub.products.records import write_product_data
from tests.support.boundary_hub import (
    call_operation,
    container_settings,
    engine_with_specs,
    make_layout,
    make_paths,
    register_product,
)
from tests.support.fake_engine import FakeEngine
from tests.support.workspaces import make_workspace


def _setup(tmp_path: Path, *, otel_on: bool) -> tuple[HubPaths, Path, FakeEngine]:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    if otel_on:
        data = json.loads(paths.registry_path.read_text(encoding="utf-8"))
        data["products"]["finecode"]["otel_on"] = True
        _ = paths.registry_path.write_text(json.dumps(data), encoding="utf-8")
    _ = make_workspace(paths, layout_root, "finecode", "main")
    return paths, layout_root, FakeEngine(paths)


def _call_index(
    fake: FakeEngine, predicate: typing.Callable[[tuple[object, ...]], bool]
) -> int:
    for index, call in enumerate(fake.calls):
        if predicate(call):
            return index
    raise AssertionError(f"call not found in {fake.calls!r}")


async def test_off_start_ensures_falkordb_only(tmp_path: Path) -> None:
    """With otel off, a workspace start ensures FalkorDB and no otel container."""
    paths, _layout, fake = _setup(tmp_path, otel_on=False)
    services = ProductServices(paths, fake)
    assert services.otel_on("finecode") is False
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "done", outcome
    result = outcome["result"]
    assert [s["service"] for s in result["services"]] == ["falkordb"]
    otel_projects = {
        service_project("finecode", "otel"),
        service_project("finecode", "jaeger"),
    }
    assert not any(
        len(c) > 1 and c[0] == "create" and c[1] in otel_projects for c in fake.calls
    )
    assert not any(
        any(label == (SERVICE_LABEL, name) for label in container.hub_labels)
        for container in fake.containers.values()
        for name in ("otel", "jaeger")
    )


async def test_on_start_ensures_falkordb_jaeger_otel_before_start_commands(
    tmp_path: Path,
) -> None:
    """With otel on, the whole stack starts before the workspace start commands."""
    paths, _layout, fake = _setup(tmp_path, otel_on=True)
    services = ProductServices(paths, fake)
    assert services.otel_on("finecode") is True
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "done", outcome
    result = outcome["result"]
    assert [s["service"] for s in result["services"]] == [
        "falkordb",
        "jaeger",
        "otel",
    ]
    assert [s["outcome"] for s in result["services"]] == ["started"] * 3
    start_exec = _call_index(
        fake,
        lambda c: len(c) > 2 and c[0] == "exec" and c[2] == ("sh", "start.sh"),
    )
    for report in result["services"]:
        service_start = _call_index(
            fake,
            lambda c, cid=report["container"]: (
                len(c) > 1 and c[0] == "start" and c[1] == cid
            ),
        )
        assert service_start < start_exec

    again = await call_operation(engine, paths, "start", "main")
    assert again["status"] == "done", again
    assert [s["outcome"] for s in again["result"]["services"]] == [
        "already-running"
    ] * 3


async def test_workspace_files_never_turn_otel_on(tmp_path: Path) -> None:
    """Definition, source and personal-layer otel keys never turn otel on."""
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    data = register_product(paths, layout_root)
    definition = dataclasses.replace(data.definition, unknown_keys=("otel",))
    write_product_data(
        paths, "finecode", dataclasses.replace(data, definition=definition)
    )
    record = make_workspace(paths, layout_root, "finecode", "main")
    _ = (record.wrapper / "source" / ".env").write_text(
        "COMPOSE_PROFILES=otel\n", encoding="utf-8"
    )
    _ = (record.wrapper / "home" / "personal.toml").write_text(
        "otel = true\n", encoding="utf-8"
    )
    fake = FakeEngine(paths)
    assert ProductServices(paths, fake).otel_on("finecode") is False
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "done", outcome
    assert [s["service"] for s in outcome["result"]["services"]] == ["falkordb"]


def test_workspace_digest_is_unchanged_by_the_setting(tmp_path: Path) -> None:
    """The setting is not part of a workspace's definition digest."""
    _paths, _layout, _fake = _setup(tmp_path, otel_on=True)
    digest = definition_digest(
        Path("/layout"), "finecode", "main", container_settings()
    )
    assert digest == "9b93156ff748fa8d647d97581288b643242526b574b9cd9b4b0f9d7df02cda59"


async def test_failing_otel_pull_fails_only_otel_and_the_next_start_retries(
    tmp_path: Path,
) -> None:
    """A failing otel pull leaves the workspace start done and otel named."""
    paths, _layout, fake = _setup(tmp_path, otel_on=True)
    assert ProductServices(paths, fake).otel_on("finecode") is True
    fake.pull_failures.add(OTEL_IMAGE)
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "done", outcome
    by_service = {s["service"]: s for s in outcome["result"]["services"]}
    assert by_service["otel"]["outcome"] == "failed"
    assert by_service["falkordb"]["outcome"] == "started"
    assert ProductServices(paths, fake).otel_on("finecode") is True

    fake.pull_failures.discard(OTEL_IMAGE)
    retried = await call_operation(engine, paths, "start", "main")
    assert retried["status"] == "done", retried
    by_service = {s["service"]: s for s in retried["result"]["services"]}
    assert by_service["otel"]["outcome"] == "started"
    assert len(fake.copies) == 2
