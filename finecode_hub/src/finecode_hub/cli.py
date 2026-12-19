"""Command-line client for the Hub API (Part 1, D11 delegated choices)."""

from __future__ import annotations

import argparse
import asyncio
import collections.abc
import contextlib
import json
import shlex
import sys
import typing
from pathlib import PurePosixPath

from finecode_jsonrpc import JsonObject

from . import __version__, model, wire
from .client import HubClient, ServerReleaseMismatch, ensure_server
from .errors import HubRefusal
from .model import API_VERSION
from .paths import HubPaths
from .products import api as products_api
from .products.records import (
    CredentialRef,
    CredentialRefKind,
    FetchedSourceJson,
    HostFileSourceJson,
    Source,
    SourceKind,
)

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
    propose = sub.add_parser(
        "propose", help="Show what registering a product would record."
    )
    _add_source_arguments(propose)
    _ = propose.add_argument(
        "--layout-root", required=True, help="the layout root to register at"
    )
    _add_credential_arguments(propose)
    register = sub.add_parser("register", help="Register a product from a proposal.")
    _ = register.add_argument("name", nargs="?", help="the product to register")
    _add_source_arguments(register)
    _ = register.add_argument(
        "--layout-root", required=True, help="the layout root to register at"
    )
    _add_credential_arguments(register)
    _ = register.add_argument(
        "--accept-proposed-credentials",
        action="store_true",
        help="confirm the credential references the proposal shows",
    )
    _ = register.add_argument(
        "--templates-dir", default=None, help="the templates host directory"
    )
    _ = register.add_argument(
        "--use-existing-store",
        action="append",
        default=None,
        metavar="REPO",
        help="use the store already at the repository's path (repeatable)",
    )
    _ = register.add_argument(
        "--confirm-digest",
        default=None,
        help="confirm the shown definition digest without a prompt",
    )
    reconfirm = sub.add_parser(
        "reconfirm", help="Re-confirm a product at its recorded layout root."
    )
    _ = reconfirm.add_argument("name", nargs="?", help="the product to re-confirm")
    _add_source_arguments(reconfirm)
    _ = reconfirm.add_argument(
        "--layout-root",
        required=True,
        help="the layout root to propose against (the recorded one is used)",
    )
    _add_credential_arguments(reconfirm)
    _ = reconfirm.add_argument(
        "--accept-proposed-credentials",
        action="store_true",
        help="confirm the credential references the proposal shows",
    )
    _ = reconfirm.add_argument(
        "--templates-dir", default=None, help="the templates host directory"
    )
    _ = reconfirm.add_argument(
        "--use-existing-store",
        action="append",
        default=None,
        metavar="REPO",
        help="use the store already at the repository's path (repeatable)",
    )
    _ = reconfirm.add_argument(
        "--confirm-digest",
        default=None,
        help="confirm the shown definition digest without a prompt",
    )
    credentials = sub.add_parser(
        "credentials", help="Replace a product's credential references."
    )
    _ = credentials.add_argument("name", nargs="?", help="the product to change")
    _add_credential_arguments(credentials, required=True)
    supported_range = sub.add_parser(
        "range", help="Record a product's supported Hub versions."
    )
    _ = supported_range.add_argument("name", nargs="?", help="the product to change")
    _ = supported_range.add_argument("specifier", help="a version specifier set")
    move = sub.add_parser(
        "move-ownership", help="Move a product's ownership to this install."
    )
    _ = move.add_argument("name", nargs="?", help="the product to move")
    otel = sub.add_parser("otel", help="Turn a product's otel setting on or off.")
    otel_sub = otel.add_subparsers(dest="otel_command", required=True)
    otel_on_parser = otel_sub.add_parser("on", help="Turn otel on for a product.")
    _ = otel_on_parser.add_argument("name", nargs="?", help="the product")
    otel_off_parser = otel_sub.add_parser("off", help="Turn otel off for a product.")
    _ = otel_off_parser.add_argument("name", nargs="?", help="the product")
    unregister = sub.add_parser("unregister", help="Unregister a product.")
    _ = unregister.add_argument("name", nargs="?", help="the product to remove")
    start = sub.add_parser("start", help="Start one workspace's container.")
    _ = start.add_argument("target_args", nargs="*", help="[PRODUCT] WORKSPACE")
    stop = sub.add_parser("stop", help="Stop one workspace's container.")
    _ = stop.add_argument("target_args", nargs="*", help="[PRODUCT] WORKSPACE")
    recreate = sub.add_parser(
        "recreate", help="Recreate one workspace's container (loses its layer)."
    )
    _ = recreate.add_argument("target_args", nargs="*", help="[PRODUCT] WORKSPACE")
    _ = recreate.add_argument(
        "--yes", action="store_true", help="acknowledge the layer loss without asking"
    )
    migrate = sub.add_parser(
        "migrate-remote", help="Rename one workspace's clones' hub remote to store."
    )
    _ = migrate.add_argument("target_args", nargs="*", help="[PRODUCT] WORKSPACE")
    _ = migrate.add_argument(
        "--all",
        action="store_true",
        help="migrate every registered workspace of the product, one call each",
    )
    services = sub.add_parser("services", help="Start or stop a product's services.")
    services_sub = services.add_subparsers(dest="services_command", required=True)
    services_start = services_sub.add_parser(
        "start", help="Start a product's services."
    )
    _ = services_start.add_argument("name", nargs="?", help="the product")
    _ = services_start.add_argument(
        "--service",
        action="append",
        default=None,
        metavar="NAME",
        help="a service to start (repeatable)",
    )
    services_stop = services_sub.add_parser("stop", help="Stop a product's services.")
    _ = services_stop.add_argument("name", nargs="?", help="the product")
    _ = services_stop.add_argument(
        "--service",
        action="append",
        default=None,
        metavar="NAME",
        help="a service to stop (repeatable)",
    )
    propose_layout = sub.add_parser(
        "propose-layout", help="Show existing wrappers without a Hub record."
    )
    _ = propose_layout.add_argument("name", nargs="?", help="the product to list")
    _ = propose_layout.add_argument(
        "--layout-root", required=True, help="the layout root to list under"
    )
    return parser


