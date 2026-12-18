"""Atomic records and the state lock (Task 1.6)."""

from __future__ import annotations

import fcntl
import json
import os
import random
import signal
import subprocess
import sys
import time
import typing
from pathlib import Path

import pytest
from finecode_jsonrpc import JsonObject

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.paths import HubPaths, InstallIdentity
from finecode_hub.records import (
    MAX_RECORD_BYTES,
    OperationEntry,
    ProductEntry,
    RecordDamaged,
    RecordLoaded,
    RecordMissing,
    RecordUnreadable,
    StateLock,
    UnreadableCause,
    parse_registry,
    read_record,
    registry_to_json,
    update_operations,
    update_registry,
    write_record_atomic,
)


def _paths_at(state_dir: Path) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity(id="0" * 16, prefix=state_dir),
    )


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(json.dumps(payload), encoding="utf-8")


def test_missing_and_each_unreadable_cause_distinguished(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    assert isinstance(read_record(missing), RecordMissing)

    cases: list[tuple[str, Path, UnreadableCause]] = []
    damaged = tmp_path / "damaged.json"
    _write_json(damaged, "[oops")
    cases.append(("damaged", damaged, UnreadableCause.DAMAGED))

    not_utf8 = tmp_path / "not-utf8.json"
    _ = not_utf8.write_bytes(b'{"format": 1, "x": "\xff\xfe"}')
    cases.append(("not-utf8", not_utf8, UnreadableCause.NOT_UTF8))

    over = tmp_path / "over.json"
    _write_json(over, {"format": 1, "pad": "x" * (MAX_RECORD_BYTES + 1)})
    assert over.stat().st_size > MAX_RECORD_BYTES
    cases.append(("too-large", over, UnreadableCause.TOO_LARGE))

    future = tmp_path / "future.json"
    _write_json(future, {"format": 2})
    cases.append(("unknown-format", future, UnreadableCause.UNKNOWN_FORMAT))

    target = tmp_path / "target.json"
    _write_json(target, {"format": 1})
    linked = tmp_path / "linked.json"
    linked.symlink_to(target)
    cases.append(("not-regular-file-symlink", linked, UnreadableCause.NOT_REGULAR_FILE))

    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)
    cases.append(("not-regular-file-fifo", fifo, UnreadableCause.NOT_REGULAR_FILE))

    for name, path, cause in cases:
        result = read_record(path)
        assert isinstance(result, RecordUnreadable), name
        assert result.cause == cause, name
        assert result.path == path, name
        assert not isinstance(result, RecordMissing), name


def test_write_is_atomic_when_rename_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "record.json"
    write_record_atomic(path, {"format": 1, "n": 1})

    def _fail(_src: object, _dst: object) -> None:
        raise OSError("no rename today")

    monkeypatch.setattr(os, "replace", _fail)
    with pytest.raises(OSError):
        write_record_atomic(path, {"format": 1, "n": 2})
    loaded = read_record(path)
    assert isinstance(loaded, RecordLoaded)
    assert loaded.data == {"format": 1, "n": 1}

    monkeypatch.undo()
    write_record_atomic(path, {"format": 1, "n": 3})
    loaded = read_record(path)
    assert isinstance(loaded, RecordLoaded)
    assert loaded.data == {"format": 1, "n": 3}
    leftovers = list(tmp_path.glob("record.json.tmp.*"))
    assert leftovers == []


def test_killed_writer_leaves_old_or_new(tmp_path: Path) -> None:
    path = tmp_path / "record.json"
    old_payload = "o" * (4 * 1024 * 1024)
    new_payload = "n" * (4 * 1024 * 1024)
    write_record_atomic(path, {"format": 1, "payload": old_payload})

    script = (
        "import sys, time, random;"
        "from finecode_hub.records import write_record_atomic;"
        "time.sleep(random.uniform(0, 0.02));"
        f"write_record_atomic({str(path)!r}, {{'format': 1, 'payload': 'n' * (4 * 1024 * 1024)}})"
    )
    for _ in range(30):
        child = subprocess.Popen([sys.executable, "-c", script])
        time.sleep(random.uniform(0, 0.02))
        child.send_signal(signal.SIGKILL)
        _ = child.wait()
        loaded = read_record(path)
        assert isinstance(loaded, RecordLoaded)
        payload: typing.Any = loaded.data["payload"]
        assert payload in (old_payload, new_payload)
        assert len(payload) == 4 * 1024 * 1024


