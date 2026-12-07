import pathlib
import sys

import click

from finecode_common import env_layout

from finecode.cli_app.cli import (
    bootstrap,
    dump_config,
    prepare_envs,
    reload_action,
    reload_config,
    resource_usage,
    restart_runner,
    restart_wm,
    run,
    stop_wm,
    version,
)
from finecode.lsp_server.cli import start_lsp
from finecode.mcp_server.cli import start_mcp
from finecode.wm_server.cli import start_wm_server


@click.group(invoke_without_command=True)
@click.pass_context
def cli(ctx: click.Context) -> None:
    # in a broken or foreign managed declaration every
    # FineCode process refuses before any subcommand body runs, so no log
    # file, discovery file or env action happens. Unmanaged: no output.
    try:
        env_layout.find_layout(pathlib.Path.cwd())
    except env_layout.DeclarationRefused as exc:
        click.echo(f"FineCode: {exc.case}: {exc.message}", err=True)
        raise SystemExit(1) from None
    try:
        env_layout.refuse_in_source_interpreter(pathlib.Path(sys.prefix))
    except env_layout.DeclarationRefused as exc:
        click.echo(f"FineCode: {exc.case}: {exc.message}", err=True)
        raise SystemExit(1) from None
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


cli.add_command(run)
cli.add_command(prepare_envs)
cli.add_command(bootstrap)
cli.add_command(dump_config)
cli.add_command(start_lsp)
cli.add_command(start_wm_server)
cli.add_command(start_mcp)
cli.add_command(reload_action)
cli.add_command(restart_runner)
cli.add_command(reload_config)
cli.add_command(restart_wm)
cli.add_command(stop_wm)
cli.add_command(version)
cli.add_command(resource_usage)


if __name__ == "__main__":
    cli()