def _print_json(payload: typing.Any) -> None:
    print(json.dumps(payload, sort_keys=True))


def _credential_type(text: str) -> CredentialRef:
    kind_text, colon, rest = text.partition(":")
    prefix, equals, value = rest.partition("=")
    if not colon or not equals or not kind_text or not prefix or not value:
        raise argparse.ArgumentTypeError(
            f"credential must be KIND:PREFIX=VALUE, got {text!r}"
        )
    try:
        kind = CredentialRefKind(kind_text)
    except ValueError:
        kinds = ", ".join(sorted(item.value for item in CredentialRefKind))
        raise argparse.ArgumentTypeError(
            f"unknown credential kind {kind_text!r} (expected one of: {kinds})"
        ) from None
    return CredentialRef(kind=kind, prefix=prefix, value=value)


def _add_source_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    _ = group.add_argument("--url", default=None, help="the primary repository URL")
    _ = group.add_argument(
        "--file", default=None, help="a host file holding the definition"
    )
    _ = parser.add_argument(
        "--ref", default=None, help="the branch or tag to propose (default branch)"
    )


def _add_credential_arguments(
    parser: argparse.ArgumentParser, *, required: bool = False
) -> None:
    _ = parser.add_argument(
        "--credential",
        action="append",
        default=None,
        required=required,
        metavar="KIND:PREFIX=VALUE",
        type=_credential_type,
        help="a credential reference (repeatable)",
    )