_HOLD_SCRIPT = (
    "import fcntl, sys, time;"
    "fd = open(sys.argv[1], 'a');"
    "fcntl.flock(fd, fcntl.LOCK_EX);"
    "time.sleep(60)"
)


def _wait_until_locked(path: Path) -> None:
    for _ in range(500):
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
        time.sleep(0.01)
    raise AssertionError(f"lock not held within 5 s: {path}")


def test_held_lock_ends_in_named_refusal(tmp_path: Path) -> None:
    paths = _paths_at(tmp_path / "state")
    paths.shared_dir.mkdir(parents=True)
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD_SCRIPT, str(paths.lock_path)]
    )
    _wait_until_locked(paths.lock_path)
    try:
        lock = StateLock(paths)
        start = time.monotonic()
        with pytest.raises(HubRefusal) as exc_info, lock.hold(0.5):
            pass
        assert time.monotonic() - start < 1.5
        assert exc_info.value.reason.value == ReasonName.RECORD_LOCK_TIMEOUT.value
        assert exc_info.value.concerns.get("path") == str(paths.lock_path)
    finally:
        holder.send_signal(signal.SIGKILL)
        _ = holder.wait()


def test_lock_released_when_holder_killed(tmp_path: Path) -> None:
    paths = _paths_at(tmp_path / "state")
    paths.shared_dir.mkdir(parents=True)
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD_SCRIPT, str(paths.lock_path)]
    )
    _wait_until_locked(paths.lock_path)
    holder.send_signal(signal.SIGKILL)
    _ = holder.wait()
    lock = StateLock(paths)
    start = time.monotonic()
    with lock.hold(5.0):
        pass
    assert time.monotonic() - start < 1.0


def test_unknown_fields_survive_rewrite(tmp_path: Path) -> None:
    paths = _paths_at(tmp_path / "state")
    paths.shared_dir.mkdir(parents=True)
    registry = {
        "format": 1,
        "future_top": 3,
        "installs": {
            "i1": {
                "prefix": "/p",
                "command": "/p/bin/finecode-hub",
                "socket": "/s",
                "release": "0.1.0",
                "future_install_key": 1,
            }
        },
        "products": {
            "p1": {
                "owner": "i1",
                "supported_hub_versions": ">=0.1",
                "future_product_key": 2,
            }
        },
    }
    _write_json(paths.registry_path, registry)
    operations: dict[str, typing.Any] = {
        "format": 1,
        "entries": [
            {
                "id": "keep",
                "operation": "op",
                "scope": "workspace",
                "product": "p1",
                "workspace": "w1",
                "install": "i1",
                "release": "0.1.0",
                "server_pid": 1,
                "server_started": 1.0,
                "started_at": "t",
                "excludes_workspaces": False,
                "if_server_dies": "interrupted",
                "status": "running",
                "interrupted_reason": None,
                "future_entry_key": 7,
            },
            {
                "id": "drop",
                "operation": "op",
                "scope": "workspace",
                "product": "p1",
                "workspace": "w2",
                "install": "i1",
                "release": "0.1.0",
                "server_pid": 1,
                "server_started": 1.0,
                "started_at": "t",
                "excludes_workspaces": False,
                "if_server_dies": "interrupted",
                "status": "running",
                "interrupted_reason": None,
            },
            {
                "id": "foreign",
                "operation": "op",
                "scope": "fleet",
                "if_server_dies": "keep",
                "status": "weird",
                "future_foreign_key": 9,
            },
        ],
        "outcomes": {},
    }
    _write_json(paths.operations_path, operations)

    def change_registry(registry: typing.Any) -> None:
        registry.products["p2"] = ProductEntry(
            owner="i1", supported_hub_versions=None, otel_on=False, extra={}
        )

    def change_operations(operations: typing.Any) -> None:
        kept = []
        for entry in operations.entries:
            if isinstance(entry, OperationEntry):
                entry_id: str | None = entry.id
            else:
                raw_id = entry.raw.get("id")
                entry_id = raw_id if isinstance(raw_id, str) else None
            if entry_id != "drop":
                kept.append(entry)
        operations.entries = kept

    with StateLock(paths).hold():
        update_registry(paths.registry_path, change_registry)
        update_operations(paths.operations_path, change_operations)

    reloaded = read_record(paths.registry_path)
    assert isinstance(reloaded, RecordLoaded)
    registry_data: typing.Any = reloaded.data
    assert registry_data["future_top"] == 3
    assert registry_data["installs"]["i1"]["future_install_key"] == 1
    assert registry_data["products"]["p1"]["future_product_key"] == 2
    assert registry_data["products"]["p2"]["owner"] == "i1"

    reloaded_ops = read_record(paths.operations_path)
    assert isinstance(reloaded_ops, RecordLoaded)
    operations_data: typing.Any = reloaded_ops.data
    by_id = {entry["id"]: entry for entry in operations_data["entries"]}
    assert set(by_id) == {"keep", "foreign"}
    assert by_id["keep"]["future_entry_key"] == 7
    assert by_id["foreign"] == {
        "id": "foreign",
        "operation": "op",
        "scope": "fleet",
        "if_server_dies": "keep",
        "status": "weird",
        "future_foreign_key": 9,
    }


