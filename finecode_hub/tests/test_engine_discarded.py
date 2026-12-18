"""A discarded workspace operation is never left interrupted.

A cancelled, timed-out or half-done discarded operation must release
its workspace: leaving it interrupted would refuse every later
operation on that workspace for work nobody will resume.
"""

from __future__ import annotations

import asyncio
import collections.abc
import json
import typing
from pathlib import Path

from finecode_jsonrpc import JsonObject

from finecode_hub.api_types import OperationScope
from finecode_hub.engine import Engine, OperationCatalogue, OperationContext
from finecode_hub.errors import OperationLeftInterrupted, ReasonName
from finecode_hub.model import CallRequest, Started
from finecode_hub.paths import HubPaths, InstallIdentity
from finecode_hub.records import IfServerDies, RecordLoaded, read_record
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


def _call(operation: str) -> CallRequest:
    return CallRequest(
        operation=operation,
        target={"product": "p", "workspace": "w1"},
        params={},
        subscribe=False,
    )


async def _wait_for(condition: collections.abc.Callable[[], bool]) -> None:
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.01)
    assert condition(), "condition not met within 2 s"


def _op_id(result: typing.Any) -> str:
    assert isinstance(result, Started)
    return result.operation_id


def _engine(
    paths: HubPaths,
    run: collections.abc.Callable[
        [OperationContext, JsonObject], collections.abc.Awaitable[JsonObject]
    ],
    *,
    time_bound_s: float = 60.0,
) -> Engine:
    catalogue = OperationCatalogue(
        [
            make_spec(
                "discarded",
                OperationScope.WORKSPACE,
                run=run,
                time_bound_s=time_bound_s,
                if_server_dies=IfServerDies.DISCARDED,
            )
        ]
    )
    return Engine(paths=paths, catalogue=catalogue, release="0.1.0")


async def test_cancelled_discarded_workspace_op_fails_and_refuses_nothing(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(paths)
    _write_operations(paths, [])
    gate = asyncio.Event()
    engine = _engine(paths, make_hanging(gate))
    started = await engine.call(_call("discarded"), subscriber=None)
    engine.cancel(_op_id(started))
    await _wait_for(lambda: _outcomes(paths).get("p/w1", {}).get("status") is not None)
    assert _outcomes(paths)["p/w1"]["status"] == "failed"
    assert _outcomes(paths)["p/w1"]["reason"] == "operation-cancelled"
    assert not any(entry["id"] == _op_id(started) for entry in _entries(paths))
    again = await engine.call(_call("discarded"), subscriber=None)
    assert isinstance(again, Started)
    gate.set()
    await _wait_for(lambda: _outcomes(paths).get("p/w1", {}).get("status") == "done")


async def test_timed_out_discarded_workspace_op_fails_and_refuses_nothing(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(paths)
    _write_operations(paths, [])
    gate = asyncio.Event()
    engine = _engine(paths, make_hanging(gate), time_bound_s=0.05)
    _ = await engine.call(_call("discarded"), subscriber=None)
    await _wait_for(lambda: _outcomes(paths).get("p/w1", {}).get("status") is not None)
    assert _outcomes(paths)["p/w1"]["status"] == "failed"
    assert _outcomes(paths)["p/w1"]["reason"] == "operation-timed-out"
    assert _entries(paths) == []
    gate.set()
    again = await engine.call(_call("discarded"), subscriber=None)
    assert isinstance(again, Started)
    await _wait_for(lambda: _outcomes(paths).get("p/w1", {}).get("status") == "done")


async def test_left_interrupted_from_discarded_workspace_op_fails(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(paths)
    _write_operations(paths, [])

    async def _run(_context: OperationContext, _params: JsonObject) -> JsonObject:
        raise OperationLeftInterrupted(ReasonName.OPERATION_FAILED, "half done")

    engine = _engine(paths, _run)
    started = await engine.call(_call("discarded"), subscriber=None)
    await _wait_for(lambda: _outcomes(paths).get("p/w1", {}).get("status") is not None)
    assert _outcomes(paths)["p/w1"]["status"] == "failed"
    assert _outcomes(paths)["p/w1"]["reason"] == "operation-failed"
    assert not any(entry["id"] == _op_id(started) for entry in _entries(paths))


async def test_dead_server_discarded_workspace_entry_refuses_nothing(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(paths)
    _write_operations(
        paths,
        [
            {
                "id": "e-dead",
                "operation": "discarded",
                "scope": "workspace",
                "product": "p",
                "workspace": "w1",
                "install": OWN_ID,
                "release": "0.1.0",
                "server_pid": 1,
                "server_started": 0.0,
                "started_at": "2026-01-01T00:00:00+00:00",
                "excludes_workspaces": False,
                "if_server_dies": "discarded",
                "status": "running",
                "interrupted_reason": None,
            }
        ],
    )

    async def _run(_context: OperationContext, _params: JsonObject) -> JsonObject:
        return {}

    engine = _engine(paths, _run)
    started = await engine.call(_call("discarded"), subscriber=None)
    assert isinstance(started, Started)
    await _wait_for(lambda: _outcomes(paths).get("p/w1", {}).get("status") == "done")