class _UsageError(Exception):
    """A caller error: message to stderr, exit 2."""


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
                f"product {product.name} otel {'on' if product.otel_on else 'off'} "
                f"owner {owner.id} ({owner.prefix}) owned here"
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
        if outcome.operation == "start" and outcome.result is not None:
            raw_services = outcome.result.get("services")
            if isinstance(raw_services, list):
                for report in raw_services:
                    if isinstance(report, dict) and report.get("outcome") == "failed":
                        print(
                            f"  service {report.get('service')} failed: "
                            f"{report.get('detail') or ''}"
                        )
    for problem in overview.record_problems:
        print(f"record problem {problem.reason.value} {problem.message}")
    for view in overview.workspaces:
        print(
            f"workspace {view.product}/{view.workspace} {view.boundary_state} "
            f"container {view.container or '-'}"
        )
        if view.foreign:
            print(f"  foreign: {', '.join(view.foreign)}")
        if view.record_disagrees:
            print("  record disagrees")
        for migration in view.remote_migration:
            line = f"  remote migration {migration.repository}: {migration.state}"
            if migration.reason:
                line += f" {migration.reason}"
            if migration.cause:
                line += f" cause={migration.cause}"
            print(line)
        if view.remote_migration:
            print(f"  finecode-hub migrate-remote {view.product} {view.workspace}")
        if view.repo_digest:
            print(f"  image {view.repo_digest}")
        if view.prepared_under_definition:
            print("  prepared under an older definition")
    for view in overview.services:
        line = (
            f"service {view.product}/{view.service} {view.state} "
            f"container {view.container or '-'}"
        )
        if view.url is not None:
            line = f"{line} {view.url}"
        print(line)
    for wrapper in overview.unregistered_wrappers:
        print(f"unregistered wrapper {wrapper.product} {wrapper.path}")
    for made in overview.made_paths:
        print(
            f"made path {made.path} workspace {made.product}/{made.workspace} "
            f"operation {made.operation_id} ({made.phase})"
        )


def _print_service_report(report: typing.Any) -> None:
    if not isinstance(report, dict):
        return
    line = (
        f"service {report.get('service')} {report.get('outcome')} "
        f"{report.get('state')} {report.get('container') or '-'}"
    )
    detail = report.get("detail")
    if detail:
        line = f"{line} {detail}"
    print(line)


def _print_service_reports(result: dict[str, typing.Any]) -> None:
    raw_services = result.get("services")
    if isinstance(raw_services, list):
        for report in raw_services:
            _print_service_report(report)
    forwarder = result.get("forwarder")
    if isinstance(forwarder, dict):
        _print_service_report(forwarder)
    refreshed = result.get("forwarders")
    if isinstance(refreshed, list):
        for report in refreshed:
            if isinstance(report, dict):
                print(
                    f"forwarder {report.get('workspace')} {report.get('outcome')} "
                    f"{report.get('state')} {report.get('container') or '-'}"
                )


async def _cmd_services(
    paths: HubPaths,
    command: collections.abc.Sequence[str] | None,
    release: str,
    *,
    action: str,
    name: str | None,
    services: list[str] | None,
) -> dict[str, typing.Any]:
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        product = await _resolve_product(client, name)
        if action == "start":
            result = await client.start_services(product, services)
        else:
            result = await client.stop_services(product, services)
        return typing.cast(dict[str, typing.Any], result)
    finally:
        await client.close()


def _source_from_args(args: argparse.Namespace) -> Source:
    if args.url is not None:
        return Source(kind=SourceKind.FETCHED, url=args.url, path=None, ref=args.ref)
    return Source(kind=SourceKind.HOST_FILE, url=None, path=args.file, ref=args.ref)


async def _resolve_product(client: HubClient, name: str | None) -> str:
    """The named product, or the only registered one (AC9)."""
    if name is not None:
        return name
    overview = await client.overview()
    names = sorted(product.name for product in overview.products)
    if len(names) == 1:
        return names[0]
    if not names:
        raise _UsageError("no product is registered; pass NAME explicitly")
    raise _UsageError(
        f"several products are registered ({', '.join(names)}); pass NAME explicitly"
    )


