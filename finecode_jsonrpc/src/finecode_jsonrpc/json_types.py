"""Shared JSON value types for JSON-RPC payloads."""

from __future__ import annotations

import typing

JsonValue: typing.TypeAlias = typing.Union[
    bool, int, float, str, "list[JsonValue]", "dict[str, JsonValue]", None
]
JsonObject: typing.TypeAlias = dict[str, JsonValue]
