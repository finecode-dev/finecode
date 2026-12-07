#!/usr/bin/env python3
"""Record installation paths into finecode-workspace-user.toml.

Stdlib only; runs before any FineCode environment exists.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any


def _fail(message: str) -> int:
    _ = sys.stderr.write(message + "\n")
    return 2


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _layout_root(source_root: Path) -> Path | None:
    fc_env = Path(__file__).resolve().parent / "fc-env"
    try:
        proc = subprocess.run(
            [sys.executable, str(fc_env), "layout", "layout-root"],
            cwd=str(source_root),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        _ = sys.stderr.write(f"record_installations: cannot run fc-env: {exc}\n")
        return None
    if proc.returncode == 3:
        _ = sys.stderr.write(
            f"record_installations: not-managed: no managed declaration from {source_root}\n"
        )
        return None
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip() or "fc-env failed"
        _ = sys.stderr.write(f"record_installations: {err}\n")
        return None
    return Path(proc.stdout.strip())


def _real(path_str: str) -> Path:
    return Path(os.path.realpath(path_str))


def _check_path(path_str: str, layout_root: Path) -> str | None:
    p = Path(path_str)
    if not p.is_absolute():
        return f"record_installations: {path_str}: path is not absolute"
    real_layout = Path(os.path.realpath(layout_root))
    real = _real(path_str)
    if real == real_layout or real.is_relative_to(real_layout):
        return (
            f"record_installations: {path_str}: path lies under "
            f"the layout root {real_layout}"
        )
    return None


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="record_installations.py")
    _ = parser.add_argument("--source-root", required=True)
    _ = parser.add_argument("--directory", action="append", default=[])
    _ = parser.add_argument("--home", required=True)
    _ = parser.add_argument("--environment", action="append", default=[])
    args = parser.parse_args(argv)

    source_root = Path(args.source_root)
    layout_root = _layout_root(source_root)
    if layout_root is None:
        return 2

    for candidate in [*args.directory, args.home]:
        error = _check_path(candidate, layout_root)
        if error is not None:
            return _fail(error)

    env_offered: dict[str, str] = {}
    for item in args.environment:
        if "=" not in item:
            return _fail(f"record_installations: {item}: invalid NAME=VALUE")
        name, _, value = item.partition("=")
        env_offered[name] = value

    offered_dirs = list(args.directory)
    offered_home = args.home

    user_file = source_root / "finecode-workspace-user.toml"
    try:
        existing_bytes = user_file.read_bytes()
    except FileNotFoundError:
        existing_bytes = b""
    except OSError as exc:
        return _fail(f"record_installations: cannot read {user_file}: {exc}")

    existing_text = ""
    data: dict[str, Any] = {}
    if existing_bytes:
        try:
            existing_text = existing_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            return _fail(
                f"record_installations: {user_file}: file is not valid UTF-8: {exc}"
            )
        try:
            data = tomllib.loads(existing_text)
        except tomllib.TOMLDecodeError as exc:
            return _fail(f"record_installations: {user_file}: unparseable TOML: {exc}")

    recorded = data.get("installations")
    need_installations_write = False
    if recorded is None:
        need_installations_write = True
    else:
        if not isinstance(recorded, dict):
            recorded_dirs = None
            recorded_home = None
        else:
            recorded_dirs = recorded.get("directories")
            recorded_home = recorded.get("home")
        if recorded_dirs != offered_dirs or recorded_home != offered_home:
            return _fail(
                "installations-record-conflict: recorded "
                f"{recorded_dirs!r} home={recorded_home!r}; offered "
                f"{offered_dirs!r} home={offered_home!r}; to replace it, "
                f"delete the [installations] table from {user_file} "
                "and run setup again"
            )

    existing_env = data.get("environment", {})
    if not isinstance(existing_env, dict):
        return _fail(f"record_installations: {user_file}: invalid [environment] table")
    need_env_write = False
    env_to_add: dict[str, str] = {}
    for key, value in env_offered.items():
        if key not in existing_env:
            env_to_add[key] = value
            need_env_write = True
        elif existing_env[key] != value:
            return _fail(
                f"record_installations: environment {key}: differing value "
                f"in {user_file}"
            )

    if not need_installations_write and not need_env_write:
        _ = sys.stdout.write("installations: unchanged\n")
        return 0

    parts: list[str] = []
    if existing_bytes:
        parts.append(
            existing_text if existing_text.endswith("\n") else existing_text + "\n"
        )
    if need_installations_write:
        dirs = ", ".join(_quote(d) for d in offered_dirs)
        parts.append(
            "\n[installations]\n"
            f"directories = [{dirs}]\n"
            f"home = {_quote(offered_home)}\n"
        )
    if env_to_add:
        if "environment" in data:
            text = "".join(parts)
            lines = text.splitlines(keepends=True)
            out: list[str] = []
            inserted = False
            for line in lines:
                out.append(line)
                if not inserted and line.strip() == "[environment]":
                    for key, value in env_to_add.items():
                        out.append(f"{key} = {_quote(value)}\n")
                    inserted = True
            if not inserted:
                out.append("\n[environment]\n")
                for key, value in env_to_add.items():
                    out.append(f"{key} = {_quote(value)}\n")
            parts = ["".join(out)]
        else:
            env_lines = "".join(
                f"{key} = {_quote(value)}\n" for key, value in env_to_add.items()
            )
            parts.append(f"\n[environment]\n{env_lines}")

    new_text = "".join(parts)
    tmp_path = user_file.with_name(user_file.name + ".tmp")
    try:
        _ = tmp_path.write_text(new_text, encoding="utf-8")
        os.replace(tmp_path, user_file)
    except OSError as exc:
        return _fail(f"record_installations: cannot write {user_file}: {exc}")
    _ = sys.stdout.write("installations: recorded\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