def _print_proposal_human(proposal: products_api.ProposalJson) -> None:
    source = proposal["source"]
    if source["kind"] == "fetched":
        fetched = typing.cast(FetchedSourceJson, source)
        print(
            f"source fetched {fetched['url']} (ref {fetched.get('ref') or 'default'})"
        )
    else:
        host_file = typing.cast(HostFileSourceJson, source)
        print(
            f"source host-file {host_file['path']} "
            f"(ref {host_file.get('ref') or 'default'})"
        )
    print(f"commit {proposal['commit']}")
    print(f"definition {proposal['definitionDigest']}")
    print("repositories:")
    for repository in proposal["definition"]["repositories"]:
        optional = " (optional)" if repository["optional"] else ""
        print(f"  {repository['path']} {repository['url']}{optional}")
    for entry in proposal["definition"]["personal_files"]:
        print(f"personal file: {entry}")
    for entry in proposal["definition"].get("home_files", []):
        print(f"home file: {entry}")
    for entry in proposal["definition"]["templates"]:
        print(f"template: {entry}")
    for command in proposal["definition"]["setup"]:
        print(f"setup: {' '.join(command)}")
    container = proposal["definition"].get("container")
    if container is not None:
        print(f"image: {container['image']}")
        print(
            f"user: {container['user'] if container['user'] is not None else 'image default'}"
        )
        for capability in container["capabilities"]:
            print(f"capability: {capability}")
        for command in container["prepare"]:
            print(f"prepare: {shlex.join(command)}")
        for command in container["start"]:
            print(f"start: {shlex.join(command)}")
    if proposal["unknownKeys"]:
        print(f"unknown keys: {', '.join(proposal['unknownKeys'])}")
    for credential in proposal["credentials"]:
        print(
            f"credential {credential['kind']} {credential['prefix']} "
            f"{credential['value']}"
        )
    for store in proposal["existingStores"]:
        owned = (
            f" (owned by {store['ownedByProduct']})"
            if store["ownedByProduct"] is not None
            else ""
        )
        print(
            f"existing store {store['repository']} {store['state']}{owned}: "
            f"{store['path']['value'] if isinstance(store['path'], dict) else store['path']}"
        )
    print(f"layout root exists: {'yes' if proposal['layoutRootExists'] else 'no'}")


def _print_registration_human(result: products_api.RegistrationResultJson) -> None:
    print(f"layout root {result['layoutRoot']}")
    print(f"commit {result['commit']}")
    for store in result["stores"]:
        reason = f" ({store['reason']})" if store["reason"] else ""
        print(f"store {store['repository']} {store['status']}{reason}")


def _print_unregister_human(result: products_api.UnregisterResultJson) -> None:
    for removed in result["removed"]:
        print(f"removed {removed}")


def _print_layout_proposal_human(proposal: products_api.LayoutProposalJson) -> None:
    for name in proposal["wrappersWithoutRecord"]:
        value = name["value"] if isinstance(name, dict) else name
        print(f"wrapper without record: {value}")
    for label in ("completeness", "ownership"):
        entry = proposal[label]
        if entry is not None:
            print(f"{label}: {entry['value'] if isinstance(entry, dict) else entry}")


async def _cmd_propose(
    paths: HubPaths,
    command: collections.abc.Sequence[str] | None,
    release: str,
    *,
    source: Source,
    layout_root: str,
    credentials: list[CredentialRef],
) -> products_api.ProposalJson:
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        return await client.propose_registration(source, layout_root, credentials)
    finally:
        await client.close()


