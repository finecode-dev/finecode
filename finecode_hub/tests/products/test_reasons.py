"""New refusal reasons and concerns for product operations (Task 3.1)."""

from __future__ import annotations

import json
from types import ModuleType


def _load() -> ModuleType:
    # Deferred so the red test fails with an AttributeError on the new
    # symbol instead of a collection error.
    from finecode_hub import errors as _errors  # noqa: PLC0415

    return _errors


def test_new_reasons_round_trip_with_their_concerns() -> None:
    """Every new reason survives a wire round trip with its concerns.

    A refusal carrying a product URL, repository, layout root or format
    bound must reach the caller with the same reason and values, so the
    caller can name what was refused without parsing the message.
    """
    errors = _load()
    cases = [
        (errors.ReasonName.DEFINITION_INVALID, {"key": "repositories"}),
        (
            errors.ReasonName.DEFINITION_FORMAT_UNSUPPORTED,
            {"format": 2, "supportedFormat": 1},
        ),
        (errors.ReasonName.URL_REFUSED, {"url": "ext::sh -c id"}),
        (errors.ReasonName.LAYOUT_ROOT_UNSAFE, {"layoutRoot": "/x/state"}),
        (
            errors.ReasonName.LAYOUT_ROOT_MISMATCH,
            {"layoutRoot": "/a", "otherPath": "/b"},
        ),
        (
            errors.ReasonName.STORE_CONFLICT,
            {"path": "/l/.shared/git/x.git", "product": "p"},
        ),
        (errors.ReasonName.STAGING_CONFLICT, {"path": "/l/.shared/git"}),
        (
            errors.ReasonName.FETCH_FAILED,
            {"repository": ".", "url": "https://h/r.git", "cause": "not-found"},
        ),
        (
            errors.ReasonName.PROPOSAL_STALE,
            {"url": "https://h/r.git", "cause": "definition-changed"},
        ),
        (errors.ReasonName.CREDENTIAL_REFUSED, {"path": "/l/key"}),
        (errors.ReasonName.ALREADY_REGISTERED, {"product": "p"}),
    ]
    for reason, concerns in cases:
        refusal = errors.HubRefusal(reason, f"refused: {reason.value}", **concerns)
        parsed = errors.HubRefusal.from_wire(refusal.to_wire())
        assert parsed is not None
        assert parsed.reason == reason
        assert parsed.concerns == concerns


def test_wrong_typed_new_concern_is_dropped() -> None:
    """A mistyped concern never reaches the caller as a wrong type.

    An older or newer peer may send a concern this release does not
    understand; the refusal still parses and the known concerns survive.
    """
    errors = _load()
    refusal = errors.HubRefusal(errors.ReasonName.OPERATION_FAILED, "failed", path="/x")
    wire_form = json.loads(json.dumps(refusal.to_wire()))
    wire_form["concerns"]["url"] = 5
    parsed = errors.HubRefusal.from_wire(wire_form)
    assert parsed is not None
    assert parsed.reason == errors.ReasonName.OPERATION_FAILED
    assert parsed.concerns == {"path": "/x"}
