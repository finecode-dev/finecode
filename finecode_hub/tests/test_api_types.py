"""Wire types and refusal shape (Task 1.5)."""

from __future__ import annotations

import typing

from finecode_hub.api_types import InstallRef
from finecode_hub.errors import HubRefusal, ReasonName


def test_refusal_wire_shape() -> None:
    install: InstallRef = {
        "id": "abc",
        "prefix": "/x",
        "command": "/x/bin/finecode-hub",
        "socket": "/s",
    }
    refusal = HubRefusal(
        ReasonName.NOT_OWNER, "owned elsewhere", product="p", install=install
    ).to_wire()
    assert refusal == {
        "reason": "not-owner",
        "message": "owned elsewhere",
        "concerns": {"product": "p", "install": install},
    }


def test_refusal_fields_and_wire_form() -> None:
    """Typed refusal fields carry the reason member and wire back identically."""
    install: InstallRef = {
        "id": "abc",
        "prefix": "/x",
        "command": "/x/bin/finecode-hub",
        "socket": "/s",
    }
    exc = HubRefusal(
        ReasonName.NOT_OWNER, "owned elsewhere", product="p", install=install
    )
    assert exc.reason is ReasonName.NOT_OWNER
    assert exc.message == "owned elsewhere"
    assert exc.concerns == {"product": "p", "install": install}
    assert exc.to_wire() == {
        "reason": "not-owner",
        "message": "owned elsewhere",
        "concerns": {"product": "p", "install": install},
    }


def test_refusal_from_wire_keeps_known_concerns() -> None:
    """from_wire keeps typed known concerns and drops unknown or mistyped ones."""
    refusal = HubRefusal.from_wire(
        {
            "reason": "not-owner",
            "message": "owned elsewhere",
            "concerns": {
                "product": "p",
                "install": {
                    "id": "abc",
                    "prefix": "/x",
                    "command": "/x/bin/finecode-hub",
                    "socket": "/s",
                },
                "serverApiVersion": {"major": 1, "minor": 0},
                "limit": 7,
                "futureKey": "dropped",
                "path": 5,
                "range": {"not": "a-string"},
            },
        }
    )
    assert refusal is not None
    assert refusal.reason is ReasonName.NOT_OWNER
    assert refusal.message == "owned elsewhere"
    assert refusal.concerns.get("product") == "p"
    assert refusal.concerns.get("install") == {
        "id": "abc",
        "prefix": "/x",
        "command": "/x/bin/finecode-hub",
        "socket": "/s",
    }
    assert refusal.concerns.get("serverApiVersion") == {"major": 1, "minor": 0}
    assert refusal.concerns.get("limit") == 7
    assert "futureKey" not in refusal.concerns
    assert "path" not in refusal.concerns
    assert "range" not in refusal.concerns
    assert "limit" not in (_parsed_limit_concerns())
    assert HubRefusal.from_wire({"reason": "no-such-reason", "message": "m"}) is None
    assert HubRefusal.from_wire({"reason": "not-owner", "message": 5}) is None
    assert HubRefusal.from_wire("oops") is None
    parsed_bare = HubRefusal.from_wire({"reason": "not-owner", "message": "m"})
    assert parsed_bare is not None
    assert parsed_bare.concerns == {}
    parsed_bad_concerns = HubRefusal.from_wire(
        {"reason": "not-owner", "message": "m", "concerns": "oops"}
    )
    assert parsed_bad_concerns is not None
    assert parsed_bad_concerns.concerns == {}
    every_key: dict[str, typing.Any] = {
        "operation": "op",
        "operationId": "id-1",
        "product": "p",
        "workspace": "w",
        "path": "/p",
        "key": "k",
        "release": "0.1.0",
        "cause": "c",
        "serverRelease": "0.2.0",
        "clientRelease": "0.1.0",
        "range": None,
        "format": {"any": ["json"]},
        "clientApiVersion": {"major": 2, "minor": 1},
    }
    parsed_every = HubRefusal.from_wire(
        {"reason": "not-owner", "message": "m", "concerns": every_key}
    )
    assert parsed_every is not None
    assert dict(parsed_every.concerns) == every_key
    parsed_mistyped = HubRefusal.from_wire(
        {
            "reason": "not-owner",
            "message": "m",
            "concerns": {
                "operation": 1,
                "clientRelease": None,
                "clientApiVersion": {"major": "2", "minor": 1},
                "install": {"id": 5},
            },
        }
    )
    assert parsed_mistyped is not None
    assert parsed_mistyped.concerns == {}


def _parsed_limit_concerns() -> dict[str, object]:
    parsed = HubRefusal.from_wire(
        {
            "reason": "not-owner",
            "message": "m",
            "concerns": {"limit": True},
        }
    )
    assert parsed is not None
    return dict(parsed.concerns)