async def _cmd_propose_layout(
    paths: HubPaths,
    command: collections.abc.Sequence[str] | None,
    release: str,
    *,
    layout_root: str,
    product: str | None,
) -> tuple[str, products_api.LayoutProposalJson]:
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        resolved = await _resolve_product(client, product)
        return resolved, await client.propose_layout(layout_root, resolved)
    finally:
        await client.close()


def _confirm_by_digest_or_prompt(
    digest: str, confirm_digest: str | None, operation: str, what: str
) -> str | None:
    """The confirmed digest, or None when the user declines or errs.

    A terminal prompt confirms interactively; without a terminal only an
    explicit digest confirms. A mismatching digest or a declined prompt
    prints why and confirms nothing.
    """
    if confirm_digest is not None:
        if confirm_digest != digest:
            print(
                f"{operation} refused: --confirm-digest names another definition",
                file=sys.stderr,
            )
            return None
        return digest
    stdin = sys.stdin
    if not stdin.isatty():
        raise _UsageError(
            f"{operation} needs a terminal to confirm or --confirm-digest DIGEST"
        )
    print(f"Confirm {what} (digest {digest})? [y/N] ", end="", file=sys.stderr)
    answer = stdin.readline()
    if answer.strip().lower() not in ("y", "yes"):
        print(f"{operation} aborted", file=sys.stderr)
        return None
    return digest


async def _cmd_register_or_reconfirm(
    paths: HubPaths,
    command: collections.abc.Sequence[str] | None,
    release: str,
    *,
    operation: str,
    name: str | None,
    source: Source,
    layout_root: str,
    credentials: list[CredentialRef],
    accept_proposed: bool,
    templates_dir: str | None,
    existing_stores: list[str],
    confirm_digest: str | None,
    as_json: bool,
) -> products_api.RegistrationResultJson | None:
    """Propose, confirm by prompt or digest, and follow the operation."""
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        product = await _resolve_product(client, name)
        proposal = await client.propose_registration(source, layout_root, credentials)
        if as_json:
            _print_json(proposal)
        else:
            _print_proposal_human(proposal)
        digest = proposal["definitionDigest"]
        confirmed_digest = _confirm_by_digest_or_prompt(
            digest, confirm_digest, operation, f"{product}"
        )
        if confirmed_digest is None:
            return None
        if accept_proposed:
            seen = {(ref.kind, ref.prefix, ref.value) for ref in credentials}
            for shown in proposal["credentials"]:
                candidate = CredentialRef(
                    kind=CredentialRefKind(shown["kind"]),
                    prefix=shown["prefix"],
                    value=shown["value"],
                )
                if (candidate.kind, candidate.prefix, candidate.value) not in seen:
                    credentials.append(candidate)
                    seen.add((candidate.kind, candidate.prefix, candidate.value))
        confirmed = products_api.ConfirmedRegistration(
            # A re-confirmation sends no layout root: the server records at
            # the recorded one (the client omits the field on the wire).
            layout_root=layout_root if operation == "register_product" else "",
            source=source,
            commit=proposal["commit"],
            definition_digest=digest,
            credentials=tuple(credentials),
            templates_host_dir=templates_dir,
            existing_stores=tuple(PurePosixPath(entry) for entry in existing_stores),
        )
        if operation == "register_product":
            return await client.register_product(product, confirmed)
        return await client.reconfirm_product(product, confirmed)
    finally:
        await client.close()


async def _cmd_credentials(
    paths: HubPaths,
    command: collections.abc.Sequence[str] | None,
    release: str,
    *,
    name: str | None,
    credentials: list[CredentialRef],
) -> None:
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        product = await _resolve_product(client, name)
        await client.set_credentials(product, credentials)
    finally:
        await client.close()


async def _cmd_range(
    paths: HubPaths,
    command: collections.abc.Sequence[str] | None,
    release: str,
    *,
    name: str | None,
    specifier: str,
) -> None:
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        product = await _resolve_product(client, name)
        await client.record_supported_range(product, specifier)
    finally:
        await client.close()


