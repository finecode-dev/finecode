"""Assistant launch sets: one table, per-assistant refusals, stale records.

Every backend and the interactive launcher build an assistant's process
environment the same way: the Extension Runner's own environment plus exactly
that assistant's fixed variables. Anything that would escape the workspace --
a home or state directory resolving outside the workspace, a temporary
directory under the layout root, an overriding ``CLAUDE_CONFIG_DIR`` -- stops
the launch with :class:`AssistantStartRefused` naming the variable, and an
executable that is not where the installations record says stops it naming
the assistant or the stale record. The one table is
:func:`assistant_variables`; nothing else in the repo may add per-assistant
environment variables.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import typing
from collections.abc import Mapping
from pathlib import Path

from finecode_extension_api.interfaces import isetupinstallations

AssistantName = typing.Literal["claude", "codex", "pi"]

_TOOL_EXE: dict[str, str] = {"claude": "claude", "codex": "codex", "pi": "pi"}
_STATE_PARTS: dict[str, tuple[str, ...]] = {
    "claude": (".claude",),
    "codex": (".codex",),
    "pi": (".pi", "agent"),
}


class AssistantStartRefused(Exception):
    """An assistant launch would escape the workspace.

    ``assistant`` names the assistant, ``variable`` the refused variable and
    ``reason`` the cause, so backends and the launcher can report them. They
    are display text, not API contract: callers must not branch on them.
    """

    def __init__(self, assistant: str, variable: str, reason: str) -> None:
        self.assistant = assistant
        self.variable = variable
        self.reason = reason
        super().__init__(f"{assistant}: start refused: {variable}: {reason}")


class AssistantNotInstalled(Exception):
    """No recorded directory holds the assistant's executable."""

    def __init__(self, assistant: str, directories: tuple[Path, ...]) -> None:
        self.assistant = assistant
        self.directories = directories
        names = ", ".join(str(directory) for directory in directories) or "none"
        super().__init__(
            f"{assistant}: not installed in any recorded directory: {names}"
        )


class InstallationsRecordChanged(Exception):
    """The record changed since the Extension Runner started.

    The runner's ``PATH`` no longer holds every recorded directory, so the
    resolved executable could come from outside the record. Restart the
    Extension Runner to pick the new record up.
    """

    def __init__(
        self, assistant: str, directories: tuple[Path, ...], path_value: str
    ) -> None:
        self.assistant = assistant
        self.directories = directories
        self.path_value = path_value
        super().__init__(
            f"{assistant}: installations record changed "
            "(restart the Extension Runner): "
            f"recorded directories {list(directories)} are not all on PATH"
        )


