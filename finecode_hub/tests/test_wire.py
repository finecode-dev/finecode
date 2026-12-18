"""Wire conversion between JSON messages and in-process values (Task 1.13)."""

from __future__ import annotations

import typing

import pytest
from finecode_jsonrpc import JsonObject

from finecode_hub import model, wire


def _install() -> JsonObject:
    return {
        "id": "0" * 16,
        "prefix": "/x",
        "command": "/x/bin/finecode-hub",
        "socket": "/s",
    }


def _handshake_reply_sample() -> JsonObject:
    return {
        "apiVersion": {"major": 1, "minor": 0},
        "release": "0.1.0",
        "install": _install(),
    }


def _overview_sample() -> JsonObject:
    return {
        "install": _install(),
        "release": "0.1.0",
        "apiVersion": {"major": 1, "minor": 0},
        "products": [
            {
                "name": "p",
                "owner": _install(),
                "ownedHere": True,
                "supportedHubVersions": ">=0.1",
                "otelOn": False,
            },
            {
                "name": "q",
                "owner": {
                    "id": "f" * 16,
                    "prefix": "/o",
                    "command": "/o/bin/finecode-hub",
                    "socket": "/o/sock",
                },
                "ownedHere": False,
                "otelOn": False,
            },
        ],
        "operations": [],
        "outcomes": [],
        "workspaces": [],
        "services": [],
        "unregisteredWrappers": [],
        "madePaths": [],
        "recordProblems": [
            {
                "reason": "record-unreadable",
                "message": "Shared record is unreadable: /x",
                "concerns": {"path": "/x", "cause": "damaged", "format": 1},
            }
        ],
    }


def test_round_trip_every_message() -> None:
    """Parsing then serializing returns each server message unchanged."""
    from finecode_hub import wire

    reply = _handshake_reply_sample()
    assert wire.handshake_reply_to_wire(wire.parse_handshake_reply(reply)) == reply

    started: JsonObject = {"kind": "started", "operationId": "abc"}
    assert wire.call_result_to_wire(wire.parse_call_result(started)) == started
    answered: JsonObject = {"kind": "answered", "result": {"ok": True}}
    assert wire.call_result_to_wire(wire.parse_call_result(answered)) == answered

    listing: JsonObject = {"operations": [{"name": "status", "scope": "query"}]}
    parsed_list = wire.parse_operation_list(listing)
    assert {
        "operations": [wire.operation_info_to_wire(info) for info in parsed_list]
    } == listing

    running_state: JsonObject = {
        "operationId": "abc",
        "operation": "wait",
        "target": {"product": "p", "workspace": "w"},
        "install": "0" * 16,
        "release": "0.1.0",
        "status": "running",
        "startedAt": "2026-01-01T00:00:00+00:00",
        "lastProgress": None,
        "interruptedReason": None,
    }
    assert (
        wire.operation_state_to_wire(wire.parse_operation_state(running_state))
        == running_state
    )
    interrupted_state: JsonObject = dict(
        running_state, status="interrupted", interruptedReason="operation-cancelled"
    )
    assert (
        wire.operation_state_to_wire(wire.parse_operation_state(interrupted_state))
        == interrupted_state
    )

    progress: JsonObject = {
        "operationId": "abc",
        "seq": 1,
        "message": "m",
        "data": {"n": 1},
    }
    assert wire.progress_event_to_wire(wire.parse_progress_event(progress)) == progress
    progress_nodata: JsonObject = {
        "operationId": "abc",
        "seq": 2,
        "message": "m",
        "data": None,
    }
    assert (
        wire.progress_event_to_wire(wire.parse_progress_event(progress_nodata))
        == progress_nodata
    )

    for status in ("done", "failed", "interrupted"):
        outcome: JsonObject = {
            "operationId": "abc",
            "operation": "wait",
            "target": {"product": "p", "workspace": "w"},
            "status": status,
            "reason": None if status == "done" else "operation-failed",
            "concerns": {},
            "result": {"ok": True} if status == "done" else None,
            "startedAt": "2026-01-01T00:00:00+00:00",
            "endedAt": "2026-01-01T00:00:01+00:00",
        }
        finished: JsonObject = {"operationId": "abc", "outcome": outcome}
        assert (
            wire.finished_event_to_wire(wire.parse_finished_event(finished)) == finished
        )

    overview = _overview_sample()
    assert wire.overview_to_wire(wire.parse_overview(overview)) == overview