async def _cmd_move_ownership(
    paths: HubPaths,
    command: collections.abc.Sequence[str] | None,
    release: str,
    *,
    name: str | None,
) -> None:
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        product = await _resolve_product(client, name)
        await client.move_ownership(product)
    finally:
        await client.close()


async def _cmd_otel(
    paths: HubPaths,
    command: collections.abc.Sequence[str] | None,
    release: str,
    *,
    name: str | None,
    on: bool,
) -> dict[str, typing.Any]:
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        product = await _resolve_product(client, name)
        result = await client.set_otel(product, on)
        return {"product": product, **typing.cast(dict[str, typing.Any], result)}
    finally:
        await client.close()


async def _cmd_unregister(
    paths: HubPaths,
    command: collections.abc.Sequence[str] | None,
    release: str,
    *,
    name: str | None,
) -> products_api.UnregisterResultJson:
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        product = await _resolve_product(client, name)
        return await client.unregister_product(product)
    finally:
        await client.close()


def _confirm_recreate(product: str, workspace: str) -> None:
    warning = (
        "recreate loses the container layer of "
        f"{product}/{workspace} (everything written only in the layer)"
    )
    if not sys.stdin.isatty():
        raise _UsageError(f"{warning}; pass --yes to acknowledge")
    answer = input(f"{warning}. Type 'yes' to continue: ")
    if answer.strip() != "yes":
        raise _UsageError("recreate not confirmed")


def _migration_clone_line(workspace: str | None, entry: typing.Any) -> str:
    if not isinstance(entry, dict):
        return str(entry)
    where = f"{workspace} " if workspace else ""
    line = f"remote migration {where}{entry.get('repository')}: {entry.get('state')}"
    if entry.get("reason"):
        line += f" {entry['reason']}"
    if entry.get("cause"):
        line += f" cause={entry['cause']}"
    return line


async def _cmd_migrate_remote(
    paths: HubPaths,
    command: collections.abc.Sequence[str] | None,
    release: str,
    *,
    target_args: collections.abc.Sequence[str],
    all_workspaces: bool,
) -> list[tuple[str, dict[str, typing.Any] | None, HubRefusal | None]]:
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        targets: list[tuple[str, str]] = []
        if all_workspaces:
            if len(target_args) > 1:
                raise _UsageError(
                    "migrate-remote --all takes [PRODUCT], not a workspace"
                )
            product = await _resolve_product(
                client, target_args[0] if target_args else None
            )
            overview = await client.overview()
            targets = [
                (product, view.workspace)
                for view in overview.workspaces
                if view.product == product
            ]
        else:
            if len(target_args) == 1:
                product_name: str | None = None
                workspace = target_args[0]
            elif len(target_args) == 2:
                product_name, workspace = target_args[0], target_args[1]
            else:
                raise _UsageError("expected [PRODUCT] WORKSPACE")
            product = await _resolve_product(client, product_name)
            targets = [(product, workspace)]
        outcomes: list[tuple[str, dict[str, typing.Any] | None, HubRefusal | None]] = []
        for product_name, workspace in targets:
            try:
                result = await client.migrate_remote(product_name, workspace)
            except HubRefusal as exc:
                outcomes.append((workspace, None, exc))
            else:
                outcomes.append(
                    (workspace, typing.cast(dict[str, typing.Any], result), None)
                )
        return outcomes
    finally:
        await client.close()


