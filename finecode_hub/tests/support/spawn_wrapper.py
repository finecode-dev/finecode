"""Spawn the Hub server with test-only faults for the kill tests.

The test writes `<state-dir>/kill_at` with an integer N: the server counts
`os.mkdir`, `os.rename` and `write_record_atomic` calls and SIGKILLs
itself instead of performing the Nth one. It writes `<state-dir>/https_ca`
with a path: that bundle is trusted for git https fetches. With neither
file present the server behaves exactly like the real one.

Usage as a server command: `[sys.executable, this file, --state-dir D,
--install-prefix P]`; the extra arguments are forwarded to the server.
"""

from __future__ import annotations

import os
import signal
import sys
import typing
from pathlib import Path

from finecode_hub import engine as hub_engine
from finecode_hub import records as hub_records
from finecode_hub import server as hub_server
from finecode_hub.products import records as product_records
from finecode_hub.products import staging as product_staging


def _read_text(name: str) -> str | None:
    try:
        return (Path.cwd() / name).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def main() -> typing.NoReturn:
    """Count writes, arm the test CA, and run the real server."""
    kill_at = _read_text("kill_at")
    ca_bundle = _read_text("https_ca")
    attempt = int(kill_at) if kill_at is not None else None

    calls = 0

    def _maybe_kill() -> None:
        nonlocal calls
        if attempt is None:
            return
        calls += 1
        if calls == attempt:
            os.kill(os.getpid(), signal.SIGKILL)

    if attempt is not None:
        real_mkdir = os.mkdir
        real_rename = os.rename

        def _mkdir(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            _maybe_kill()
            return real_mkdir(*args, **kwargs)

        def _rename(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            _maybe_kill()
            return real_rename(*args, **kwargs)

        os.mkdir = _mkdir
        os.rename = _rename

        for module in (hub_records, hub_engine, product_records, product_staging):
            real_write = module.write_record_atomic

            def _write(
                *args: typing.Any, _real: typing.Any = real_write, **kwargs: typing.Any
            ) -> typing.Any:
                _maybe_kill()
                return _real(*args, **kwargs)

            module.write_record_atomic = _write

    if ca_bundle is not None:
        os.environ["GIT_SSL_CAINFO"] = ca_bundle

    sys.argv = ["finecode_hub.server", *sys.argv[1:]]
    raise SystemExit(hub_server.main())


if __name__ == "__main__":
    main()