def test_requests_round_trip_and_defaults() -> None:
    """Handshake and call requests round-trip; params/subscribe default."""
    from finecode_hub import wire
    from finecode_hub.wire import parse_call_request  # noqa: F401

    handshake: JsonObject = {
        "apiVersion": {"major": 1, "minor": 0},
        "client": "finecode-hub",
        "clientRelease": "0.1.0",
    }
    assert wire.handshake_to_wire(wire.parse_handshake(handshake)) == handshake

    full_call: JsonObject = {
        "operation": "status",
        "target": {"product": None, "workspace": None},
        "params": {"a": 1},
        "subscribe": True,
    }
    parsed_full = wire.parse_call_request(full_call)
    assert wire.call_request_to_wire(parsed_full) == full_call

    bare_call: JsonObject = {
        "operation": "status",
        "target": {"product": None, "workspace": None},
    }
    parsed_bare = wire.parse_call_request(bare_call)
    assert len(parsed_bare.params) == 0
    assert parsed_bare.subscribe is False


def test_parse_ignores_unknown_fields() -> None:
    """Unknown keys at every level are ignored and never serialized back."""
    from finecode_hub import wire

    reply = _handshake_reply_sample()
    reply["futureField"] = {"nested": [1, 2, 3]}
    reply["install"] = {
        **typing.cast(JsonObject, reply["install"]),
        "futureField": "x",
    }
    reply["apiVersion"] = {
        **typing.cast(JsonObject, reply["apiVersion"]),
        "futureField": 1,
    }
    parsed = wire.parse_handshake_reply(reply)
    assert wire.handshake_reply_to_wire(parsed) == _handshake_reply_sample()

    overview = _overview_sample()
    overview["futureField"] = 1
    overview["install"] = {
        **typing.cast(JsonObject, overview["install"]),
        "futureField": "x",
    }
    parsed_overview = wire.parse_overview(overview)
    assert wire.overview_to_wire(parsed_overview) == _overview_sample()


def test_parse_rejects_wrong_types_and_values() -> None:
    """Missing keys, mistyped values and unknown closed-set values fail."""
    from finecode_hub import wire
    from finecode_hub.wire import WireError  # noqa: F401

    with pytest.raises(WireError):
        _ = wire.parse_handshake_reply({"release": "0.1.0"})
    with pytest.raises(WireError):
        _ = wire.parse_handshake_reply(
            {"apiVersion": "1.0", "release": "x", "install": {}}
        )
    with pytest.raises(WireError):
        _ = wire.parse_handshake_reply(
            {
                "apiVersion": {"major": True, "minor": 0},
                "release": "x",
                "install": _install(),
            }
        )
    with pytest.raises(WireError):
        _ = wire.parse_call_result({"kind": "unknown-kind"})
    bad_state: JsonObject = {
        "operationId": "abc",
        "operation": "wait",
        "target": {"product": "p", "workspace": "w"},
        "install": "0" * 16,
        "release": "0.1.0",
        "status": "paused",
        "startedAt": "t",
        "lastProgress": None,
        "interruptedReason": None,
    }
    with pytest.raises(WireError):
        _ = wire.parse_operation_state(bad_state)


def test_list_and_overview_skip_unparseable_elements() -> None:
    """Unparseable list entries, outcomes and record problems are skipped."""
    from finecode_hub import wire
    from finecode_hub.wire import parse_overview  # noqa: F401

    listing: JsonObject = {
        "operations": [
            {"name": "status", "scope": "query"},
            {"name": "future-op", "scope": "fleet"},
        ]
    }
    parsed = wire.parse_operation_list(listing)
    assert [info.name for info in parsed] == ["status"]

    overview = _overview_sample()
    skipped_outcome: JsonObject = {
        "operationId": "abc",
        "operation": "wait",
        "target": {"product": "p", "workspace": "w"},
        "status": "skipped",
        "reason": None,
        "concerns": {},
        "result": None,
        "startedAt": "t",
        "endedAt": "t",
    }
    overview["outcomes"] = [skipped_outcome]
    record_problems: JsonObject = {
        "elements": [
            {"reason": "future-reason", "message": "m", "concerns": {}},
            {
                "reason": "record-unreadable",
                "message": "Shared record is unreadable: /x",
                "concerns": {"path": "/x", "cause": "damaged", "format": 1},
            },
        ]
    }
    overview["recordProblems"] = record_problems["elements"]
    parsed_overview = wire.parse_overview(overview)
    assert parsed_overview.outcomes == ()
    assert len(parsed_overview.record_problems) == 1