def assistant_variables(assistant: AssistantName, home: Path) -> dict[str, str]:
    """Return exactly the fixed variables for ``assistant`` over ``home``."""
    if assistant == "claude":
        return {
            "DISABLE_AUTOUPDATER": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
    if assistant == "codex":
        return {"CODEX_HOME": str(home / ".codex")}
    if assistant == "pi":
        return {
            "PI_CODING_AGENT_DIR": str(home / ".pi" / "agent"),
            "PI_SKIP_VERSION_CHECK": "1",
        }
    raise KeyError(f"unknown assistant {assistant!r}")


def _real(path: Path) -> Path:
    try:
        return Path(os.path.realpath(path))
    except OSError:
        return path.absolute()


def prepare_assistant_environment(
    assistant: AssistantName, base_env: Mapping[str, str]
) -> dict[str, str]:
    """Build the assistant's environment from the runner's environment.

    The result is the runner's environment plus exactly
    :func:`assistant_variables`. ``HOME`` and the assistant's state directory
    must resolve inside the real path of ``HOME``'s parent (which must itself
    sit directly under a directory named ``finecode``), ``TMPDIR`` must not
    resolve under that layout root, and ``CLAUDE_CONFIG_DIR`` must be absent
    for claude. A missing ``HOME`` refuses naming ``HOME``.
    """
    try:
        home_raw = base_env["HOME"]
    except KeyError:
        raise AssistantStartRefused(assistant, "HOME", "HOME is not set") from None
    if not home_raw:
        raise AssistantStartRefused(assistant, "HOME", "HOME is not set")
    home_real = _real(Path(home_raw))
    parent = home_real.parent
    if parent.parent.name != "finecode":
        raise AssistantStartRefused(
            assistant,
            "HOME",
            f"workspace parent {parent} is not directly under finecode/",
        )
    layout_root = parent.parent.parent
    if home_real != parent and parent not in home_real.parents:
        raise AssistantStartRefused(
            assistant,
            "HOME",
            f"workspace home {home_raw} resolves outside {parent}",
        )
    try:
        state_parts = _STATE_PARTS[assistant]
    except KeyError:
        raise KeyError(f"unknown assistant {assistant!r}") from None
    state_real = _real(home_real.joinpath(*state_parts))
    if state_real != parent and parent not in state_real.parents:
        raise AssistantStartRefused(
            assistant,
            "HOME",
            f"assistant state {state_real} resolves outside {parent}",
        )
    tmp_raw = base_env.get("TMPDIR")
    if tmp_raw:
        tmp_real = _real(Path(tmp_raw))
        if tmp_real == layout_root or layout_root in tmp_real.parents:
            raise AssistantStartRefused(
                assistant,
                "TMPDIR",
                f"temporary directory {tmp_raw} is under {layout_root}",
            )
    if assistant == "claude" and base_env.get("CLAUDE_CONFIG_DIR"):
        raise AssistantStartRefused(
            assistant,
            "CLAUDE_CONFIG_DIR",
            "CLAUDE_CONFIG_DIR is set; the default under HOME applies",
        )
    return {**base_env, **assistant_variables(assistant, Path(home_raw))}


def resolve_assistant_executable(
    assistant: AssistantName,
    paths: isetupinstallations.InstallationPaths,
    path_value: str,
) -> Path:
    """Resolve the assistant's executable from the recorded directories.

    Every recorded directory must appear in ``path_value`` (the runner's
    ``PATH``); otherwise the record changed since the runner started and
    :class:`InstallationsRecordChanged` is raised. The first recorded
    directory holding an executable named for the assistant wins; none raises
    :class:`AssistantNotInstalled`.
    """
    entries = path_value.split(os.pathsep)
    if any(str(directory) not in entries for directory in paths.directories):
        raise InstallationsRecordChanged(assistant, paths.directories, path_value)
    try:
        exe_name = _TOOL_EXE[assistant]
    except KeyError:
        raise KeyError(f"unknown assistant {assistant!r}") from None
    for directory in paths.directories:
        candidate = directory / exe_name
        try:
            is_file = candidate.is_file()
        except OSError:
            continue
        if is_file and os.access(candidate, os.X_OK):
            return candidate
    raise AssistantNotInstalled(assistant, paths.directories)


def _prepare_cli(assistant: str) -> int:
    try:
        raw = json.loads(sys.stdin.read())
    except (json.JSONDecodeError, UnicodeError) as exc:
        print(f"error: launch-refused: invalid JSON on stdin: {exc}", file=sys.stderr)
        return 1
    if not isinstance(raw, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in raw.items()
    ):
        print(
            "error: launch-refused: stdin must be a JSON object of strings",
            file=sys.stderr,
        )
        return 1
    try:
        prepared = prepare_assistant_environment(
            typing.cast(AssistantName, assistant), raw
        )
    except AssistantStartRefused as exc:
        print(f"error: launch-refused: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(prepared, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point: `prepare` prints the prepared environment as JSON."""
    parser = argparse.ArgumentParser(prog="fine_agent.assistant_launch")
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser(
        "prepare", help="Print the prepared assistant environment as JSON."
    )
    _ = prepare.add_argument(
        "--assistant", required=True, choices=["claude", "codex", "pi"]
    )
    args = parser.parse_args(argv)
    if args.command == "prepare":
        return _prepare_cli(args.assistant)
    return 2


if __name__ == "__main__":
    sys.exit(main())
