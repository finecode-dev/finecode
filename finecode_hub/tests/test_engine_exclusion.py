"""Engine exclusion and interruption rules (Task 1.8, part 1)."""

from __future__ import annotations

import asyncio
import json
import os
import typing
from pathlib import Path

import psutil  # type: ignore[import-untyped]
from finecode_jsonrpc import JsonObject

from finecode_hub import model
from finecode_hub.api_types import OperationScope
from finecode_hub.engine import Engine, OperationCatalogue, OperationContext
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.model import CallRequest, Started
from finecode_hub.paths import HubPaths, InstallIdentity
from finecode_hub.records import RecordLoaded, read_record
from tests.support.ops import make_hanging, make_spec, run_ok

OWN_ID = "0" * 16
OTHER_ID = "f" * 16


def _paths_at(
    state_dir: Path, install_id: str = OWN_ID, prefix: Path | None = None
) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity(id=install_id, prefix=prefix or state_dir),
    )


def _write_registry(
    paths: HubPaths,
    installs: dict[str, typing.Any],
    products: dict[str, typing.Any],
) -> None:
    paths.shared_dir.mkdir(parents=True, exist_ok=True)
    _ = paths.registry_path.write_text(
        json.dumps(
            {"format": 1, "installs": installs, "products": products},
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def _write_operations(paths: HubPaths, entries: list[typing.Any]) -> None:
    paths.shared_dir.mkdir(parents=True, exist_ok=True)
    _ = paths.operations_path.write_text(
        json.dumps({"format": 1, "entries": entries, "outcomes": {}}, indent=2) + "\n",
        encoding="utf-8",
    )


def _entries(paths: HubPaths) -> typing.Any:
    loaded = read_record(paths.operations_path)
    assert isinstance(loaded, RecordLoaded)
    return loaded.data.get("entries")


def _outcomes(paths: HubPaths) -> typing.Any:
    loaded = read_record(paths.operations_path)
    assert isinstance(loaded, RecordLoaded)
    return loaded.data.get("outcomes")


def _call(
    operation: str, product: str | None = None, workspace: str | None = None
) -> CallRequest:
    return CallRequest(
        operation=operation,
        target={"product": product, "workspace": workspace},
        params={},
        subscribe=False,
    )


async def _wait_for(condition: typing.Callable[[], bool]) -> None:
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.01)
    assert condition(), "condition not met within 2 s"


def _install_record() -> dict[str, typing.Any]:
    return {
        "prefix": "/own",
        "command": "/own/bin/finecode-hub",
        "socket": "/own/sock",
        "release": "0.1.0",
    }


def _dead_entry(
    entry_id: str,
    operation: str,
    product: str,
    workspace: str | None,
    install: str,
    if_server_dies: str = "interrupted",
) -> dict[str, typing.Any]:
    return {
        "id": entry_id,
        "operation": operation,
        "scope": "workspace" if workspace is not None else "product",
        "product": product,
        "workspace": workspace,
        "install": install,
        "release": "0.1.0",
        "server_pid": 1,
        "server_started": 0.0,
        "started_at": "2026-01-01T00:00:00+00:00",
        "excludes_workspaces": False,
        "if_server_dies": if_server_dies,
        "status": "running",
        "interrupted_reason": None,
    }


async def test_second_operation_on_workspace_refused_not_queued(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OWN_ID: _install_record()},
        {"p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}},
    )
    _write_operations(paths, [])
    gate = asyncio.Event()
    second_runs: list[int] = []

    async def _second_run(
        _context: OperationContext, _params: JsonObject
    ) -> typing.Any:
        second_runs.append(1)
        result: dict[str, typing.Any] = {}
        return result

    catalogue = OperationCatalogue(
        [
            make_spec("long", OperationScope.WORKSPACE, run=make_hanging(gate)),
            make_spec("other", OperationScope.WORKSPACE, run=_second_run),
        ]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    first = await engine.call(_call("long", "p", "w"), subscriber=None)
    assert isinstance(first, Started)
    try:
        await engine.call(_call("other", "p", "w"), subscriber=None)
    except HubRefusal as exc:
        refusal = exc.to_wire()
    else:
        refusal = None
    assert refusal is not None
    assert refusal["reason"] == ReasonName.OPERATION_RUNNING.value
    assert refusal["concerns"].get("operation") == "long"
    assert refusal["concerns"].get("operationId") == first.operation_id
    gate.set()
    await _wait_for(lambda: _entries(paths) == [])
    assert second_runs == []


async def test_interrupted_entry_refuses_others_and_admits_clearing_op(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OWN_ID: _install_record()},
        {"p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}},
    )
    _write_operations(paths, [_dead_entry("e-old", "old", "p", "w", OWN_ID)])

    def _clear_old(state: model.OperationState) -> bool:
        return state.operation == "old" and state.status == "interrupted"

    catalogue = OperationCatalogue(
        [
            make_spec("new", OperationScope.WORKSPACE),
            make_spec("clear", OperationScope.WORKSPACE, may_clear=_clear_old),
        ]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    try:
        await engine.call(_call("new", "p", "w"), subscriber=None)
    except HubRefusal as exc:
        refusal = exc.to_wire()
    else:
        refusal = None
    assert refusal is not None
    assert refusal["reason"] == ReasonName.OPERATION_INTERRUPTED.value
    assert refusal["concerns"].get("operation") == "old"
    assert refusal["concerns"].get("operationId") == "e-old"

    started = await engine.call(_call("clear", "p", "w"), subscriber=None)
    assert isinstance(started, Started)
    await _wait_for(lambda: _entries(paths) == [])
    assert refusal["concerns"].get("operationId") != started.operation_id


async def test_product_and_workspace_operations_refuse_each_other(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OWN_ID: _install_record()},
        {"p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}},
    )
    _write_operations(paths, [])
    ws_gate = asyncio.Event()
    prod_gate = asyncio.Event()
    catalogue = OperationCatalogue(
        [
            make_spec("ws", OperationScope.WORKSPACE, run=make_hanging(ws_gate)),
            make_spec(
                "prod",
                OperationScope.PRODUCT,
                run=make_hanging(prod_gate),
                initial_workspace_exclusion=True,
            ),
        ]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    ws_started = await engine.call(_call("ws", "p", "w"), subscriber=None)
    assert isinstance(ws_started, Started)
    try:
        await engine.call(_call("prod", "p"), subscriber=None)
    except HubRefusal as exc:
        prod_refusal = exc.to_wire()
    else:
        prod_refusal = None
    assert prod_refusal is not None
    assert prod_refusal["reason"] == ReasonName.OPERATION_RUNNING.value
    assert prod_refusal["concerns"].get("operationId") == ws_started.operation_id
    ws_gate.set()
    await _wait_for(lambda: _entries(paths) == [])

    prod_started = await engine.call(_call("prod", "p"), subscriber=None)
    assert isinstance(prod_started, Started)
    try:
        await engine.call(_call("ws", "p", "w"), subscriber=None)
    except HubRefusal as exc:
        ws_refusal = exc.to_wire()
    else:
        ws_refusal = None
    assert ws_refusal is not None
    assert ws_refusal["reason"] == ReasonName.OPERATION_RUNNING.value
    assert ws_refusal["concerns"].get("operationId") == prod_started.operation_id
    prod_gate.set()
    await _wait_for(lambda: _entries(paths) == [])


async def test_widen_exclusion_refused_while_workspace_op_runs(
    tmp_path: Path,
) -> None:
    _ = OperationContext.widen_exclusion
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OWN_ID: _install_record()},
        {"p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}},
    )
    _write_operations(paths, [])
    prod_gate = asyncio.Event()
    ws_gate = asyncio.Event()

    async def _product_run(
        context: OperationContext, _params: JsonObject
    ) -> typing.Any:
        await prod_gate.wait()
        await context.widen_exclusion()
        result: dict[str, typing.Any] = {}
        return result

    catalogue = OperationCatalogue(
        [
            make_spec("prod", OperationScope.PRODUCT, run=_product_run),
            make_spec("ws", OperationScope.WORKSPACE, run=make_hanging(ws_gate)),
        ]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    prod_started = await engine.call(_call("prod", "p"), subscriber=None)
    assert isinstance(prod_started, Started)
    prod_id = prod_started.operation_id
    ws_started = await engine.call(_call("ws", "p", "w"), subscriber=None)
    assert isinstance(ws_started, Started)
    prod_gate.set()
    await _wait_for(
        lambda: not any(entry["id"] == prod_id for entry in _entries(paths))
    )
    loaded = read_record(paths.operations_path)
    assert isinstance(loaded, RecordLoaded)
    outcomes = typing.cast(typing.Any, loaded.data.get("outcomes"))
    assert outcomes["p"]["status"] == "failed"
    assert outcomes["p"]["reason"] == ReasonName.OPERATION_RUNNING.value
    assert outcomes["p"]["concerns"].get("operation") == "ws"
    engine.cancel(ws_started.operation_id)
    await _wait_for(
        lambda: _outcomes(paths).get("p/w", {}).get("status") == "interrupted"
    )
    assert _outcomes(paths)["p/w"]["reason"] == "operation-cancelled"


async def test_foreign_entry_is_excluding_and_kept(tmp_path: Path) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OWN_ID: _install_record()},
        {
            "p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"},
            "p2": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"},
        },
    )
    foreign: dict[str, typing.Any] = {
        "id": "foreign-1",
        "operation": "fleet-op",
        "scope": "fleet",
        "product": "p",
        "if_server_dies": "keep",
        "status": "running",
        "server_pid": os.getpid(),
        "server_started": psutil.Process().create_time(),
    }
    _write_operations(paths, [foreign])
    catalogue = OperationCatalogue(
        [
            make_spec("ws", OperationScope.WORKSPACE),
            make_spec("prod", OperationScope.PRODUCT),
        ]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    try:
        await engine.call(_call("ws", "p", "w"), subscriber=None)
    except HubRefusal as exc:
        ws_refusal = exc.to_wire()
    else:
        ws_refusal = None
    assert ws_refusal is not None
    assert ws_refusal["reason"] == ReasonName.OPERATION_RUNNING.value
    try:
        await engine.call(_call("prod", "p"), subscriber=None)
    except HubRefusal as exc:
        prod_refusal = exc.to_wire()
    else:
        prod_refusal = None
    assert prod_refusal is not None
    assert prod_refusal["reason"] == ReasonName.OPERATION_RUNNING.value

    other = await engine.call(_call("ws", "p2", "w9"), subscriber=None)
    assert isinstance(other, Started)
    await _wait_for(
        lambda: [entry for entry in _entries(paths) if entry["id"] != "foreign-1"] == []
    )
    reloaded = read_record(paths.operations_path)
    assert isinstance(reloaded, RecordLoaded)
    entries: typing.Any = reloaded.data.get("entries")
    by_id = {entry["id"]: entry for entry in entries}
    assert by_id.get("foreign-1") == foreign


async def test_ownership_style_op_sees_other_installs_running_entry(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    _write_registry(
        _paths_at(state_dir, install_id="a" * 16),
        {
            "a" * 16: {
                "prefix": "/a",
                "command": "/a/bin/finecode-hub",
                "socket": "/a/sock",
                "release": "0.1.0",
            }
        },
        {"p": {"owner": "a" * 16, "supported_hub_versions": ">=0.1"}},
    )
    gate = asyncio.Event()
    catalogue_a = OperationCatalogue(
        [make_spec("ws", OperationScope.WORKSPACE, run=make_hanging(gate))]
    )
    engine_a = Engine(
        paths=_paths_at(state_dir, install_id="a" * 16),
        catalogue=catalogue_a,
        release="0.1.0",
    )
    started = await engine_a.call(_call("ws", "p", "w"), subscriber=None)
    assert isinstance(started, Started)

    catalogue_b = OperationCatalogue(
        [
            make_spec(
                "confirm",
                OperationScope.PRODUCT,
                exempt_from_ownership=True,
                run=run_ok,
            )
        ]
    )
    engine_b = Engine(
        paths=_paths_at(state_dir, install_id="b" * 16),
        catalogue=catalogue_b,
        release="0.2.0",
    )
    try:
        await engine_b.call(_call("confirm", "p"), subscriber=None)
    except HubRefusal as exc:
        refusal = exc.to_wire()
    else:
        refusal = None
    assert refusal is not None
    assert refusal["reason"] == ReasonName.OPERATION_RUNNING.value
    assert refusal["concerns"].get("operation") == "ws"
    assert refusal["concerns"].get("operationId") == started.operation_id
    gate.set()
    await _wait_for(lambda: _entries(_paths_at(state_dir, install_id="a" * 16)) == [])


async def test_malformed_known_entry_is_foreign(tmp_path: Path) -> None:
    """A wrong-typed known entry is kept verbatim, not dropped as gone (X2)."""
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OWN_ID: _install_record()},
        {"p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}},
    )
    malformed: dict[str, typing.Any] = {
        "id": "e-malformed",
        "operation": "old",
        "scope": "workspace",
        "product": "p",
        "workspace": "w1",
        "install": OWN_ID,
        "release": "0.1.0",
        "server_pid": "x",
        "server_started": 0.0,
        "started_at": "2026-01-01T00:00:00+00:00",
        "excludes_workspaces": False,
        "if_server_dies": "discarded",
        "status": "running",
        "interrupted_reason": None,
    }
    _write_operations(paths, [malformed])
    catalogue = OperationCatalogue(
        [make_spec("ok", OperationScope.WORKSPACE, run=run_ok)]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    result = await engine.call(_call("ok", "p", "w2"), subscriber=None)
    assert isinstance(result, Started)
    await _wait_for(lambda: _outcomes(paths) != {})
    entries = _entries(paths)
    assert any(entry == malformed for entry in entries)
