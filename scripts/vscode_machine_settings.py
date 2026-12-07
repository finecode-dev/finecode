#!/usr/bin/env python3
"""Shared VS Code Machine settings writer (public, stdlib-only).

Two workspaces share one Machine settings file
(`$HOME/.vscode-server/data/Machine/settings.json`). Each setup records only
its own entry of `finecode.devWorkspacePythonPaths` and never steals
`finecode.devWorkspacePythonPath` from a live interpreter, so parallel setups
converge instead of clobbering each other. Removal deletes its own entry and
hands the string to a surviving workspace.

Both the devcontainer post-create step and the workspace-removal tooling call
this script; it names no private package so either side can use it.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None

MAP_KEY = "finecode.devWorkspacePythonPaths"
STRING_KEY = "finecode.devWorkspacePythonPath"

NOT_PLAIN_JSON = "not-plain-json"


def default_settings_path() -> Path:
    return Path.home() / ".vscode-server" / "data" / "Machine" / "settings.json"


def _lock_path(settings: Path) -> Path:
    return settings.with_name(settings.name + ".lock")


def _read_data(settings: Path) -> dict[str, Any]:
    try:
        text = settings.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        print(
            f"vscode-machine-settings: {NOT_PLAIN_JSON}: {settings} is not "
            "plain JSON; refusing to change it",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    if not isinstance(data, dict):
        print(
            f"vscode-machine-settings: {NOT_PLAIN_JSON}: {settings} does not "
            "hold a JSON object; refusing to change it",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return data


def _write_data(settings: Path, data: dict[str, Any]) -> None:
    settings.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(settings.parent), prefix=settings.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            _ = handle.write("\n")
            handle.flush()
            _ = os.fsync(handle.fileno())
        os.replace(tmp_name, settings)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    try:
        dir_fd = os.open(str(settings.parent), os.O_RDONLY)
    except OSError:
        return
    try:
        _ = os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _string_is_live(value: Any) -> bool:
    return isinstance(value, str) and value != "" and Path(value).exists()


def cmd_set_entry(*, settings: Path, source_root: str, interpreter: str) -> int:
    key = os.path.realpath(source_root)
    lock_path = _lock_path(settings)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock:
        if fcntl is not None:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        data = _read_data(settings)
        raw_map = data.get(MAP_KEY)
        mapping: dict[str, str] = (
            {str(k): str(v) for k, v in raw_map.items()}
            if isinstance(raw_map, dict)
            else {}
        )
        mapping[key] = interpreter
        data[MAP_KEY] = mapping
        if not _string_is_live(data.get(STRING_KEY)):
            data[STRING_KEY] = interpreter
        _write_data(settings, data)
        check = _read_data(settings)
        check_map = check.get(MAP_KEY)
        if not isinstance(check_map, dict) or check_map.get(key) != interpreter:
            print(
                "vscode-machine-settings: verify-failed: entry for "
                f"{key} missing after write; refusing to proceed",
                file=sys.stderr,
            )
            return 1
    return 0


def cmd_remove_entry(*, settings: Path, source_root: str) -> int:
    key = os.path.realpath(source_root)
    lock_path = _lock_path(settings)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock:
        if fcntl is not None:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if not settings.exists():
            return 0
        data = _read_data(settings)
        raw_map = data.get(MAP_KEY)
        mapping: dict[str, str] = (
            {str(k): str(v) for k, v in raw_map.items()}
            if isinstance(raw_map, dict)
            else {}
        )
        removed = mapping.pop(key, None)
        changed = removed is not None
        if mapping:
            data[MAP_KEY] = mapping
        else:
            changed = changed or MAP_KEY in data
            data.pop(MAP_KEY, None)
        current = data.get(STRING_KEY)
        if removed is not None and isinstance(current, str) and current == removed:
            survivors = sorted(mapping.items())
            if survivors:
                data[STRING_KEY] = survivors[0][1]
            else:
                data.pop(STRING_KEY, None)
            changed = True
        if not changed:
            return 0
        _write_data(settings, data)
        check = _read_data(settings)
        check_map = check.get(MAP_KEY)
        if isinstance(check_map, dict) and key in check_map:
            print(
                "vscode-machine-settings: verify-failed: entry for "
                f"{key} still present after write; refusing to proceed",
                file=sys.stderr,
            )
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vscode_machine_settings")
    _ = parser.add_argument(
        "--settings",
        default=str(default_settings_path()),
        help="Machine settings.json path (default: %(default)s)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    set_entry = sub.add_parser("set-entry")
    _ = set_entry.add_argument("--source-root", required=True)
    _ = set_entry.add_argument("--interpreter", required=True)

    remove_entry = sub.add_parser("remove-entry")
    _ = remove_entry.add_argument("--source-root", required=True)

    args = parser.parse_args(argv)
    settings = Path(args.settings)
    if args.command == "set-entry":
        return cmd_set_entry(
            settings=settings,
            source_root=args.source_root,
            interpreter=args.interpreter,
        )
    return cmd_remove_entry(settings=settings, source_root=args.source_root)


if __name__ == "__main__":
    sys.exit(main())