def test_write_refuses_symlinked_record(tmp_path: Path) -> None:
    target = tmp_path / "target.json"
    _write_json(target, {"format": 1, "n": 1})
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(HubRefusal) as exc_info:
        write_record_atomic(link, {"format": 1, "n": 2})
    assert exc_info.value.reason.value == ReasonName.STATE_DIR_UNSAFE.value
    assert exc_info.value.concerns.get("path") == str(link)
    assert json.loads(target.read_text(encoding="utf-8")) == {"format": 1, "n": 1}


def _parsed_registry_fixture() -> JsonObject:
    return {
        "format": 1,
        "future_top": {"nested": [1, 2]},
        "installs": {
            "i1": {
                "prefix": "/p",
                "command": "/p/bin/finecode-hub",
                "socket": "/s",
                "release": "0.1.0",
                "future_install_key": 1,
            }
        },
        "products": {
            "p1": {"owner": "i1", "future_product_key": 2},
        },
    }


def _parsed_operations_fixture() -> JsonObject:
    return {
        "format": 1,
        "future_top": 5,
        "entries": [
            {
                "id": "keep",
                "operation": "op",
                "scope": "workspace",
                "product": "p1",
                "workspace": "w1",
                "install": "i1",
                "release": "0.1.0",
                "server_pid": 1,
                "server_started": 7,
                "started_at": "t",
                "excludes_workspaces": False,
                "if_server_dies": "interrupted",
                "status": "running",
                "interrupted_reason": None,
                "future_entry_key": 7,
            },
            {
                "id": "foreign",
                "operation": "op",
                "scope": "fleet",
                "product": "p1",
                "install": "i1",
                "server_pid": 1,
                "server_started": 2.5,
                "future_foreign_key": 9,
            },
        ],
        "outcomes": {
            "p1/w1": {
                "operation_id": "abc",
                "operation": "op",
                "target": {"product": "p1", "workspace": "w1"},
                "status": "skipped",
                "reason": None,
                "concerns": {"future_concern": 1},
                "result": None,
                "started_at": "t",
                "ended_at": "t",
                "future_outcome_key": 3,
            },
        },
    }


def test_registry_and_operations_round_trip() -> None:
    """Parsed records serialize back to the exact loaded JSON."""
    from finecode_hub.records import (
        operations_to_json,
        parse_operations,
        parse_registry,  # noqa: F401
        registry_to_json,
    )

    registry_raw = _parsed_registry_fixture()
    assert registry_to_json(parse_registry(registry_raw)) == registry_raw
    operations_raw = _parsed_operations_fixture()
    assert operations_to_json(parse_operations(operations_raw)) == operations_raw