def test_supported_versions_only_for_owned_products() -> None:
    """supportedHubVersions is written only for owned products, null included."""
    from finecode_hub import wire
    from finecode_hub.model import (
        API_VERSION,
        InstallRef,
        Overview,
        ProductView,
    )
    from finecode_hub.wire import overview_to_wire  # noqa: F401

    owned = ProductView(
        name="p",
        owner=InstallRef(id="0" * 16, prefix="/x", command="/c", socket="/s"),
        owned_here=True,
        supported_hub_versions=None,
    )
    foreign = ProductView(
        name="q",
        owner=InstallRef(id="f" * 16, prefix="/o", command="/o", socket="/s"),
        owned_here=False,
        supported_hub_versions=">=9",
    )
    overview = Overview(
        install=InstallRef(id="0" * 16, prefix="/x", command="/c", socket="/s"),
        release="0.1.0",
        api_version=API_VERSION,
        products=(owned, foreign),
        operations=(),
        outcomes=(),
        record_problems=(),
    )
    document = wire.overview_to_wire(overview)
    by_name = {entry["name"]: entry for entry in document["products"]}
    assert by_name["p"].get("supportedHubVersions") is None
    assert "supportedHubVersions" not in by_name["q"]


def test_overview_wire_round_trips_services_and_tolerates_absence() -> None:
    """Service views round-trip; an older server without services parses to empty."""
    from finecode_hub import wire

    overview = _overview_sample()
    overview["services"] = [
        {
            "product": "p",
            "service": "falkordb",
            "state": "running",
            "container": "svc-1",
        }
    ]
    parsed = wire.parse_overview(overview)
    assert parsed.services[0].service == "falkordb"
    assert wire.overview_to_wire(parsed) == overview
    older = _overview_sample()
    _ = older.pop("services")
    assert wire.parse_overview(older).services == ()


def test_overview_wire_round_trips_otel_on_and_url_and_tolerates_absence() -> None:
    """`otelOn` and service `url` round-trip; peers without them parse."""
    from finecode_hub import wire

    older = _overview_sample()
    parsed_older = wire.parse_overview(older)
    assert parsed_older.products[0].otel_on is False

    overview: typing.Any = _overview_sample()
    overview["products"] = [
        {**overview["products"][0], "otelOn": True},
        {**overview["products"][1], "otelOn": False},
    ]
    overview["services"] = [
        {
            "product": "p",
            "service": "otel",
            "state": "running",
            "container": "otel-1",
            "url": "http://127.0.0.1:49153",
        }
    ]
    parsed = wire.parse_overview(overview)
    assert parsed.products[0].otel_on is True
    assert parsed.products[1].otel_on is False
    assert parsed.services[0].url == "http://127.0.0.1:49153"
    assert wire.overview_to_wire(parsed) == overview

    bad: typing.Any = _overview_sample()
    bad["products"] = [{**bad["products"][0], "otelOn": "yes"}]
    assert wire.parse_overview(bad).products == ()


def test_workspace_view_round_trips_remote_migration_and_tolerates_absence() -> None:
    """remoteMigration round-trips; an older server without it parses to empty."""
    entry: JsonObject = {
        "repository": "sub",
        "state": "refused",
        "reason": "boundary-not-stopped",
        "cause": None,
        "boundaryState": "partly-stopped",
        "container": "cid-9",
        "path": None,
    }
    workspace_view: JsonObject = {
        "product": "p",
        "workspace": "main",
        "phase": "complete",
        "boundaryState": "stopped",
        "container": "cid-1",
        "foreign": [],
        "recordDisagrees": False,
        "imageId": None,
        "repoDigest": None,
        "preparedUnderDefinition": None,
        "remoteMigration": [entry],
    }
    overview = _overview_sample()
    overview["workspaces"] = [workspace_view]
    parsed = wire.parse_overview(overview)
    assert parsed.workspaces[0].remote_migration == (
        model.CloneMigrationView(
            repository="sub",
            state="refused",
            reason="boundary-not-stopped",
            cause=None,
            boundary_state="partly-stopped",
            container="cid-9",
            path=None,
        ),
    )
    assert wire.overview_to_wire(parsed) == overview
    older = _overview_sample()
    older_view: JsonObject = {
        key: value for key, value in workspace_view.items() if key != "remoteMigration"
    }
    older["workspaces"] = [older_view]
    assert wire.parse_overview(older).workspaces[0].remote_migration == ()
    direct = model.WorkspaceView(
        product="p",
        workspace="main",
        phase="complete",
        boundary_state="stopped",
        container=None,
        foreign=(),
        record_disagrees=False,
        image_id=None,
        repo_digest=None,
        prepared_under_definition=None,
        remote_migration=(),
    )
    assert direct.remote_migration == ()
