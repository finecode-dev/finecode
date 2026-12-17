"""Engine repeat information and left-interrupted endings (Task 4.9)."""

from __future__ import annotations

import asyncio
import json
import typing
from pathlib import Path

import pytest
from finecode_jsonrpc import JsonObject

from finecode_hub import model
from finecode_hub.api_types import OperationScope
from finecode_hub.engine import Engine, OperationCatalogue, OperationContext
from finecode_hub.errors import HubRefusal, OperationLeftInterrupted, ReasonName
from finecode_hub.model import CallRequest, Started
from finecode_hub.paths import HubPaths, InstallIdentity
from finecode_hub.records import RecordLoaded, read_record
from tests.support.ops import make_hanging, make_spec

OWN_ID = "0" * 16


def _paths_at(state_dir: Path) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity(id=OWN_ID, prefix=state_dir),
    )


def _write_registry(paths: HubPaths) -> None:
    paths.shared_dir.mkdir(parents=True, exist_ok=True)
    _ = paths.registry_path.write_text(
        json.dumps(
            {
                "format": 1,
                "installs": {
                    OWN_ID: {
                        "prefix": "/own",
                        "command": "/own/bin/finecode-hub",
                        "socket": "/own/sock",
                        "release": "0.1.0",
                    }
                },
                "products": {"p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}},
            },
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


def _call(operation: str, workspace: str | None = "w1") -> CallRequest:
    return CallRequest(
        operation=operation,
        target={"product": "p", "workspace": workspace},
        params={},
        subscribe=False,
    )


async def _wait_for(condition: typing.Callable[[], bool]) -> None:
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.01)
    assert condition(), "condition not met within 2 s"


async def _dead_pid() -> int:
    child = await asyncio.create_subprocess_exec(
        "true",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await child.wait()
    assert child.pid is not None
    return child.pid


def _dead_entry(
    entry_id: str, operation: str, workspace: str, pid: int
) -> dict[str, typing.Any]:
    return {
        "id": entry_id,
        "operation": operation,
        "scope": "workspace",
        "product": "p",
        "workspace": workspace,
        "install": OWN_ID,
        "release": "0.1.0",
        "server_pid": pid,
        "server_started": 0.0,
        "started_at": "2026-01-01T00:00:00+00:00",
        "excludes_workspaces": False,
        "if_server_dies": "interrupted",
        "status": "running",
        "interrupted_reason": None,
    }


async def test_handler_sees_the_interrupted_entry_it_clears(tmp_path: Path) -> None:
    """A repeat handler sees the interrupted entry admission cleared for it."""
    paths = _paths_at(tmp_path / "state")
    _write_registry(paths)
    direct = OperationContext(
        operation_id="direct",
        target=model.Target(product="p", workspace="w1"),
    )
    assert direct.cleared == ()
    seen: list[tuple[model.OperationState, ...]] = []

    async def _run(context: OperationContext, _params: JsonObject) -> JsonObject:
        seen.append(context.cleared)
        return {}

    def _may_clear(state: model.OperationState) -> bool:
        return state.operation == "old"

    catalogue = OperationCatalogue(
        [make_spec("clear", OperationScope.WORKSPACE, run=_run, may_clear=_may_clear)]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    _write_operations(paths, [])
    _ = await engine.call(_call("clear"), subscriber=None)
    await _wait_for(lambda: _outcomes(paths).get("p/w1", {}).get("status") == "done")
    assert seen[0] == ()

    pid = await _dead_pid()
    _write_operations(paths, [_dead_entry("e-old", "old", "w1", pid)])
    _ = await engine.call(_call("clear"), subscriber=None)
    await _wait_for(
        lambda: (
            len(seen) >= 2 and _outcomes(paths).get("p/w1", {}).get("status") == "done"
        )
    )
    assert [state.operation for state in seen[1]] == ["old"]
    assert [state.operation_id for state in seen[1]] == ["e-old"]


async def test_left_interrupted_keeps_the_entry_interrupted(tmp_path: Path) -> None:
    """OperationLeftInterrupted ends INTERRUPTED and only its own kind clears it."""
    paths = _paths_at(tmp_path / "state")
    _write_registry(paths)
    _write_operations(paths, [])
    seen: list[tuple[model.OperationState, ...]] = []
    calls = {"count": 0}

    async def _run(context: OperationContext, _params: JsonObject) -> JsonObject:
        calls["count"] += 1
        seen.append(context.cleared)
        if calls["count"] == 1:
            raise OperationLeftInterrupted(
                ReasonName.STOP_FAILED, "could not stop", container="cid-1"
            )
        return {}

    def _may_clear_own(state: model.OperationState) -> bool:
        return state.operation == "starter"

    catalogue = OperationCatalogue(
        [
            make_spec(
                "starter", OperationScope.WORKSPACE, run=_run, may_clear=_may_clear_own
            ),
            make_spec("other", OperationScope.WORKSPACE),
        ]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    _ = await engine.call(_call("starter"), subscriber=None)
    await _wait_for(lambda: "p/w1" in _outcomes(paths))
    assert _outcomes(paths)["p/w1"].get("status") == "interrupted"
    outcome = _outcomes(paths)["p/w1"]
    assert outcome["reason"] == "stop-failed"
    assert outcome["concerns"].get("container") == "cid-1"
    entries = _entries(paths)
    assert any(
        entry["operation"] == "starter" and entry["status"] == "interrupted"
        for entry in entries
    )

    with pytest.raises(HubRefusal) as exc_info:
        _ = await engine.call(_call("other"), subscriber=None)
    assert exc_info.value.reason is ReasonName.OPERATION_INTERRUPTED

    _ = await engine.call(_call("starter"), subscriber=None)
    await _wait_for(
        lambda: (
            len(seen) >= 2 and _outcomes(paths).get("p/w1", {}).get("status") == "done"
        )
    )
    assert [state.operation for state in seen[1]] == ["starter"]


async def test_left_interrupted_in_a_product_operation_is_failed(
    tmp_path: Path,
) -> None:
    """A product operation can never leave an interrupted entry: it fails."""
    paths = _paths_at(tmp_path / "state")
    _write_registry(paths)
    _write_operations(paths, [])

    async def _run(_context: OperationContext, _params: JsonObject) -> JsonObject:
        raise OperationLeftInterrupted(ReasonName.OPERATION_FAILED, "half done")

    catalogue = OperationCatalogue(
        [make_spec("prod", OperationScope.PRODUCT, run=_run)]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    _ = await engine.call(_call("prod", workspace=None), subscriber=None)
    await _wait_for(lambda: _outcomes(paths).get("p", {}).get("status") == "failed")
    assert not any(entry["status"] == "interrupted" for entry in _entries(paths))


async def test_existing_admission_order_is_unchanged(tmp_path: Path) -> None:
    """Guard: unknown product and interrupted refusals keep their order."""
    gate = asyncio.Event()
    paths = _paths_at(tmp_path / "state")
    _write_registry(paths)
    _write_operations(paths, [])
    catalogue = OperationCatalogue(
        [
            make_spec(
                "op",
                OperationScope.WORKSPACE,
                run=make_hanging(gate),
                requires_registered_product=True,
            ),
            make_spec("other", OperationScope.WORKSPACE),
        ]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")

    # Unknown product refuses before anything runs.
    unknown = CallRequest(
        operation="op",
        target={"product": "nope", "workspace": "w1"},
        params={},
        subscribe=False,
    )
    with pytest.raises(HubRefusal) as exc_info:
        _ = await engine.call(unknown, subscriber=None)
    assert exc_info.value.reason is ReasonName.UNKNOWN_PRODUCT

    # A running operation refuses a second one on the same workspace.
    started = await engine.call(_call("op"), subscriber=None)
    assert isinstance(started, Started)
    with pytest.raises(HubRefusal) as exc_info:
        _ = await engine.call(_call("other"), subscriber=None)
    assert exc_info.value.reason is ReasonName.OPERATION_RUNNING
    gate.set()
    await _wait_for(lambda: _outcomes(paths).get("p/w1", {}).get("status") == "done")

    # An interrupted entry refuses a kind that may not clear it.
    pid = await _dead_pid()
    _write_operations(paths, [_dead_entry("e-old", "old", "w1", pid)])
    with pytest.raises(HubRefusal) as exc_info:
        _ = await engine.call(_call("other"), subscriber=None)
    assert exc_info.value.reason is ReasonName.OPERATION_INTERRUPTED
