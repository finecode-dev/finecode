# docs: docs/cli.md
import os
import pathlib
import sys

import click

from finecode import logger_utils
from finecode_common import env_layout


@click.command()
@click.option(
    "--workdir", "workdir", default=None, type=str, help="Workspace root directory"
)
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
    "--wm-port-file",
    "wm_port_file",
    default=None,
    type=str,
    help="Start a dedicated WM server and write its port to this file. ",
)
def start_mcp(workdir: str | None, log_level: str, wm_port_file: str | None):
    """Start the FineCode MCP server (stdio). Connects to a running FineCode WM Server."""
    from finecode.mcp_server import server
    from finecode.wm_server.config import read_configs

    workdir_path = pathlib.Path(workdir) if workdir else pathlib.Path(os.getcwd())
    try:
        env_layout.refuse_other_workspace(workdir_path, pathlib.Path(sys.prefix))
    except env_layout.DeclarationRefused as exc:
        if exc.case == "other-workspace":
            click.echo(f"FineCode: {exc.case}: {exc.message}", err=True)
            raise SystemExit(1) from None
        raise
    wm_telemetry = read_configs.read_wm_telemetry_config(workdir_path)
    logger_utils.init_logger(
        log_name="mcp_server",
        log_level=log_level,
        stdout=False,
        otlp_endpoint=wm_telemetry.otlp_endpoint,
    )
    port_file_path = pathlib.Path(wm_port_file) if wm_port_file else None
    server.start(workdir_path, port_file=port_file_path)
