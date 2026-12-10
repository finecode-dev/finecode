# docs: docs/cli.md
import asyncio
import os
import pathlib
import sys

import click
from loguru import logger

from finecode import logger_utils
from finecode_common import env_layout, workspace_environment


def _parse_env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@click.command()
@click.option(
    "--log-level",
    "log_level",
    default="INFO",
    type=click.Choice(
        ["TRACE", "DEBUG", "INFO", "WARNING", "ERROR"], case_sensitive=False
    ),
    show_default=True,
)
@click.option(
    "--port-file",
    "port_file",
    default=None,
    type=str,
    help="Write the listening port to this file instead of the shared discovery file. "
    "Used by dedicated instances started without --shared-server.",
)
@click.option(
    "--disconnect-timeout",
    "disconnect_timeout",
    default=30,
    type=int,
    show_default=True,
    help="Seconds to wait after the last client disconnects before shutting down.",
)
@click.option(
    "--keep-alive",
    "keep_alive",
    is_flag=True,
    default=False,
    help="Never auto-stop: neither when no client connects after startup nor when "
    "the last one disconnects. For a server whose lifetime something else owns "
    "(a devcontainer, a supervisor). 'server/shutdown' still stops it.",
)
@click.option(
    "--detach",
    "detach",
    is_flag=True,
    default=False,
    help="Start the shared server as a background process and exit, doing nothing "
    "if one is already listening. Without --keep-alive it stops again once the "
    "disconnect timeout expires with nobody attached. Cannot be combined with "
    "--port-file.",
)
@click.option(
    "--wal",
    "wal_enabled",
    is_flag=True,
    default=None,
    help="Enable WM write-ahead log (WAL). Can also be enabled with FINECODE_WAL_ENABLED=1.",
)
@click.option(
    "--one-command-run",
    "one_command_run",
    is_flag=True,
    default=False,
    hidden=True,
)
@click.option(
    "--environment-applied",
    "environment_applied",
    is_flag=True,
    default=False,
    hidden=True,
)
def start_wm_server(
    log_level: str,
    port_file: str | None,
    disconnect_timeout: int,
    keep_alive: bool,
    detach: bool,
    wal_enabled: bool | None,
    one_command_run: bool,
    environment_applied: bool,
):
    """Start the FineCode WM Server standalone (TCP JSON-RPC).

    Runs in the foreground and auto-stops once the last client disconnects,
    unless --keep-alive is given. With --detach, the same server is spawned as
    a background process instead and this command returns.
    """
    from finecode.wm_server import wal, wm_lifecycle, wm_server
    from finecode.wm_server.config import read_configs

    # A removal marker names this workspace: refuse before the logger or
    # any file is created. Read-only commands never reach this check.
    try:
        env_layout.refuse_wm_start_if_removing(pathlib.Path(sys.prefix))
    except env_layout.DeclarationRefused as exc:
        click.echo(f"FineCode: {exc.case}: {exc.message}", err=True)
        raise SystemExit(1) from None

    workspace_root = pathlib.Path.cwd()

    if detach and port_file is not None:
        raise click.UsageError("--detach cannot be combined with --port-file.")
    if detach and one_command_run:
        raise click.UsageError("--detach cannot be combined with --one-command-run.")

    interpreter_ref = env_layout.workspace_of_interpreter(pathlib.Path(sys.prefix))
    if interpreter_ref is not None and not environment_applied and not detach:
        try:
            defined_environment = workspace_environment.build_workspace_environment(
                interpreter_ref.wrapper
            )
        except workspace_environment.WorkspaceEnvironmentRefused as exc:
            click.echo(
                f"FineCode: workspace-environment: {exc.variable}: {exc.reason}",
                err=True,
            )
            raise SystemExit(1) from None
        orig_argv = getattr(sys, "orig_argv", None)
        if orig_argv:
            argv = [*orig_argv, "--environment-applied"]
        else:
            argv = [sys.executable, *sys.argv, "--environment-applied"]
        os.execve(sys.executable, argv, defined_environment)

    if detach:
        # --port-file addresses a dedicated instance, which is started by the
        # client that owns it and found through that file rather than through
        # discovery. There is nothing for "already listening" to mean here.
        # (The --detach/--port-file combination was validated above, before
        # the serving-path re-exec, so CliRunner validation stays pure.)
        try:
            wm_lifecycle.ensure_running(
                workspace_root,
                log_level=log_level,
                keep_alive=keep_alive,
                disconnect_timeout=disconnect_timeout,
                wal_enabled=bool(wal_enabled),
            )
        except workspace_environment.WorkspaceEnvironmentRefused as exc:
            click.echo(
                f"FineCode: workspace-environment: {exc.variable}: {exc.reason}",
                err=True,
            )
            raise SystemExit(1) from None
        if not wm_lifecycle.is_running():
            # Not reachable is not the same as failed: a cold start can take
            # longer than the poll, and the server that follows is the one the
            # next client will attach to.
            raise click.ClickException(
                "FineCode WM server was not reachable within "
                f"{wm_lifecycle.STARTUP_READY_TIMEOUT_SECONDS}s; it may still be "
                f"starting. See {wm_lifecycle.startup_stderr_log_path()}."
            )
        return

    wm_logging = read_configs.read_wm_logging_config(workspace_root)
    wm_telemetry = read_configs.read_wm_telemetry_config(workspace_root)
    log_file_path = logger_utils.init_logger(
        log_name="wm_server",
        log_level=log_level,
        stdout=False,
        log_groups=wm_logging.log_groups,
        workspace_path=workspace_root,
        otlp_endpoint=wm_telemetry.otlp_endpoint,
    )
    wm_server._log_file_path = log_file_path
    if interpreter_ref is None:
        try:
            user_tomllib = env_layout._load_tomllib(str(workspace_root))
            with open(
                workspace_root / "finecode-workspace-user.toml", "rb"
            ) as user_handle:
                user_doc = user_tomllib.load(user_handle)
        except (OSError, ValueError, env_layout.DeclarationRefused):
            user_doc: dict[str, object] = {}
        present_tables = [
            key for key in ("environment", "installations") if key in user_doc
        ]
        if present_tables:
            logger.warning(
                "finecode-workspace-user.toml holds "
                f"{', '.join(present_tables)} but this workspace is unmanaged; "
                "they apply only in a managed workspace"
            )
    port_file_path = pathlib.Path(port_file) if port_file else None

    wm_wal = read_configs.read_wm_wal_config(workspace_root)
    env_wal_enabled = _parse_env_bool("FINECODE_WAL_ENABLED", wm_wal.enabled)
    final_wal_enabled = wal_enabled if wal_enabled is not None else env_wal_enabled

    wal_config = wal.WalConfig(
        enabled=final_wal_enabled,
    )

    asyncio.run(
        wm_server.start_standalone(
            port_file=port_file_path,
            disconnect_timeout=disconnect_timeout,
            wal_config=wal_config,
            otlp_endpoint=wm_telemetry.otlp_endpoint,
            keep_alive=keep_alive,
            one_command_run=one_command_run,
        )
    )
