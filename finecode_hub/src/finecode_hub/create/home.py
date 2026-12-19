"""The managed keys of the assistant settings files of a new home."""

from __future__ import annotations

import json
import tomllib
from pathlib import PurePosixPath
from typing import Any

import tomli_w

from finecode_hub.products.definition import CLAUDE_SETTINGS, CODEX_CONFIG

WORKTREE_TOOL = "EnterWorktree"
WORKTREE_REFUSAL_COMMAND = "echo 'worktrees are disabled in this workspace' >&2; exit 2"
_STALE_PRE_TOOL_MATCHERS = ("WorktreeCreate", "EnterWorktree")


class SettingsUnmergeable(Exception):
    """A supplied settings file cannot carry the managed keys."""

    def __init__(self, path: PurePosixPath, detail: str) -> None:
        super().__init__(f"{path}: {detail}")
        self.path = path
        self.detail = detail


def _claude_document(data: bytes) -> dict[str, Any]:
    try:
        text = data.decode("utf-8")
        parsed = json.loads(text)
    except (UnicodeDecodeError, ValueError) as exc:
        raise SettingsUnmergeable(CLAUDE_SETTINGS, f"not UTF-8 JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SettingsUnmergeable(CLAUDE_SETTINGS, "top level is not a JSON object")
    return parsed


def _codex_document(data: bytes) -> dict[str, Any]:
    try:
        text = data.decode("utf-8")
        parsed = tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise SettingsUnmergeable(CODEX_CONFIG, f"not UTF-8 TOML: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SettingsUnmergeable(CODEX_CONFIG, "top level is not a TOML table")
    return parsed


def check_mergeable(path: PurePosixPath, data: bytes) -> None:
    """Refuse settings bytes the managed-key merge cannot carry.

    Only the two managed settings paths are checked; the refusal
    names the path.
    """
    if path == CLAUDE_SETTINGS:
        _ = _claude_document(data)
    elif path == CODEX_CONFIG:
        _ = _codex_document(data)


def _table(document: dict[str, Any], key: str) -> dict[str, Any]:
    value = document.get(key)
    table: dict[str, Any] = dict(value) if isinstance(value, dict) else {}
    document[key] = table
    return table


def claude_settings(supplied: bytes | None, *, issues_dir: PurePosixPath) -> bytes:
    """Claude settings with the managed keys forced, other keys kept."""
    document: dict[str, Any] = (
        _claude_document(supplied) if supplied is not None else {}
    )
    hooks = _table(document, "hooks")
    pre = hooks.get("PreToolUse")
    prior: list[Any] = list(pre) if isinstance(pre, list) else []
    entries = [
        entry
        for entry in prior
        if not (
            isinstance(entry, dict)
            and any(
                matcher in str(entry.get("matcher", ""))
                for matcher in _STALE_PRE_TOOL_MATCHERS
            )
        )
    ]
    if entries:
        hooks["PreToolUse"] = entries
    else:
        _ = hooks.pop("PreToolUse", None)
    hooks["WorktreeCreate"] = [
        {"hooks": [{"type": "command", "command": WORKTREE_REFUSAL_COMMAND}]}
    ]
    permissions = _table(document, "permissions")
    raw_deny = permissions.get("deny")
    deny: list[Any] = list(raw_deny) if isinstance(raw_deny, list) else []
    if WORKTREE_TOOL not in deny:
        deny.append(WORKTREE_TOOL)
    permissions["deny"] = deny
    raw_directories = permissions.get("additionalDirectories")
    directories: list[Any] = (
        list(raw_directories) if isinstance(raw_directories, list) else []
    )
    if str(issues_dir) not in directories:
        directories.append(str(issues_dir))
    permissions["additionalDirectories"] = directories
    return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8")


def codex_config(supplied: bytes | None, *, source_dir: PurePosixPath) -> bytes:
    """Codex config with the managed keys forced, other keys kept."""
    document: dict[str, Any] = _codex_document(supplied) if supplied is not None else {}
    features = _table(document, "features")
    features["worktrees"] = False
    project = _table(document, "project")
    project["path"] = str(source_dir)
    project["trust"] = True
    document["check_for_update_on_startup"] = False
    return tomli_w.dumps(document).encode("utf-8")
