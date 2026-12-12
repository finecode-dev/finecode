"""Test operations for engine tests (Tasks 1.7+)."""

from __future__ import annotations

import asyncio
import collections.abc

from finecode_jsonrpc import JsonObject

from finecode_hub import model
from finecode_hub.api_types import OperationScope
from finecode_hub.engine import OperationContext, OperationSpec
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.records import IfServerDies


def _never_clear(_state: model.OperationState) -> bool:
    return False


def make_spec(
    name: str,
    scope: OperationScope,
    *,
    run: (
        collections.abc.Callable[
            [OperationContext, JsonObject],
            collections.abc.Awaitable[JsonObject],
        ]
        | None
    ) = None,
    may_clear: (collections.abc.Callable[[model.OperationState], bool] | None) = None,
    requires_registered_product: bool = False,
    exempt_from_ownership: bool = False,
    allowed_outside_version_range: bool = False,
    initial_workspace_exclusion: bool = False,
    time_bound_s: float = 60.0,
    if_server_dies: IfServerDies = IfServerDies.INTERRUPTED,
) -> OperationSpec:
    async def _default_run(
        _context: OperationContext, _params: JsonObject
    ) -> JsonObject:
        return {}

    return OperationSpec(
        name=name,
        scope=scope,
        time_bound_s=time_bound_s,
        if_server_dies=if_server_dies,
        may_clear=may_clear if may_clear is not None else _never_clear,
        requires_registered_product=requires_registered_product,
        exempt_from_ownership=exempt_from_ownership,
        allowed_outside_version_range=allowed_outside_version_range,
        initial_workspace_exclusion=initial_workspace_exclusion,
        run=run if run is not None else _default_run,
    )


async def run_ok(_context: OperationContext, _params: JsonObject) -> JsonObject:
    return {"ok": True}


def make_hanging(
    gate: asyncio.Event,
) -> collections.abc.Callable[
    [OperationContext, JsonObject], collections.abc.Awaitable[JsonObject]
]:
    async def _run(_context: OperationContext, _params: JsonObject) -> JsonObject:
        await gate.wait()
        return {}

    return _run


async def run_refused(_context: OperationContext, _params: JsonObject) -> JsonObject:
    raise HubRefusal(ReasonName.OPERATION_FAILED, "boom")


async def run_broken(_context: OperationContext, _params: JsonObject) -> JsonObject:
    raise RuntimeError("boom")


async def run_progress(_context: OperationContext, _params: JsonObject) -> JsonObject:
    for step in range(1, 6):
        _context.progress(f"step {step}", {"n": step})
        await asyncio.sleep(0.05)
    return {"done": True}
