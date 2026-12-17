"""Shared harness for the Hub CLI tests needing a live server and git.

`ThreadedServer` runs the real release catalogue on its own thread so the
test loop stays free for the forge; `_cli_main` and `_cli_json` drive the
CLI off the test loop for the same reason.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import tempfile
import threading
import typing
from pathlib import Path

from finecode_hub import __version__ as HUB_VERSION
from finecode_hub import cli
from finecode_hub.catalogue import release_catalogue
from finecode_hub.paths import HubPaths, ensure_state_dir
from finecode_hub.server import run_server


class ThreadedServer:
    """A real Hub server on its own thread."""

    def __init__(self, paths: HubPaths) -> None:
        self._paths = paths
        self._loop = asyncio.new_event_loop()
        self._task: asyncio.Task[int] | None = None
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._run())

    async def _run(self) -> None:
        self._task = asyncio.get_running_loop().create_task(
            run_server(
                paths=self._paths,
                catalogue=release_catalogue(self._paths),
                release=HUB_VERSION,
            )
        )
        with contextlib.suppress(asyncio.CancelledError):
            await self._task

    def __enter__(self) -> HubPaths:
        ensure_state_dir(self._paths)
        self._thread.start()
        return self._paths

    def __exit__(self, *exc: object) -> None:
        task, loop = self._task, self._loop
        if task is not None:
            _ = loop.call_soon_threadsafe(task.cancel)
        self._thread.join(timeout=30.0)


async def cli_main(
    argv: list[str], paths: HubPaths, server_command: list[str] | None = None
) -> int:
    """Run the CLI off the test loop so the forge keeps serving."""
    return await asyncio.to_thread(
        cli.main, argv, paths=paths, server_command=server_command
    )


async def cli_json(
    argv: list[str], paths: HubPaths, server_command: list[str] | None = None
) -> tuple[int, list[typing.Any]]:
    """Run the CLI with `--json`, returning exit code and output documents."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = await cli_main([*argv, "--json"], paths, server_command)
    return code, [json.loads(line) for line in out.getvalue().splitlines()]


def short_state_dir(roots: list[Path], name: str) -> Path:
    """A short state directory; the caller cleans it up afterwards."""
    base = Path(tempfile.mkdtemp(prefix="hubp-"))
    roots.append(base)
    return base / name
