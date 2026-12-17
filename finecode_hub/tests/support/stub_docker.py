#!/usr/bin/env python3
"""A stub ``docker`` executable recording calls and answering from a fixture."""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
import typing
from pathlib import Path


def _key(argv: list[str]) -> str:
    if not argv:
        return "unknown"
    if argv[0] == "compose":
        if "create" in argv:
            return "compose_create"
        if "ps" in argv:
            return "compose_ps"
        return "compose"
    if argv[0] == "image" and len(argv) > 1 and argv[1] == "inspect":
        return "image_inspect"
    if argv[0] == "network" and len(argv) > 1:
        if argv[1] == "inspect":
            return "network_inspect"
        if argv[1] == "create":
            return "network_create"
        if argv[1] == "rm":
            return "network_rm"
    return argv[0]


def main() -> int:
    argv = sys.argv[1:]
    log_path = os.environ.get("STUB_LOG")
    if log_path:
        entry = {"argv": argv, "cwd": os.getcwd(), "env": dict(os.environ)}
        with open(log_path, "a", encoding="utf-8") as handle:
            _ = handle.write(json.dumps(entry) + "\n")
    fixture_path = os.environ.get("STUB_FIXTURE")
    fixture: dict[str, object] = {}
    if fixture_path and Path(fixture_path).exists():
        loaded = json.loads(Path(fixture_path).read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            fixture = loaded
    entry_obj: object = fixture.get(_key(argv), {})
    if not isinstance(entry_obj, dict):
        entry_obj = typing.cast(dict[str, object], {})
    sleep_s = entry_obj.get("sleep_s", 0)
    if isinstance(sleep_s, (int, float)) and sleep_s:
        time.sleep(float(sleep_s))
    stdout = entry_obj.get("stdout", "")
    stderr = entry_obj.get("stderr", "")
    if isinstance(stdout, str) and stdout:
        _ = sys.stdout.write(stdout)
    if isinstance(stderr, str) and stderr:
        _ = sys.stderr.write(stderr)
    exit_status = entry_obj.get("exit", 0)
    return exit_status if isinstance(exit_status, int) else 0


def install_stub_docker(bin_dir: Path) -> Path:
    """Install this module as ``bin_dir/docker`` and return its path."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / "docker"
    _ = shutil.copyfile(Path(__file__).resolve(), target)
    target.chmod(0o755)
    return target


if __name__ == "__main__":
    raise SystemExit(main())