def test_closed_sets_parse_to_enums_or_foreign() -> None:
    """Known closed sets become enums; anything else is a foreign element."""
    from finecode_hub.api_types import OperationStatus
    from finecode_hub.records import (
        EntryScope,
        ForeignEntry,
        ForeignOutcome,
        IfServerDies,
        OperationEntry,
        parse_operations,
    )

    good_entry: dict[str, typing.Any] = {
        "id": "e1",
        "operation": "op",
        "scope": "workspace",
        "product": "p",
        "workspace": "w",
        "install": "i",
        "release": "0.1.0",
        "server_pid": 7,
        "server_started": 2.5,
        "started_at": "t",
        "excludes_workspaces": False,
        "if_server_dies": "discarded",
        "status": "running",
        "interrupted_reason": None,
    }
    parsed = parse_operations({"format": 1, "entries": [good_entry], "outcomes": {}})
    entry = parsed.entries[0]
    assert isinstance(entry, OperationEntry)
    assert entry.scope is EntryScope.WORKSPACE
    assert entry.status is OperationStatus.RUNNING
    assert entry.if_server_dies is IfServerDies.DISCARDED

    for bad_patch in (
        {"scope": "fleet"},
        {"status": "weird"},
        {"if_server_dies": "keep"},
        {"server_pid": True},
        {"server_pid": "7"},
    ):
        bad_entry = dict(good_entry)
        bad_entry.update(bad_patch)
        parsed_bad = parse_operations(
            {"format": 1, "entries": [bad_entry], "outcomes": {}}
        )
        foreign = parsed_bad.entries[0]
        assert isinstance(foreign, ForeignEntry)
        assert foreign.raw == bad_entry
    foreign_scope = dict(good_entry)
    foreign_scope["scope"] = "fleet"
    parsed_foreign = parse_operations(
        {"format": 1, "entries": [foreign_scope], "outcomes": {}}
    ).entries[0]
    assert isinstance(parsed_foreign, ForeignEntry)
    assert (
        parsed_foreign.id,
        parsed_foreign.operation,
        parsed_foreign.scope,
        parsed_foreign.product,
        parsed_foreign.workspace,
        parsed_foreign.install,
        parsed_foreign.release,
        parsed_foreign.server_pid,
        parsed_foreign.server_started,
        parsed_foreign.started_at,
        parsed_foreign.excludes_workspaces,
        parsed_foreign.interrupted_reason,
    ) == ("e1", "op", "fleet", "p", "w", "i", "0.1.0", 7, 2.5, "t", False, None)
    mistyped = parse_operations(
        {
            "format": 1,
            "entries": [
                {
                    "scope": 3,
                    "workspace": 4,
                    "release": 5,
                    "started_at": 6,
                    "excludes_workspaces": "no",
                    "interrupted_reason": 7,
                }
            ],
            "outcomes": {},
        }
    ).entries[0]
    assert isinstance(mistyped, ForeignEntry)
    assert (
        mistyped.scope,
        mistyped.workspace,
        mistyped.release,
        mistyped.started_at,
        mistyped.excludes_workspaces,
        mistyped.interrupted_reason,
    ) == (None, None, None, None, None, None)
    missing_started = dict(good_entry)
    del missing_started["started_at"]
    parsed_missing = parse_operations(
        {"format": 1, "entries": [missing_started], "outcomes": {}}
    )
    assert isinstance(parsed_missing.entries[0], ForeignEntry)

    with_unknown_outcome: JsonObject = {
        "format": 1,
        "entries": [],
        "outcomes": {
            "p/w": {
                "operation_id": "abc",
                "operation": "op",
                "target": {"product": "p", "workspace": "w"},
                "status": "skipped",
                "reason": None,
                "concerns": {},
                "result": None,
                "started_at": "t",
                "ended_at": "t",
            }
        },
    }
    parsed_outcome = parse_operations(with_unknown_outcome)
    assert isinstance(parsed_outcome.outcomes["p/w"], ForeignOutcome)


def test_unparseable_registry_entry_is_damaged(tmp_path: Path) -> None:
    """A wrong-typed registry entry makes the registry damaged (X1)."""
    from finecode_hub.records import read_registry

    bad_install = tmp_path / "r1.json"
    _write_json(
        bad_install,
        {
            "format": 1,
            "installs": {
                "i1": {
                    "prefix": 5,
                    "command": "c",
                    "socket": "s",
                    "release": "r",
                }
            },
            "products": {},
        },
    )
    with pytest.raises(HubRefusal) as exc_info:
        _ = read_registry(bad_install)
    assert exc_info.value.reason.value == ReasonName.RECORD_UNREADABLE.value
    assert exc_info.value.concerns.get("cause") == "damaged"
    assert exc_info.value.concerns.get("path") == str(bad_install)

    bad_product = tmp_path / "r2.json"
    _write_json(
        bad_product,
        {"format": 1, "installs": {}, "products": {"p": {"owner": None}}},
    )
    with pytest.raises(HubRefusal) as exc_info2:
        _ = read_registry(bad_product)
    assert exc_info2.value.reason.value == ReasonName.RECORD_UNREADABLE.value
    assert exc_info2.value.concerns.get("cause") == "damaged"


