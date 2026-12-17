"""The command environment inside a container (Task 4.7)."""

from __future__ import annotations

import os
from pathlib import Path
from types import ModuleType

import pytest


def _environment_module() -> ModuleType:
    from finecode_hub.boundaries import environment as module  # noqa: PLC0415

    return module


def test_command_environment_is_exactly_the_defined_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment = _environment_module()
    monkeypatch.setenv("MARKER_EVIL", "x")
    wrapper = tmp_path / "layout" / "finecode" / "main"
    layout_root = tmp_path / "layout"
    result = environment.command_environment(wrapper, layout_root)
    assert result == {
        "HOME": str(wrapper / "home"),
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "TMPDIR": f"/tmp/{environment.temp_dir_name(wrapper)}",
        "UV_CACHE_DIR": str(layout_root / ".shared" / "uv-cache"),
        "UV_PYTHON_INSTALL_DIR": str(layout_root / ".shared" / "uv-python"),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": "ssh -o BatchMode=yes",
        "LANG": "C.UTF-8",
    }
    assert "MARKER_EVIL" not in result
    _ = os.environ


def test_temp_dir_name_matches_finecode_common(tmp_path: Path) -> None:
    environment = _environment_module()
    from finecode_common.workspace_environment import (  # noqa: PLC0415
        temp_dir_name as common_name,
    )

    for wrapper in (
        tmp_path / "a" / "main",
        tmp_path / "longer-product-name" / "other-workspace",
        tmp_path / "x" / "y",
    ):
        name = environment.temp_dir_name(wrapper)
        assert name == common_name(wrapper)
        assert len(f"/tmp/{name}".encode()) <= 40
        assert name.startswith("fc-")
