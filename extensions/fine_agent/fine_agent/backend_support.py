"""Helpers shared by the agent backends.

Backends differ in how they obtain a machine-readable final answer -- one has a
native schema flag, another has to be asked for a fenced block -- but the
profile error and the fenced-block convention itself are backend-independent, so
they live here rather than in each handler.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import typing
from pathlib import Path

from finecode_extension_api.interfaces import (
    icommandrunner,
    isetupinstallations,
)

if typing.TYPE_CHECKING:
    from fine_agent import assistant_launch

__all__ = [
    "InvalidJsonBlock",
    "MissingJsonBlock",
    "SpawnOptions",
    "StructuredOutputError",
    "assistant_spawn_options",
    "extract_last_json_block",
    "json_output_instruction",
    "spawn_error",
    "unknown_profile_error",
]

_JSON_BLOCK_RE = re.compile(r"```json[ \t]*\n(.*?)\n```", re.DOTALL)


class StructuredOutputError(ValueError):
    """A backend could not extract the requested structured output.

    `str()` is the text a backend puts in the result's `error`, so it reads as
    a complete explanation on its own.
    """


class MissingJsonBlock(StructuredOutputError):
    def __init__(self) -> None:
        super().__init__("no fenced json block")


class InvalidJsonBlock(StructuredOutputError):
    def __init__(self, json_error: str) -> None:
        super().__init__(f"invalid JSON in the final json block: {json_error}")


def unknown_profile_error(name: str, configured: typing.Iterable[str]) -> str:
    """The failure message for a profile name the handler config does not declare.

    Identical across backends so a caller sees one wording however the run was
    dispatched, and naming the configured profiles so the fix is visible without
    reading config.
    """
    names = ", ".join(sorted(configured)) or "none"
    return f"unknown agent profile {name!r}; configured profiles: {names}"


def spawn_error(program: str, error: icommandrunner.CommandStartError) -> str:
    """The failure message for a backend process that could not be started.

    `ICommandRunner` raises `CommandStartError` instead of returning an exit
    code for an unstartable program -- missing from PATH being only one cause
    (a missing `cwd` is the same `ENOENT`) -- so the message names the
    program without claiming where it should have come from.
    """
    detail = getattr(error, "strerror", None) or str(error)
    return f"could not start {program}: {detail}"


def json_output_instruction(schema: dict[str, typing.Any]) -> str:
    """The prompt suffix asking for a schema-matching fenced JSON block.

    Appended to the caller's prompt rather than replacing any part of it, so the
    task wording is unchanged and the instruction is the only thing a model sees
    about output shape.
    """
    return (
        "\n\nEnd your reply with exactly one fenced ```json block containing a "
        "single JSON value that matches this JSON Schema. Put nothing after it."
        "\n\n```json\n"
        f"{json.dumps(schema, indent=2)}"
        "\n```\n"
    )


"""Tool refusal flag for Claude runs that must never create worktrees."""
CLAUDE_ENTER_WORKTREE_TOOL = "EnterWorktree"

_CODEX_DISABLE_WORKTREES_ARGS = ["--disable", "worktrees"]


@dataclasses.dataclass(frozen=True)
class SpawnOptions:
    """How to start one assistant process.

    ``env`` is the allowlisted launch set (or ``None`` when the workspace is
    unmanaged); ``executable`` is the resolved assistant executable (or ``None``
    when unmanaged); ``extra_args`` carries the tool's worktree refusal;
    ``warnings`` names linked worktrees the run will not enter (D9 warns and
    continues).
    """

    env: typing.Mapping[str, str] | None
    extra_args: list[str]
    warnings: list[str]
    executable: Path | None = None


def _linked_worktrees(
    command_runner: icommandrunner.ICommandRunner, project_dir: Path
) -> list[str]:
    """Every linked worktree plus the conventional per-tool worktree dirs."""
    try:
        process = command_runner.run_sync(
            ["git", "worktree", "list", "--porcelain"], cwd=project_dir
        )
        process.wait_for_end(timeout=30)
    except Exception:  # noqa: BLE001 - a failed probe means no warning, never a failed launch
        return []
    if process.get_exit_code() != 0:
        return []
    return [
        line[len("worktree ") :]
        for line in (process.get_output() or "").splitlines()
        if line.startswith("worktree ")
    ]


def assistant_spawn_options(
    assistant: assistant_launch.AssistantName,
    installations: isetupinstallations.ISetupInstallations,
    command_runner: icommandrunner.ICommandRunner,
    project_dir: Path,
) -> SpawnOptions:
    """Build the spawn options for one assistant run from the record.

    A ``None`` record (unmanaged workspaces only) launches as today with no
    environment and no resolved executable. Otherwise the environment is the
    runner's own environment plus the assistant's fixed variables, and the
    executable is resolved from the recorded directories. Worktree-refusal
    arguments apply to every launch, managed or not. A ``git worktree list``
    probe runs before spawn; linked worktrees only produce a warning and
    never stop the run (D9). A missing or unreadable record, an escaping
    home, or a stale record propagates to the caller unchanged.
    """
    # Lazy so importing fine_agent never loads this module, keeping
    # `python -m fine_agent.assistant_launch` warning-free.
    from fine_agent import assistant_launch  # noqa: PLC0415

    paths = installations.paths()
    if paths is None:
        env: typing.Mapping[str, str] | None = None
        executable: Path | None = None
        home = Path(os.path.expanduser("~"))
    else:
        prepared = assistant_launch.prepare_assistant_environment(assistant, os.environ)
        env = prepared
        executable = assistant_launch.resolve_assistant_executable(
            assistant, paths, prepared["PATH"]
        )
        home = Path(prepared["HOME"])
    extra_args = list(_CODEX_DISABLE_WORKTREES_ARGS) if assistant == "codex" else []
    warnings: list[str] = []
    found = _linked_worktrees(command_runner, project_dir)
    for candidate in (
        project_dir / ".claude" / "worktrees",
        home / ".codex" / "worktrees",
    ):
        try:
            if candidate.is_dir():
                found.append(str(candidate))
        except OSError:
            continue
    if found:
        warnings.append(
            "linked worktrees present; runs continue without entering them: "
            + ", ".join(sorted(set(found)))
        )
    return SpawnOptions(
        env=env, extra_args=extra_args, warnings=warnings, executable=executable
    )


def extract_last_json_block(text: str) -> typing.Any:
    """Decode the last fenced ```json block in *text*.

    The last block is taken because a model that shows intermediate JSON and
    then a final answer puts the answer last; an earlier block is context, not
    the result. Raises :class:`MissingJsonBlock` or :class:`InvalidJsonBlock`
    with a message the backend can use as its error unchanged.
    """
    matches = _JSON_BLOCK_RE.findall(text)
    if not matches:
        raise MissingJsonBlock()
    try:
        return json.loads(matches[-1])
    except json.JSONDecodeError as error:
        raise InvalidJsonBlock(str(error)) from error
