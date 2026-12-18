"""Boundary refusal reasons and concerns round-trip over the wire."""

from __future__ import annotations

import typing

from finecode_jsonrpc import JsonValue

from finecode_hub.errors import Concerns, HubRefusal, ReasonName


def test_boundary_reasons_round_trip_with_their_concerns() -> None:
    """Every boundary reason survives a wire round trip with its concerns."""
    cases: list[tuple[ReasonName, Concerns]] = [
        (ReasonName.UNKNOWN_WORKSPACE, {"path": "/l/p/w"}),
        (ReasonName.WORKSPACE_NOT_REGISTERED, {"path": "/l/p/w"}),
        (ReasonName.WORKSPACE_REMOVED, {"path": "/l/p/w"}),
        (ReasonName.WRAPPER_MISSING, {"path": "/l/p/w"}),
        (ReasonName.ENGINE_UNOBSERVABLE, {"workspace": "main"}),
        (ReasonName.FOREIGN_BOUNDARY, {"container": "abc"}),
        (ReasonName.BOUNDARY_PARTLY_STOPPED, {"boundaryState": "paused"}),
        (
            ReasonName.BOUNDARY_OUT_OF_DATE,
            {"change": "wrapper", "path": "/l/p/other"},
        ),
        (ReasonName.BOUNDARY_NOT_STOPPED, {"boundaryState": "running"}),
        (ReasonName.STOP_FAILED, {"container": "abc", "boundaryState": "running"}),
        (ReasonName.START_FAILED, {"container": "abc", "outputTail": "boom"}),
        (ReasonName.IMAGE_UNAVAILABLE, {"image": "img:1", "outputTail": "no"}),
        (
            ReasonName.PREPARE_FAILED,
            {"command": ["sh", "-c", "x"], "exitStatus": 3, "outputTail": "out"},
        ),
        (
            ReasonName.CONTAINER_USER_MISMATCH,
            {"hostUid": 1000, "containerUid": 0, "hostGid": 1000, "containerGid": 0},
        ),
        (ReasonName.CONTAINER_LEFTOVER, {"container": "leftover"}),
        (
            ReasonName.BOUNDARY_CONTRACT_FAILED,
            {"condition": "held-covered", "path": "/l/p/main"},
        ),
        (ReasonName.CONTAINER_SETTINGS_MISSING, {"product": "finecode"}),
        (ReasonName.RECREATE_NOT_ACKNOWLEDGED, {"workspace": "main"}),
        (ReasonName.ENDPOINT_DIR_UNSAFE, {"path": "/run/x"}),
        (ReasonName.HIDDEN_PATH_UNSAFE, {"path": "/l/other/w"}),
    ]
    for reason, concerns in cases:
        refusal = HubRefusal(reason, "a message", **concerns)
        wire = refusal.to_wire()
        parsed = HubRefusal.from_wire(typing.cast(JsonValue, wire))
        assert parsed is not None, reason
        assert parsed.reason is reason
        assert parsed.message == "a message"
        assert parsed.concerns == concerns, reason


def test_boundary_concerns_are_kept_when_typed_and_dropped_otherwise() -> None:
    """Typed boundary concerns are kept; wrongly-typed ones are dropped."""
    parsed = HubRefusal.from_wire(
        {
            "reason": "operation-failed",
            "message": "m",
            "concerns": {
                "exitStatus": 1,
                "command": ["ls"],
                "container": "abc",
                "boundaryState": "running",
                "outputTail": "tail",
                "image": "img",
                "capability": "SYS_PTRACE",
                "change": "definition",
                "condition": "held-covered",
                "hostUid": 1000,
                "containerUid": 0,
                "hostGid": 1000,
                "containerGid": 0,
                "workspaces": ["main"],
                "unknownKey": "drop me",
            },
        }
    )
    assert parsed is not None
    assert "exitStatus" in parsed.concerns
    assert parsed.concerns["exitStatus"] == 1
    assert parsed.concerns.get("command") == ["ls"]
    assert "unknownKey" not in parsed.concerns

    bad = HubRefusal.from_wire(
        {
            "reason": "operation-failed",
            "message": "m",
            "concerns": {
                "exitStatus": "1",
                "command": "ls",
                "containerUid": True,
                "workspaces": "main",
                "change": "other",
                "hostUid": "1000",
            },
        }
    )
    assert bad is not None
    assert "exitStatus" not in bad.concerns
    assert "command" not in bad.concerns
    assert "containerUid" not in bad.concerns
    assert "workspaces" not in bad.concerns
    assert "change" not in bad.concerns
    assert "hostUid" not in bad.concerns


def test_service_reasons_and_concerns_round_trip() -> None:
    """Service refusal reasons and their concerns survive a wire round trip."""
    cases: list[tuple[ReasonName, Concerns]] = [
        (ReasonName.SERVICE_FAILED, {"product": "finecode", "services": ["falkordb"]}),
        (ReasonName.UNKNOWN_SERVICE, {"service": "bogus"}),
        (
            ReasonName.SERVICE_RUNNING,
            {"product": "finecode", "services": ["falkordb"], "container": "abc"},
        ),
    ]
    for reason, concerns in cases:
        refusal = HubRefusal(reason, "a message", **concerns)
        wire = refusal.to_wire()
        parsed = HubRefusal.from_wire(typing.cast(JsonValue, wire))
        assert parsed is not None, reason
        assert parsed.reason is reason
        assert parsed.concerns == concerns, reason


def test_otel_off_reason_round_trips() -> None:
    """The otel-off refusal survives a wire round trip with its concerns."""
    refusal = HubRefusal(
        ReasonName.OTEL_OFF,
        "finecode-hub otel on finecode",
        product="finecode",
        services=["otel"],
    )
    parsed = HubRefusal.from_wire(typing.cast(JsonValue, refusal.to_wire()))
    assert parsed is not None
    assert parsed.reason is ReasonName.OTEL_OFF
    assert parsed.concerns == {"product": "finecode", "services": ["otel"]}