def test_read_records_missing_unreadable_damaged(tmp_path: Path) -> None:
    """Missing reads empty; unreadable or damaged refuses with path and cause."""
    from finecode_hub.records import read_operations, read_registry

    missing = tmp_path / "missing.json"
    assert read_registry(missing).installs == {}
    assert read_registry(missing).products == {}
    assert read_operations(missing).entries == []
    assert read_operations(missing).outcomes == {}

    damaged = tmp_path / "damaged.json"
    _write_json(damaged, {"format": 1, "installs": [], "products": {}})
    with pytest.raises(HubRefusal) as exc_info:
        _ = read_registry(damaged)
    assert exc_info.value.concerns.get("cause") == "damaged"
    assert exc_info.value.concerns.get("path") == str(damaged)

    bad_ops = tmp_path / "badops.json"
    _write_json(bad_ops, {"format": 1, "entries": {}, "outcomes": {}})
    with pytest.raises(HubRefusal) as exc_info2:
        _ = read_operations(bad_ops)
    assert exc_info2.value.concerns.get("cause") == "damaged"

    link = tmp_path / "link.json"
    link.symlink_to(damaged)
    with pytest.raises(HubRefusal) as exc_info3:
        _ = read_registry(link)
    assert exc_info3.value.concerns.get("cause") == "not-regular-file"


def test_update_operations_keeps_unknown_and_foreign(tmp_path: Path) -> None:
    """update_operations keeps unknown keys and foreign elements byte-for-byte."""
    import json as json_lib

    from finecode_hub.records import (
        StateLock,
        update_operations,  # noqa: F401
    )

    paths = _paths_at(tmp_path / "state")
    paths.shared_dir.mkdir(parents=True)
    raw = _parsed_operations_fixture()
    _write_json(paths.operations_path, raw)
    before_loaded = json_lib.loads(paths.operations_path.read_text(encoding="utf-8"))

    def _change(operations: typing.Any) -> str:
        operations.entries = [
            entry
            for entry in operations.entries
            if getattr(entry, "id", None) != "keep"
        ]
        return "changed"

    with StateLock(paths).hold():
        result = update_operations(paths.operations_path, _change)
    assert result == "changed"
    after = json_lib.loads(paths.operations_path.read_text(encoding="utf-8"))
    assert after["future_top"] == before_loaded["future_top"]
    assert after["outcomes"] == before_loaded["outcomes"]
    foreign = next(entry for entry in after["entries"] if entry["id"] == "foreign")
    assert foreign == next(
        entry for entry in before_loaded["entries"] if entry["id"] == "foreign"
    )


def test_update_registry_keeps_unknown_keys(tmp_path: Path) -> None:
    """update_registry keeps top-level, install and product unknown keys."""
    import json as json_lib

    from finecode_hub.records import (
        ProductEntry,
        StateLock,
        update_registry,  # noqa: F401
    )

    paths = _paths_at(tmp_path / "state")
    paths.shared_dir.mkdir(parents=True)
    _write_json(paths.registry_path, _parsed_registry_fixture())

    def _add(registry: typing.Any) -> None:
        registry.products["p2"] = ProductEntry(
            owner="i1", supported_hub_versions=None, otel_on=False, extra={}
        )

    with StateLock(paths).hold():
        update_registry(paths.registry_path, _add)
    data = json_lib.loads(paths.registry_path.read_text(encoding="utf-8"))
    assert data["future_top"] == {"nested": [1, 2]}
    assert data["installs"]["i1"]["future_install_key"] == 1
    assert data["products"]["p1"]["future_product_key"] == 2
    assert data["products"]["p2"]["owner"] == "i1"


def test_product_entry_otel_on_parses_absent_bool_and_refuses_other() -> None:
    """`otel_on` defaults off, round-trips only when on, and refuses non-bools.

    A product registered before the setting existed must read as off, and
    a hand-edited non-boolean must make the registry unreadable rather
    than silently parse as something else.
    """
    base: dict[str, typing.Any] = {
        "format": 1,
        "installs": {},
        "products": {"p": {"owner": "i1"}},
    }
    absent = parse_registry(typing.cast(JsonObject, base))
    assert absent.products["p"].otel_on is False
    absent_doc: typing.Any = registry_to_json(absent)
    assert "otel_on" not in absent_doc["products"]["p"]

    on_raw: dict[str, typing.Any] = {
        "format": 1,
        "installs": {},
        "products": {"p": {"owner": "i1", "otel_on": True}},
    }
    on = parse_registry(typing.cast(JsonObject, on_raw))
    assert on.products["p"].otel_on is True
    on_doc: typing.Any = registry_to_json(on)
    assert on_doc["products"]["p"]["otel_on"] is True

    bad_raw: dict[str, typing.Any] = {
        "format": 1,
        "installs": {},
        "products": {"p": {"owner": "i1", "otel_on": "yes"}},
    }
    with pytest.raises(RecordDamaged):
        _ = parse_registry(typing.cast(JsonObject, bad_raw))
