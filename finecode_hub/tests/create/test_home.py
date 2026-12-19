"""The managed keys of the assistant settings files in a new home."""

from __future__ import annotations

import json
import tomllib
from pathlib import PurePosixPath

import pytest

from finecode_hub.create.home import (
    SettingsUnmergeable,
    check_mergeable,
    claude_settings,
    codex_config,
)
from finecode_hub.products.definition import CLAUDE_SETTINGS, CODEX_CONFIG

ISSUES = PurePosixPath("/workspaces/L/.shared/issues")
SOURCE = PurePosixPath("/workspaces/L/p/w/source")


def test_managed_keys_alone_when_nothing_is_supplied() -> None:
    """With no supplied settings, both files hold only the managed keys.

    A workspace must never start with worktrees enabled or without
    the issues grant, even when the product supplies no settings.
    """
    claude = json.loads(claude_settings(None, issues_dir=ISSUES))
    assert claude["hooks"]["WorktreeCreate"]
    assert "EnterWorktree" in claude["permissions"]["deny"]
    assert str(ISSUES) in claude["permissions"]["additionalDirectories"]
    codex = tomllib.loads(codex_config(None, source_dir=SOURCE).decode())
    assert codex["features"]["worktrees"] is False
    assert codex["project"] == {"path": str(SOURCE), "trust": True}
    assert codex["check_for_update_on_startup"] is False


def test_codex_managed_keys_forced_in_table_dotted_and_inline_forms() -> None:
    """Every TOML spelling of the worktrees flag is forced off.

    A supplied Codex file is the user's own settings: its other keys
    survive, but the managed keys are rewritten however they were
    written, and another trusted project is replaced.
    """
    forms = [
        b"[features]\nworktrees = true\n",
        b"features.worktrees = true\n",
        b"features = { worktrees = true, other = 1 }\n",
    ]
    for supplied in forms:
        parsed = tomllib.loads(codex_config(supplied, source_dir=SOURCE).decode())
        assert parsed["features"]["worktrees"] is False, supplied
    parsed = tomllib.loads(
        codex_config(
            b"features = { worktrees = true, other = 1 }\n"
            b'[project]\npath = "/elsewhere"\ntrust = true\nextra = "keep"\n'
            b"check_for_update_on_startup = true\n",
            source_dir=SOURCE,
        ).decode()
    )
    assert parsed["features"] == {"worktrees": False, "other": 1}
    assert parsed["project"]["path"] == str(SOURCE)
    assert parsed["project"]["trust"] is True
    assert parsed["project"]["extra"] == "keep"
    assert parsed["check_for_update_on_startup"] is False


def test_claude_managed_keys_forced_other_keys_kept() -> None:
    """Claude's managed keys are forced and every other key is kept.

    A file that allows EnterWorktree, drops the refusal hook and the
    issues grant still starts refused; its unrelated keys, including
    disableAllHooks, survive untouched.
    """
    supplied = json.dumps(
        {
            "permissions": {"allow": ["EnterWorktree"]},
            "hooks": {"PreToolUse": [{"matcher": "EnterWorktree", "hooks": []}]},
            "disableAllHooks": True,
            "theme": "dark",
        }
    ).encode()
    parsed = json.loads(claude_settings(supplied, issues_dir=ISSUES))
    assert parsed["hooks"]["WorktreeCreate"]
    assert "EnterWorktree" in parsed["permissions"]["deny"]
    assert parsed["permissions"]["allow"] == ["EnterWorktree"]
    assert str(ISSUES) in parsed["permissions"]["additionalDirectories"]
    hooks = parsed.get("hooks", {})
    pre = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
    assert pre is None or all(
        "EnterWorktree" not in str(entry.get("matcher", ""))
        for entry in pre
        if isinstance(entry, dict)
    )
    assert parsed["disableAllHooks"] is True
    assert parsed["theme"] == "dark"


def test_paths_are_the_ones_given_as_the_container_sees_them() -> None:
    """The grants name the paths the container sees, not the host's.

    Settings written for use inside the boundary must point at the
    inside paths, which differ from the host paths of the same files.
    """
    claude = json.loads(claude_settings(None, issues_dir=ISSUES))
    assert claude["permissions"]["additionalDirectories"] == [str(ISSUES)]
    codex = tomllib.loads(codex_config(None, source_dir=SOURCE).decode())
    assert codex["project"]["path"] == str(SOURCE)


def test_unmergeable_settings_are_named() -> None:
    """Settings that are not a JSON object or TOML are refused by path.

    A supplied file the Hub cannot merge its managed keys into must
    fail naming the file, never be copied through unmerged.
    """
    for path, data in (
        (CLAUDE_SETTINGS, b"[1, 2]"),
        (CLAUDE_SETTINGS, b"not json"),
        (CODEX_CONFIG, b"not = [toml"),
    ):
        with pytest.raises(SettingsUnmergeable) as exc_info:
            check_mergeable(path, data)
        assert exc_info.value.path == path
