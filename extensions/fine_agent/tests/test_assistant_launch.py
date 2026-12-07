"""One table, per-assistant errors, and a CLI for assistant launch sets (R4.1).

Every backend and the interactive launcher build an assistant's environment
the same way: the Extension Runner's environment plus exactly that
assistant's fixed variables, with homes and temporary directories that stay
inside the workspace. A launch that would escape refuses naming the
variable; an executable that is not where the record says fails naming the
assistant or the stale record.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from finecode_extension_api.interfaces.isetupinstallations import (
    InstallationPaths,
)

from fine_agent import assistant_launch

CREDENTIAL_NAMES = [
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "SSH_AUTH_SOCK",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "GIT_CREDENTIAL_HELPER",
    "UV_PUBLISH_TOKEN",
    "TWINE_PASSWORD",
]


def _managed(tmp_path: Path, name: str = "ws") -> tuple[Path, Path]:
    wrapper = tmp_path / "L" / "finecode" / name
    home = wrapper / "home"
    home.mkdir(parents=True)
    return wrapper, home


def _base(home: Path, **extra: str) -> dict[str, str]:
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    env.update(extra)
    return env


def test_table_values_per_assistant() -> None:
    """Each assistant adds exactly its fixed variables over the given home."""

    home = Path("/ws/home")
    assert assistant_launch.assistant_variables("claude", home) == {
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    assert assistant_launch.assistant_variables("codex", home) == {
        "CODEX_HOME": str(home / ".codex"),
    }
    assert assistant_launch.assistant_variables("pi", home) == {
        "PI_CODING_AGENT_DIR": str(home / ".pi" / "agent"),
        "PI_SKIP_VERSION_CHECK": "1",
    }


def test_table_holds_no_credential_name() -> None:
    """No assistant's fixed variables carry a credential."""

    home = Path("/ws/home")
    for assistant in ("claude", "codex", "pi"):
        variables = assistant_launch.assistant_variables(assistant, home)
        for name in CREDENTIAL_NAMES:
            assert name not in variables
            for value in variables.values():
                assert name not in value


def test_refusals_name_the_variable(tmp_path: Path) -> None:
    """Escaping homes, a bad TMPDIR and a claude override refuse by variable."""

    plain = tmp_path / "plain-home"
    plain.mkdir()
    with pytest.raises(assistant_launch.AssistantStartRefused) as exc_info:
        _ = assistant_launch.prepare_assistant_environment("codex", _base(plain))
    assert "HOME" in str(exc_info.value)

    _, linked_home = _managed(tmp_path, "wslink")
    far = tmp_path / "far-home"
    far.mkdir()
    shutil.rmtree(linked_home)
    linked_home.symlink_to(far, target_is_directory=True)
    with pytest.raises(assistant_launch.AssistantStartRefused) as exc_info2:
        _ = assistant_launch.prepare_assistant_environment("codex", _base(linked_home))
    assert "HOME" in str(exc_info2.value)

    _, state_home = _managed(tmp_path, "ws2")
    outside = tmp_path / "outside-state"
    outside.mkdir()
    try:
        (state_home / ".codex").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable on this platform")
    with pytest.raises(assistant_launch.AssistantStartRefused) as exc_info3:
        _ = assistant_launch.prepare_assistant_environment(
            "codex", _base(state_home, TMPDIR="/tmp")
        )
    assert "HOME" in str(exc_info3.value)

    _, tmp_home = _managed(tmp_path, "ws3")
    with pytest.raises(assistant_launch.AssistantStartRefused) as exc_info4:
        _ = assistant_launch.prepare_assistant_environment(
            "pi", _base(tmp_home, TMPDIR=str(tmp_path / "L" / "scratch"))
        )
    assert "TMPDIR" in str(exc_info4.value)

    with pytest.raises(assistant_launch.AssistantStartRefused) as exc_info5:
        _ = assistant_launch.prepare_assistant_environment(
            "claude", _base(tmp_home, CLAUDE_CONFIG_DIR="/other")
        )
    assert "CLAUDE_CONFIG_DIR" in str(exc_info5.value)


def test_executable_resolution_and_stale_record(tmp_path: Path) -> None:
    """The first recorded directory with the executable wins; drift fails."""

    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    exe = second / "codex"
    _ = exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    paths = InstallationPaths(directories=(first, second), installation_home=tmp_path)
    path_value = os.pathsep.join([str(first), str(second), "/usr/bin"])
    resolved = assistant_launch.resolve_assistant_executable("codex", paths, path_value)
    assert os.path.realpath(resolved) == os.path.realpath(second / "codex")

    with pytest.raises(assistant_launch.InstallationsRecordChanged):
        _ = assistant_launch.resolve_assistant_executable(
            "codex", paths, os.pathsep.join([str(second), "/usr/bin"])
        )

    empty = tmp_path / "empty"
    empty.mkdir()
    missing_paths = InstallationPaths(directories=(empty,), installation_home=tmp_path)
    with pytest.raises(assistant_launch.AssistantNotInstalled) as exc_info:
        _ = assistant_launch.resolve_assistant_executable(
            "pi", missing_paths, str(empty)
        )
    assert "pi" in str(exc_info.value)


def test_cli_prepare_equals_function(tmp_path: Path) -> None:
    """The prepare CLI prints exactly what the function returns."""

    _, home = _managed(tmp_path)
    base = _base(home, TMPDIR="/tmp")
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "fine_agent.assistant_launch",
            "prepare",
            "--assistant",
            "codex",
        ],
        input=json.dumps(base),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(
        completed.stdout
    ) == assistant_launch.prepare_assistant_environment("codex", base)

    bad = _base(home, TMPDIR=str(tmp_path / "L" / "scratch"))
    refused = subprocess.run(
        [
            sys.executable,
            "-m",
            "fine_agent.assistant_launch",
            "prepare",
            "--assistant",
            "pi",
        ],
        input=json.dumps(bad),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert refused.returncode == 1
    assert refused.stderr.startswith("error: launch-refused: ")