async def _cmd_boundary(
    paths: HubPaths,
    command: collections.abc.Sequence[str] | None,
    release: str,
    *,
    operation: str,
    target_args: collections.abc.Sequence[str],
    yes: bool,
) -> dict[str, typing.Any]:
    client = await ensure_server(paths, release=release, server_command=command)
    try:
        if len(target_args) == 1:
            product_name: str | None = None
            workspace = target_args[0]
        elif len(target_args) == 2:
            product_name, workspace = target_args[0], target_args[1]
        else:
            raise _UsageError("expected [PRODUCT] WORKSPACE")
        product = await _resolve_product(client, product_name)
        if operation == "recreate":
            if not yes:
                _confirm_recreate(product, workspace)
            result = await client.recreate(
                product, workspace, layer_loss_acknowledged=True
            )
        elif operation == "start":
            result = await client.start(product, workspace)
        else:
            result = await client.stop(product, workspace)
        return typing.cast(dict[str, typing.Any], result)
    finally:
        await client.close()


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
    if args.command == "services":
        try:
            result = _run_blocking(
                _cmd_services(
                    hub_paths,
                    server_command,
                    release,
                    action=args.services_command,
                    name=args.name,
                    services=list(args.service) if args.service else None,
                )
            )
        except _UsageError as exc:
            print(f"finecode-hub: error: {exc}", file=sys.stderr)
            return _EXIT_USAGE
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
            _print_json(result)
        else:
            _print_service_reports(result)
        return _EXIT_OK
    if args.command == "otel":
        on = args.otel_command == "on"
        try:
            result = _run_blocking(
                _cmd_otel(
                    hub_paths,
                    server_command,
                    release,
                    name=args.name,
                    on=on,
                )
            )
        except _UsageError as exc:
            print(f"finecode-hub: error: {exc}", file=sys.stderr)
            return _EXIT_USAGE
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
            _print_json(result)
        else:
            product = str(result.get("product"))
            print(f"otel {'on' if on else 'off'} {product}")
            if on:
                print(f"finecode-hub services start {product}")
            else:
                print(
                    f"finecode-hub services stop {product} "
                    "--service otel --service jaeger"
                )
        return _EXIT_OK
    if args.command == "migrate-remote":
        try:
            outcomes = _run_blocking(
                _cmd_migrate_remote(
                    hub_paths,
                    server_command,
                    release,
                    target_args=list(args.target_args),
                    all_workspaces=bool(args.all),
                )
            )
        except _UsageError as exc:
            print(f"finecode-hub: error: {exc}", file=sys.stderr)
            return _EXIT_USAGE
        except ServerReleaseMismatch as exc:
            _print_mismatch(exc)
            return _EXIT_MISMATCH
        except HubRefusal as exc:
            if as_json:
                _print_refusal_json(exc)
            else:
                _print_refusal_human(exc)
            return _EXIT_REFUSAL
        refused = False
        for workspace, result, refusal in outcomes:
            if refusal is not None:
                refused = True
                if as_json:
                    _print_json({"workspace": workspace, "refusal": refusal.to_wire()})
                else:
                    print(f"remote migration {workspace}: {refusal.reason.value}")
            elif as_json:
                _print_json({"workspace": workspace, "result": result})
            else:
                for entry in (result or {}).get("clones") or []:
                    print(_migration_clone_line(workspace, entry))
        return _EXIT_REFUSAL if refused else _EXIT_OK
    if args.command in ("start", "stop", "recreate"):
        try:
            result = _run_blocking(
                _cmd_boundary(
                    hub_paths,
                    server_command,
                    release,
                    operation=args.command,
                    target_args=list(args.target_args),
                    yes=bool(getattr(args, "yes", False)),
                )
            )
        except _UsageError as exc:
            print(f"finecode-hub: error: {exc}", file=sys.stderr)
            return _EXIT_USAGE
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
            _print_json(result)
        elif args.command == "start":
            print(
                f"boundary {result.get('boundaryState')} container {result.get('container')}"
            )
            _print_service_reports(result)
            for entry in result.get("remoteMigration") or []:
                print(_migration_clone_line(None, entry))
            for report in result.get("startCommands") or []:
                command_text = " ".join(
                    str(part) for part in report.get("command") or []
                )
                print(
                    f"start command {command_text}: {report.get('outcome')} exit={report.get('exitStatus')}"
                )
        elif args.command == "stop":
            print(f"boundary {result.get('boundaryState')}")
            _print_service_reports(result)
        else:
            print(
                f"boundary {result.get('boundaryState')} container {result.get('container')}"
            )
        return _EXIT_OK
    if args.command == "propose":
        try:
            result = _run_blocking(
                _cmd_propose(
                    hub_paths,
                    server_command,
                    release,
                    source=_source_from_args(args),
                    layout_root=args.layout_root,
                    credentials=list(args.credential or []),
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
        if as_json:
            _print_json(result)
        else:
            _print_proposal_human(result)
        return _EXIT_OK
    if args.command in ("register", "reconfirm"):
        operation = (
            "register_product" if args.command == "register" else "reconfirm_product"
        )
        try:
            result = _run_blocking(
                _cmd_register_or_reconfirm(
                    hub_paths,
                    server_command,
                    release,
                    operation=operation,
                    name=args.name,
                    source=_source_from_args(args),
                    layout_root=args.layout_root,
                    credentials=list(args.credential or []),
                    accept_proposed=args.accept_proposed_credentials,
                    templates_dir=args.templates_dir,
                    existing_stores=list(args.use_existing_store or []),
                    confirm_digest=args.confirm_digest,
                    as_json=as_json,
                )
            )
        except _UsageError as exc:
            print(f"finecode-hub: error: {exc}", file=sys.stderr)
            return _EXIT_USAGE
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
                f"{operation} continues on the server",
                file=sys.stderr,
            )
            return _EXIT_INTERRUPTED
        if result is None:
            return _EXIT_REFUSAL
        if as_json:
            _print_json(result)
        else:
            _print_registration_human(result)
        return _EXIT_OK
    if args.command == "credentials":
        try:
            _run_blocking(
                _cmd_credentials(
                    hub_paths,
                    server_command,
                    release,
                    name=args.name,
                    credentials=list(args.credential or []),
                )
            )
        except _UsageError as exc:
            print(f"finecode-hub: error: {exc}", file=sys.stderr)
            return _EXIT_USAGE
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
            print("credentials updated")
        return _EXIT_OK
    if args.command == "range":
        try:
            _run_blocking(
                _cmd_range(
                    hub_paths,
                    server_command,
                    release,
                    name=args.name,
                    specifier=args.specifier,
                )
            )
        except _UsageError as exc:
            print(f"finecode-hub: error: {exc}", file=sys.stderr)
            return _EXIT_USAGE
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
            print("range recorded")
        return _EXIT_OK
    if args.command == "move-ownership":
        try:
            _run_blocking(
                _cmd_move_ownership(hub_paths, server_command, release, name=args.name)
            )
        except _UsageError as exc:
            print(f"finecode-hub: error: {exc}", file=sys.stderr)
            return _EXIT_USAGE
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
            print("ownership moved")
        return _EXIT_OK
    if args.command == "unregister":
        try:
            result = _run_blocking(
                _cmd_unregister(hub_paths, server_command, release, name=args.name)
            )
        except _UsageError as exc:
            print(f"finecode-hub: error: {exc}", file=sys.stderr)
            return _EXIT_USAGE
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
            _print_json(result)
        else:
            _print_unregister_human(result)
        return _EXIT_OK
    if args.command == "propose-layout":
        try:
            name, result = _run_blocking(
                _cmd_propose_layout(
                    hub_paths,
                    server_command,
                    release,
                    layout_root=args.layout_root,
                    product=args.name,
                )
            )
        except _UsageError as exc:
            print(f"finecode-hub: error: {exc}", file=sys.stderr)
            return _EXIT_USAGE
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
            _print_json({"product": name, **result})
        else:
            print(f"product {name}")
            _print_layout_proposal_human(result)
        return _EXIT_OK
    parser.print_usage(sys.stderr)
    return _EXIT_USAGE
