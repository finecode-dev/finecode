"""Engine endings, cancel, progress and close (Task 1.8, part 2)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import typing
from pathlib import Path

import psutil  # type: ignore[import-untyped]
import pytest
from finecode_jsonrpc import JsonObject

from finecode_hub import model
from finecode_hub.api_types import OperationScope
from finecode_hub.engine import Engine, OperationCatalogue, OperationContext
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.model import CallRequest, Started
from finecode_hub.paths import HubPaths, InstallIdentity
from finecode_hub.records import RecordLoaded, StateLock, read_record
from tests.support.ops import (
    make_hanging,
    make_spec,
    run_ok,
    run_progress,
    run_refused,
)

OWN_ID = "0" * 16
OTHER_ID = "f" * 16


class _Sink:
    def __init__(self) -> None:
        self.events: list[model.ProgressEvent] = []
        self.finished_event: model.FinishedEvent | None = None
        self.closed = False

    def progress(self, event: model.ProgressEvent) -> None:
        self.events.append(event)

    def finished(self, event: model.FinishedEvent) -> None:
        self.finished_event = event


def _paths_at(state_dir: Path, install_id: str = OWN_ID) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity(id=install_id, prefix=state_dir),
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


def _op_id(call_result: typing.Any) -> str:
    assert isinstance(call_result, Started)
    return call_result.operation_id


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


async def test_disconnected_client_does_not_end_operation(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OWN_ID: _install_record()},
        {"p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}},
    )
    _write_operations(paths, [])

    async def _run(context: OperationContext, _params: JsonObject) -> typing.Any:
        for step in (1, 2, 3):
            context.progress(f"e{step}")
            await asyncio.sleep(0.05)
        return {"v": 1}

    catalogue = OperationCatalogue(
        [make_spec("op", OperationScope.WORKSPACE, run=_run)]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    first_sink = _Sink()
    started = await engine.call(_call("op", "p", "w"), subscriber=first_sink)
    assert isinstance(started, Started)
    await _wait_for(lambda: len(first_sink.events) >= 1)
    first_sink.closed = True
    await _wait_for(lambda: _outcomes(paths).get("p/w", {}).get("status") == "done")
    assert _outcomes(paths)["p/w"]["status"] == "done"

    second_sink = _Sink()
    state = await engine.subscribe(_op_id(started), second_sink)
    assert state.operation_id == _op_id(started)
    await _wait_for(lambda: second_sink.finished_event is not None)
    finished = second_sink.finished_event
    assert finished is not None
    assert finished.outcome.status == "done"
    assert len(first_sink.events) >= 1


async def test_dead_server_entries_shown_interrupted_product_entries_discarded(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OWN_ID: _install_record()},
        {"p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}},
    )
    child = await asyncio.create_subprocess_exec(
        "true",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await child.wait()
    dead_pid = child.pid
    assert dead_pid is not None
    assert not psutil.pid_exists(dead_pid)

    def _dead_ws(entry_id: str, workspace: str) -> dict[str, typing.Any]:
        entry = _dead_entry(entry_id, "old", "p", workspace, OWN_ID)
        entry["server_pid"] = dead_pid
        entry["server_started"] = 0.0
        return entry

    product_entry = _dead_entry("e-prod", "old-prod", "p", None, OWN_ID, "discarded")
    product_entry["server_pid"] = dead_pid
    _write_operations(
        paths,
        [
            _dead_ws("e-w1", "w1"),
            _dead_ws("e-w2", "w2"),
            product_entry,
        ],
    )

    def _never_clear(_state: typing.Any) -> bool:
        return False

    def _clear_w1(state: typing.Any) -> bool:
        return bool(state.operation == "old")

    catalogue = OperationCatalogue(
        [
            make_spec("other", OperationScope.WORKSPACE, may_clear=_never_clear),
            make_spec("clear", OperationScope.WORKSPACE, may_clear=_clear_w1),
            make_spec("prod", OperationScope.PRODUCT),
        ]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    shown = engine.overview().operations
    assert {entry.operation_id for entry in shown} == {"e-w1", "e-w2"}
    assert {entry.status for entry in shown} == {"interrupted"}

    with pytest.raises(HubRefusal) as exc_info:
        await engine.call(_call("other", "p", "w1"), subscriber=None)
    assert exc_info.value.reason.value == ReasonName.OPERATION_INTERRUPTED.value

    cleared = await engine.call(_call("clear", "p", "w1"), subscriber=None)
    assert isinstance(cleared, Started)
    await _wait_for(
        lambda: (
            not any(entry["id"] == "e-prod" for entry in _entries(paths))
            and not any(entry["id"] == _op_id(cleared) for entry in _entries(paths))
        )
    )
    prod_started = await engine.call(_call("prod", "p"), subscriber=None)
    assert isinstance(prod_started, Started)
    await _wait_for(
        lambda: (
            not any(entry["id"] == _op_id(prod_started) for entry in _entries(paths))
        )
    )


async def test_cancel_one_leaves_it_interrupted_other_unaffected(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OWN_ID: _install_record()},
        {"p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}},
    )
    _write_operations(paths, [])
    gate_one = asyncio.Event()
    gate_two = asyncio.Event()
    catalogue = OperationCatalogue(
        [
            make_spec("one", OperationScope.WORKSPACE, run=make_hanging(gate_one)),
            make_spec("two", OperationScope.WORKSPACE, run=make_hanging(gate_two)),
        ]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    first = await engine.call(_call("one", "p", "w1"), subscriber=None)
    _ = await engine.call(_call("two", "p", "w2"), subscriber=None)
    engine.cancel(_op_id(first))
    await _wait_for(
        lambda: _outcomes(paths).get("p/w1", {}).get("status") == "interrupted"
    )
    assert _outcomes(paths)["p/w1"]["reason"] == ReasonName.OPERATION_CANCELLED.value
    assert _outcomes(paths)["p/w1"]["status"] == "interrupted"
    by_id = {entry["id"]: entry for entry in _entries(paths)}
    assert by_id[_op_id(first)]["status"] == "interrupted"
    assert by_id[_op_id(first)]["interrupted_reason"] == "operation-cancelled"
    gate_two.set()
    await _wait_for(lambda: _outcomes(paths).get("p/w2", {}).get("status") == "done")
    assert _outcomes(paths)["p/w2"]["status"] == "done"


async def test_cancel_product_operation_not_cancellable_and_it_goes_on(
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
    catalogue = OperationCatalogue(
        [make_spec("prod", OperationScope.PRODUCT, run=make_hanging(gate))]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    started = await engine.call(_call("prod", "p"), subscriber=None)
    with pytest.raises(HubRefusal) as exc_info:
        engine.cancel(_op_id(started))
    assert exc_info.value.reason.value == ReasonName.NOT_CANCELLABLE.value
    gate.set()
    await _wait_for(lambda: _outcomes(paths).get("p", {}).get("status") == "done")


async def test_late_subscriber_gets_state_then_rest(tmp_path: Path) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OWN_ID: _install_record()},
        {"p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}},
    )
    _write_operations(paths, [])
    catalogue = OperationCatalogue(
        [make_spec("op", OperationScope.WORKSPACE, run=run_progress)]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    early = _Sink()
    started = await engine.call(_call("op", "p", "w"), subscriber=early)
    operation_id = _op_id(started)
    immediate = _Sink()
    await engine.subscribe(operation_id, immediate)
    await _wait_for(lambda: len(early.events) >= 3)
    late = _Sink()
    state = await engine.subscribe(operation_id, late)
    assert state.operation_id == operation_id
    last_progress = state.last_progress
    assert last_progress is not None
    assert last_progress.seq == 3
    await _wait_for(lambda: late.finished_event is not None)
    assert [event.seq for event in late.events] == [4, 5]
    assert [event.seq for event in early.events] == [1, 2, 3, 4, 5]
    assert [event.seq for event in immediate.events] == [1, 2, 3, 4, 5]
    late_finished = late.finished_event
    assert late_finished is not None
    assert late_finished.outcome.status == "done"
    early_finished = early.finished_event
    assert early_finished is not None
    assert early_finished.outcome.status == "done"


async def test_hanging_workspace_op_ends_interrupted_at_bound(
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
    catalogue = OperationCatalogue(
        [
            make_spec(
                "hang",
                OperationScope.WORKSPACE,
                run=make_hanging(gate),
                time_bound_s=0.2,
            )
        ]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    try:
        started = await engine.call(_call("hang", "p", "w"), subscriber=None)
        operation_id = _op_id(started)

        def _interrupted() -> bool:
            try:
                entries = _entries(paths)
            except AssertionError:
                return False
            matches = [entry for entry in entries if entry["id"] == operation_id]
            return bool(matches) and matches[0]["status"] == "interrupted"

        await _wait_for(_interrupted)
        by_id = {entry["id"]: entry for entry in _entries(paths)}
        assert by_id[operation_id]["interrupted_reason"] == "operation-timed-out"
        outcome = _outcomes(paths)["p/w"]
        assert outcome["status"] == "interrupted"
        assert outcome["reason"] == "operation-timed-out"
    finally:
        gate.set()


async def test_hanging_product_op_fails_at_bound_without_entry(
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
    catalogue = OperationCatalogue(
        [
            make_spec(
                "hang",
                OperationScope.PRODUCT,
                run=make_hanging(gate),
                time_bound_s=0.2,
            )
        ]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    try:
        started = await engine.call(_call("hang", "p"), subscriber=None)
        operation_id = _op_id(started)
        await _wait_for(lambda: _outcomes(paths).get("p", {}).get("status") == "failed")
        outcome = _outcomes(paths)["p"]
        assert outcome["reason"] == "operation-timed-out"
        assert outcome["operation_id"] == operation_id
        assert all(entry["id"] != operation_id for entry in _entries(paths))
    finally:
        gate.set()


async def test_failed_outcome_readable_until_next_operation_on_target(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OWN_ID: _install_record()},
        {"p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}},
    )
    _write_operations(paths, [])
    catalogue = OperationCatalogue(
        [
            make_spec("fail", OperationScope.WORKSPACE, run=run_refused),
            make_spec("ok", OperationScope.WORKSPACE, run=run_ok),
        ]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    failed = await engine.call(_call("fail", "p", "w1"), subscriber=None)
    assert isinstance(failed, Started)
    await _wait_for(lambda: _outcomes(paths).get("p/w1", {}).get("status") == "failed")
    assert _outcomes(paths)["p/w1"]["reason"] == "operation-failed"

    fresh = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    shown = {outcome.operation_id: outcome for outcome in fresh.overview().outcomes}
    assert _outcomes(paths)["p/w1"]["operation_id"] in shown

    rerun = await fresh.call(_call("ok", "p", "w1"), subscriber=None)
    assert isinstance(rerun, Started)
    await _wait_for(lambda: _outcomes(paths).get("p/w1", {}).get("status") == "done")
    assert _outcomes(paths)["p/w1"]["operation_id"] == _op_id(rerun)

    other = await fresh.call(_call("ok", "p", "w2"), subscriber=None)
    assert isinstance(other, Started)
    await _wait_for(lambda: _outcomes(paths).get("p/w2", {}).get("status") == "done")
    assert _outcomes(paths)["p/w1"]["operation_id"] == _op_id(rerun)


async def test_begin_close_refused_while_running_then_refuses_calls(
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
    catalogue = OperationCatalogue(
        [make_spec("op", OperationScope.WORKSPACE, run=make_hanging(gate))]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    started = await engine.call(_call("op", "p", "w"), subscriber=None)
    with pytest.raises(HubRefusal) as exc_info:
        await engine.begin_close()
    assert exc_info.value.reason.value == ReasonName.OPERATION_RUNNING.value
    assert exc_info.value.concerns.get("operationId") == _op_id(started)
    gate.set()
    await _wait_for(lambda: _entries(paths) == [])
    await engine.begin_close()
    with pytest.raises(HubRefusal) as closed_info:
        await engine.call(_call("op", "p", "w"), subscriber=None)
    assert closed_info.value.reason.value == ReasonName.SERVER_REPLACED.value


async def test_overview_operations_and_outcomes_for_owned_products_only(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OWN_ID: _install_record(), OTHER_ID: _install_record()},
        {"p1": {"owner": OWN_ID}, "p2": {"owner": OTHER_ID}},
    )
    entry_one = _dead_entry("e-one", "old", "p1", "w1", OWN_ID)
    entry_two = _dead_entry("e-two", "old", "p2", "w2", OTHER_ID)
    outcome_one: dict[str, typing.Any] = {
        "operation_id": "o-one",
        "operation": "old",
        "target": {"product": "p1", "workspace": "w1"},
        "status": "done",
        "reason": None,
        "concerns": {},
        "result": {"ok": True},
        "started_at": "2026-01-01T00:00:00+00:00",
        "ended_at": "2026-01-01T00:00:01+00:00",
    }
    outcome_two: dict[str, typing.Any] = dict(
        outcome_one, operation_id="o-two", target={"product": "p2", "workspace": "w2"}
    )
    _write_operations(paths, [entry_one, entry_two])
    loaded = read_record(paths.operations_path)
    assert isinstance(loaded, RecordLoaded)
    raw = typing.cast(typing.Any, loaded.data)
    raw["outcomes"] = {"p1/w1": outcome_one, "p2/w2": outcome_two}
    _ = paths.operations_path.write_text(json.dumps(raw, indent=2) + "\n")

    catalogue = OperationCatalogue([make_spec("op", OperationScope.WORKSPACE)])
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    shown = engine.overview()
    assert [entry.operation_id for entry in shown.operations] == ["e-one"]
    assert shown.operations[0].status == "interrupted"
    assert [outcome.operation_id for outcome in shown.outcomes] == ["o-one"]


async def test_ending_waits_for_state_lock(tmp_path: Path) -> None:
    """An ending commits under the state lock instead of racing it."""
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OWN_ID: _install_record()},
        {"p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}},
    )
    _write_operations(paths, [])
    gate = asyncio.Event()
    catalogue = OperationCatalogue(
        [make_spec("slow", OperationScope.WORKSPACE, run=make_hanging(gate))]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    started = await engine.call(_call("slow", "p", "w"), subscriber=None)
    assert isinstance(started, Started)
    operation_id = started.operation_id

    entered = threading.Event()
    release_lock = threading.Event()

    def _hold() -> None:
        with StateLock(paths).hold(timeout_s=10.0):
            entered.set()
            assert release_lock.wait(timeout=10.0)

    holder = threading.Thread(target=_hold)
    holder.start()
    assert entered.wait(10.0)
    gate.set()
    # A synchronous sleep: the engine takes the lock synchronously, so an
    # async sleep here could not fire while the ending waits on the lock.
    time.sleep(0.5)  # noqa: ASYNC251
    entries = _entries(paths)
    assert any(entry.get("id") == operation_id for entry in entries)
    assert _outcomes(paths) == {}
    release_lock.set()
    holder.join(timeout=10.0)
    await _wait_for(lambda: _outcomes(paths) != {})


async def test_outcome_from_newer_release_kept_not_shown(tmp_path: Path) -> None:
    """A newer-release outcome is kept verbatim but never shown (X3)."""
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OWN_ID: _install_record()},
        {"p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}},
    )
    future_outcome: dict[str, typing.Any] = {
        "operation_id": "future-op",
        "operation": "future",
        "target": {"product": "p", "workspace": "w1"},
        "status": "skipped",
        "reason": None,
        "concerns": {},
        "result": None,
        "started_at": "2026-01-01T00:00:00+00:00",
        "ended_at": "2026-01-01T00:00:01+00:00",
    }
    paths.shared_dir.mkdir(parents=True, exist_ok=True)
    _ = paths.operations_path.write_text(
        json.dumps(
            {"format": 1, "entries": [], "outcomes": {"p/w1": future_outcome}}, indent=2
        )
        + "\n",
        encoding="utf-8",
    )
    catalogue = OperationCatalogue(
        [make_spec("ok", OperationScope.WORKSPACE, run=run_ok)]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    overview = engine.overview()
    assert overview.outcomes == ()
    sink = _Sink()
    with pytest.raises(HubRefusal) as exc_info:
        await engine.subscribe("future-op", sink)
    assert exc_info.value.reason.value == ReasonName.UNKNOWN_OPERATION_ID.value
    started = await engine.call(_call("ok", "p", "w2"), subscriber=None)
    assert isinstance(started, Started)
    await _wait_for(
        lambda: any(
            outcome.get("operation_id") == started.operation_id
            for outcome in _outcomes(paths).values()
        )
    )
    assert _outcomes(paths)["p/w1"] == future_outcome
