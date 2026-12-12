"""Test server entry: run_server with the engine-test catalogue.

Launched by the server tests with a temp state directory. The release it
reports comes from --release; the grace and the lifetime hold from flags.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from finecode_jsonrpc import JsonObject

from finecode_hub import model
from finecode_hub.api_types import OperationScope
from finecode_hub.engine import (
    OperationCatalogue,
    OperationContext,
    OperationSpec,
    run_status,
)
from finecode_hub.records import IfServerDies
from finecode_hub.server import LifetimeCondition, run_server


def _never_clear(state: model.OperationState) -> bool:
    return False


async def _wait_run(context: OperationContext, params: JsonObject) -> JsonObject:
    seconds = params.get("seconds", 0)
    await asyncio.sleep(float(seconds) if isinstance(seconds, (int, float)) else 0)
    return {"done": True}


async def _quick_run(context: OperationContext, params: JsonObject) -> JsonObject:
    return {"done": True}


def _test_catalogue() -> OperationCatalogue:
    return OperationCatalogue(
        [
            OperationSpec(
                name="wait",
                scope=OperationScope.WORKSPACE,
                time_bound_s=120.0,
                if_server_dies=IfServerDies.INTERRUPTED,
                may_clear=_never_clear,
                requires_registered_product=False,
                exempt_from_ownership=False,
                allowed_outside_version_range=False,
                initial_workspace_exclusion=False,
                run=_wait_run,
            ),
            OperationSpec(
                name="quick",
                scope=OperationScope.WORKSPACE,
                time_bound_s=60.0,
                if_server_dies=IfServerDies.INTERRUPTED,
                may_clear=_never_clear,
                requires_registered_product=False,
                exempt_from_ownership=False,
                allowed_outside_version_range=False,
                initial_workspace_exclusion=False,
                run=_quick_run,
            ),
            OperationSpec(
                name="clear",
                scope=OperationScope.WORKSPACE,
                time_bound_s=60.0,
                if_server_dies=IfServerDies.INTERRUPTED,
                may_clear=lambda state: True,
                requires_registered_product=False,
                exempt_from_ownership=False,
                allowed_outside_version_range=False,
                initial_workspace_exclusion=False,
                run=_quick_run,
            ),
            OperationSpec(
                name="status",
                scope=OperationScope.QUERY,
                time_bound_s=60.0,
                if_server_dies=IfServerDies.DISCARDED,
                may_clear=_never_clear,
                requires_registered_product=False,
                exempt_from_ownership=True,
                allowed_outside_version_range=True,
                initial_workspace_exclusion=False,
                run=run_status,
            ),
            OperationSpec(
                name="prod",
                scope=OperationScope.PRODUCT,
                time_bound_s=120.0,
                if_server_dies=IfServerDies.DISCARDED,
                may_clear=_never_clear,
                requires_registered_product=False,
                exempt_from_ownership=False,
                allowed_outside_version_range=False,
                initial_workspace_exclusion=False,
                run=_wait_run,
            ),
        ]
    )


class _HoldPath:
    def __init__(self, path: str | None) -> None:
        self._path = path

    async def keeps_alive(self) -> bool:
        return self._path is not None and Path(self._path).exists()


def main(argv: list[str] | None = None) -> int:
    from finecode_hub.paths import HubPaths, InstallIdentity

    parser = argparse.ArgumentParser(prog="serve_test_ops")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--install-prefix", required=True)
    parser.add_argument("--release", default="0.0.1")
    parser.add_argument("--idle-grace-s", type=float, default=30.0)
    parser.add_argument("--hold-path", default=None)
    args = parser.parse_args(argv)
    paths = HubPaths(
        state_dir=Path(args.state_dir),
        install=InstallIdentity.of_prefix(Path(args.install_prefix)),
    )
    lifetime: list[LifetimeCondition] = []
    if args.hold_path is not None:
        lifetime.append(_HoldPath(args.hold_path))
    return asyncio.run(
        run_server(
            paths,
            catalogue=_test_catalogue(),
            release=args.release,
            idle_grace_s=args.idle_grace_s,
            lifetime=lifetime,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
