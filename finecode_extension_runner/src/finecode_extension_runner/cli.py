"""FineCode Extension Runner command line."""

import argparse
import json
import os
import sys
from importlib import metadata
from pathlib import Path


def _existing_dir(value: str) -> Path:
    """Argparse type: an existing directory, returned as an absolute real path."""
    path = Path(value)
    if not value or not path.exists() or not path.is_dir():
        raise argparse.ArgumentTypeError(
            f"invalid --project-path value: {value!r} (must be an existing directory)"
        )
    return path.resolve()


def _absolute_dir(value: str) -> Path:
    """Argparse type: an absolute directory path (need not exist yet)."""
    path = Path(value)
    if not value or not path.is_absolute():
        raise argparse.ArgumentTypeError(
            f"invalid --venv-dir value: {value!r} (must be an absolute directory path)"
        )
    return path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cli")
    sub = parser.add_subparsers(dest="command", required=True)

    start = sub.add_parser("start", help="Start the extension runner server.")
    _ = start.add_argument("--log-level", default="INFO")
    _ = start.add_argument("--debug", action="store_true", default=False)
    _ = start.add_argument("--wal", action="store_true", default=False)
    _ = start.add_argument("--project-path", type=_existing_dir, required=True)
    _ = start.add_argument("--env-name", default=None)
    _ = start.add_argument("--venv-dir", type=_absolute_dir, default=None)

    dump = sub.add_parser(
        "dump-action-meta",
        help="One-shot action-metadata dump for the WM per-venv cache.",
    )
    _ = dump.add_argument("--project-path", type=_existing_dir, required=True)

    _ = sub.add_parser("version", help="Show version information.")
    return parser


def _run_start(args: argparse.Namespace) -> None:
    from loguru import logger

    import finecode_extension_runner.start as runner_start
    from finecode_extension_runner import (
        er_wal,
        global_state,
        logs,
    )

    debug_port: int = 0
    if args.debug is True:
        import debugpy

        # avoid debugger warnings printed to stdout, they affect I/O communication
        os.environ["PYDEVD_DISABLE_FILE_VALIDATION"] = "1"

        debug_port = runner_start._find_free_port()
        try:
            debugpy.listen(debug_port)
            print(f"Debug session: 127.0.0.1:{debug_port}", flush=True)
            debugpy.wait_for_client()
            debugpy.breakpoint()
        except Exception as e:  # noqa: BLE001 - debugger failure must not fail startup
            logger.info(e)

    if args.env_name is None:
        print("Environment name(--env-name) is required", file=sys.stderr)
        sys.exit(1)

    if args.venv_dir is None:
        print("Venv directory(--venv-dir) is required", file=sys.stderr)
        sys.exit(1)

    global_state.log_level = args.log_level
    global_state.project_dir_path = args.project_path
    global_state.env_name = args.env_name
    global_state.venv_dir_path = args.venv_dir
    wal_writer = er_wal.ErWalWriter() if args.wal else None

    log_file_path = args.venv_dir / "logs" / "runner" / "runner.log"

    global_state.log_file_path = logs.setup_logging(
        log_level=args.log_level,
        log_file_path=log_file_path,
    )

    if args.debug is True:
        logger.info(f"Started debugger on 127.0.0.1:{debug_port}")

    runner_start.start_runner_sync(wal_writer=wal_writer)


def _run_dump_action_meta(args: argparse.Namespace) -> None:
    try:
        payload = json.loads(sys.stdin.read())
    except (json.JSONDecodeError, UnicodeError) as exc:
        print(f"Invalid stdin JSON: {exc}", file=sys.stderr)
        sys.exit(1)
    sources = payload.get("sources") if isinstance(payload, dict) else None
    if not isinstance(sources, list) or not all(
        isinstance(item, str) for item in sources
    ):
        print('stdin JSON must be {"sources": [str, ...]}', file=sys.stderr)
        sys.exit(1)

    # dump() imports arbitrary extension modules, which may print to stdout at
    # Python or fd level and corrupt the stdout JSON. Park fd 1 aside, point
    # both sys.stdout and fd 1 at stderr for the imports, then emit the
    # document with os.write to the parked fd: print would follow the
    # redirected stdout and cannot address the parked fd.
    saved = os.dup(1)
    _ = os.dup2(2, 1)
    sys.stdout = sys.stderr
    from finecode_extension_runner import action_meta

    document = action_meta.dump(sources, project_dir=args.project_path)
    _ = os.write(saved, json.dumps(document).encode())
    os.close(saved)


def _run_version() -> None:
    package_version = metadata.version("finecode_extension_runner")
    print(f"FineCode Extension Runner {package_version}")


def main() -> None:
    """Entry point: parse process argv and run the selected command."""
    parser = _build_parser()
    args = parser.parse_args()
    if args.command == "start":
        _run_start(args)
    elif args.command == "dump-action-meta":
        _run_dump_action_meta(args)
    elif args.command == "version":
        _run_version()


if __name__ == "__main__":
    main()
