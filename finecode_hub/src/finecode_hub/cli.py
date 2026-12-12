"""Command-line client for the Hub API (Part 1, D11 delegated choices)."""

from __future__ import annotations

import argparse
import asyncio
import collections.abc
import contextlib
import json
import sys
import typing

from finecode_jsonrpc import JsonObject

from . import __version__, model, wire
from .client import ServerReleaseMismatch, ensure_server
from .errors import HubRefusal
from .model import API_VERSION
from .paths import HubPaths

_EXIT_OK = 0
_EXIT_REFUSAL = 1
_EXIT_USAGE = 2
_EXIT_MISMATCH = 3
_EXIT_INTERRUPTED = 130

_DETACH_HINT = "run 'finecode-hub cancel {operation_id}' to cancel it"

_HELP_EPILOG = (
    "The command reaches the install's own server and starts it on demand; "
    "'reach' never starts it. Ctrl-C in 'follow' detaches: the operation goes on. "
    "'cancel' sends the cancel. The state directory is not an interface."
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="finecode-hub",
        description=(
            "Manage all workspaces of one product from outside every boundary. "
            + _HELP_EPILOG
        ),
    )
    _ = parser.add_argument(
        "--json", action="store_true", help="print the raw API result"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    reach = sub.add_parser(
        "reach",
        help="Report how to reach this install's server without starting it.",
    )
    _ = reach.add_argument(
        "--json", action="store_true", help="print the raw API result"
    )
    status = sub.add_parser("status", help="Show the overview.")
    _ = status.add_argument(
        "--json", action="store_true", help="print the raw API result"
    )
    operations = sub.add_parser("operations", help="List the catalogue.")
    _ = operations.add_argument(
        "--json", action="store_true", help="print the raw API result"
    )
    follow = sub.add_parser(
        "follow",
        help="Subscribe to an operation; Ctrl-C detaches and the operation goes on.",
    )
    _ = follow.add_argument("operation_id")
    _ = follow.add_argument(
        "--json", action="store_true", help="print the raw API result"
    )
    cancel = sub.add_parser("cancel", help="Send the cancel for an operation.")
    _ = cancel.add_argument("operation_id")
    _ = cancel.add_argument(
        "--json", action="store_true", help="print the raw API result"
    )
    return parser


def _print_json(payload: typing.Any) -> None:
    print(json.dumps(payload, sort_keys=True))


def _print_refusal_json(exc: HubRefusal) -> None:
    _print_json(exc.to_wire())


def _print_refusal_human(exc: HubRefusal) -> None:
    concerns = exc.concerns
    detail = f" {json.dumps(concerns, sort_keys=True)}" if concerns else ""
    print(f"{exc.reason.value}: {exc.message}{detail}", file=sys.stderr)


def _print_mismatch(exc: ServerReleaseMismatch) -> None:
    print(
        f"server-release-mismatch: server runs {exc.server_release}, "
        f"client wants {exc.client_release}",
        file=sys.stderr,
    )
    if exc.operation:
        print(f"running operation: {exc.operation}", file=sys.stderr)


async def _probe_live(paths: HubPaths, client_release: str) -> str | None:
    from finecode_jsonrpc import connect_unix

    try:
        connection = await connect_unix(paths.socket_path, timeout=2.0)
    except Exception:
        return None
    try:
        result = await connection.request(
            "hub/handshake",
            typing.cast(
                JsonObject,
                {
                    "apiVersion": {
                        "major": API_VERSION.major,
                        "minor": API_VERSION.minor,
                    },
                    "client": "finecode-hub",
                    "clientRelease": client_release,
                },
            ),
            timeout=5.0,
        )
    except Exception:
        with contextlib.suppress(Exception):
            await connection.close()
        return None
    with contextlib.suppress(Exception):
        await connection.close()
    if not isinstance(result, dict):
        return None
    try:
        reply = wire.parse_handshake_reply(typing.cast(JsonObject, result))
    except wire.WireError:
        return None
    return reply.release


def _run_blocking(coro: typing.Any) -> typing.Any:
    """Drive a coroutine to completion from sync code, even on a live loop."""
    try:
        _ = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures as _futures

    with _futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _cmd_reach(paths: HubPaths, as_json: bool, client_release: str) -> int:
    live = _run_blocking(_probe_live(paths, client_release))
    install_payload = {
        "id": paths.install.id,
        "prefix": str(paths.install.prefix),
        "command": str(paths.command),
        "socket": str(paths.socket_path),
    }
    if as_json:
        _print_json(
            {
                "install": install_payload,
                "apiVersion": {"major": API_VERSION.major, "minor": API_VERSION.minor},
                "running": live is not None,
                **({"release": live} if live is not None else {}),
            }
        )
        return _EXIT_OK
    print(f"id: {paths.install.id}")
    print(f"prefix: {paths.install.prefix}")
    print(f"command: {paths.command}")
    print(f"socket: {paths.socket_path}")
    print(f"api: {API_VERSION.major}.{API_VERSION.minor}")
    if live is None:
        print("server: not running")
    else:
        print(f"server: running release {live}")
    return _EXIT_OK


async def _cmd_status(
    paths: HubPaths, command: collections.abc.Sequence[str] | None, release: str
) -> model.Overview:
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        return await client.overview()
    finally:
        await client.close()


async def _cmd_operations(
    paths: HubPaths, command: collections.abc.Sequence[str] | None, release: str
) -> tuple[model.OperationInfo, ...]:
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        return await client.list_operations()
    finally:
        await client.close()


async def _cmd_cancel(
    paths: HubPaths,
    command: collections.abc.Sequence[str] | None,
    release: str,
    operation_id: str,
) -> None:
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        await client.cancel(operation_id)
    finally:
        await client.close()


async def _cmd_follow(
    paths: HubPaths,
    command: collections.abc.Sequence[str] | None,
    release: str,
    operation_id: str,
    as_json: bool,
) -> model.FinishedEvent:
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        progress_lines: list[str] = []
        finished: asyncio.Future[model.FinishedEvent] = (
            asyncio.get_running_loop().create_future()
        )

        def _on_progress(event: model.ProgressEvent) -> None:
            line = f"progress {event.seq}: {event.message}"
            progress_lines.append(line)
            if not as_json:
                print(line)

        def _on_finished(event: model.FinishedEvent) -> None:
            if not finished.done():
                finished.set_result(event)

        state = await client.subscribe(
            operation_id, on_progress=_on_progress, on_finished=_on_finished
        )
        if not as_json:
            print(f"operation {operation_id} ({state.operation}) {state.status}")
        outcome_event = await finished
        if as_json:
            for line in progress_lines:
                print(line)
        return outcome_event
    finally:
        await client.close()


def _print_status_human(overview: model.Overview) -> None:
    for product in overview.products:
        owner = product.owner
        if product.owned_here:
            print(
                f"product {product.name} owner {owner.id} ({owner.prefix}) owned here"
            )
        else:
            print(
                f"product {product.name} owner {owner.id} ({owner.prefix}) "
                f"owned by {owner.command}"
            )
    for entry in overview.operations:
        print(f"operation {entry.operation_id} {entry.operation} {entry.status}")
    for outcome in overview.outcomes:
        print(
            f"outcome {outcome.operation_id} {outcome.operation} "
            f"{outcome.status} {outcome.reason or ''}".rstrip()
        )
    for problem in overview.record_problems:
        print(f"record problem {problem.reason.value} {problem.message}")


def main(
    argv: collections.abc.Sequence[str] | None = None,
    *,
    paths: HubPaths | None = None,
    server_command: collections.abc.Sequence[str] | None = None,
) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    as_json = False
    if "--json" in args_list:
        as_json = True
        args_list = [item for item in args_list if item != "--json"]
    parser = _build_parser()
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else _EXIT_USAGE
        return code
    hub_paths = paths if paths is not None else HubPaths.for_current_install()
    release = __version__
    if args.command == "reach":
        return _cmd_reach(hub_paths, as_json, release)
    if args.command == "operations":
        try:
            result = _run_blocking(_cmd_operations(hub_paths, server_command, release))
        except ServerReleaseMismatch as exc:
            _print_mismatch(exc)
            return _EXIT_MISMATCH
        except HubRefusal as exc:
            if as_json:
                _print_refusal_json(exc)
            else:
                _print_refusal_human(exc)
            return _EXIT_REFUSAL
        if as_json:
            _print_json(
                {"operations": [wire.operation_info_to_wire(entry) for entry in result]}
            )
        else:
            for entry in result:
                print(f"{entry.name} ({entry.scope.value})")
        return _EXIT_OK
    if args.command == "status":
        try:
            result = _run_blocking(_cmd_status(hub_paths, server_command, release))
        except ServerReleaseMismatch as exc:
            _print_mismatch(exc)
            return _EXIT_MISMATCH
        except HubRefusal as exc:
            if as_json:
                _print_refusal_json(exc)
            else:
                _print_refusal_human(exc)
            return _EXIT_REFUSAL
        if as_json:
            _print_json(wire.as_json(wire.overview_to_wire(result)))
        else:
            _print_status_human(result)
        return _EXIT_OK
    if args.command == "cancel":
        try:
            _run_blocking(
                _cmd_cancel(hub_paths, server_command, release, args.operation_id)
            )
        except ServerReleaseMismatch as exc:
            _print_mismatch(exc)
            return _EXIT_MISMATCH
        except HubRefusal as exc:
            if as_json:
                _print_refusal_json(exc)
            else:
                _print_refusal_human(exc)
            return _EXIT_REFUSAL
        if as_json:
            _print_json({})
        else:
            print(f"cancelled {args.operation_id}")
        return _EXIT_OK
    if args.command == "follow":
        try:
            outcome_event = _run_blocking(
                _cmd_follow(
                    hub_paths, server_command, release, args.operation_id, as_json
                )
            )
        except ServerReleaseMismatch as exc:
            _print_mismatch(exc)
            return _EXIT_MISMATCH
        except HubRefusal as exc:
            if as_json:
                _print_refusal_json(exc)
            else:
                _print_refusal_human(exc)
            return _EXIT_REFUSAL
        except KeyboardInterrupt:
            print(
                f"operation {args.operation_id} continues; "
                + _DETACH_HINT.format(operation_id=args.operation_id)
            )
            return _EXIT_INTERRUPTED
        if as_json:
            _print_json(wire.as_json(wire.finished_event_to_wire(outcome_event)))
        else:
            outcome = outcome_event.outcome
            print(f"outcome {outcome.status} {outcome.reason or ''}".rstrip())
        return _EXIT_OK
    parser.print_usage(sys.stderr)
    return _EXIT_USAGE
