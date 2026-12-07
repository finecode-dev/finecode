"""CLI refuses directories of another workspace before logging or WM start (P2.1).

A process running under workspace A's interpreter serves ``--workdir`` when
given, else the cwd. Serving B's directory, or a directory containing B's
source, exits 1 naming both workspaces before any log file or WM step. An
unmanaged interpreter, or a directory inside no workspace containing none,
behaves as today.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from finecode_common import env_layout
from tests.managed_fixtures import ManagedTree, make_managed_tree


def _two_workspaces(tmp_path: Path) -> tuple[ManagedTree, ManagedTree]:
    tree_a = make_managed_tree(tmp_path, name="wsA")
    tree_b = make_managed_tree(tmp_path, name="wsB")
    return tree_a, tree_b


def _ref_for(tree: ManagedTree):
    probe = tree.envs_root / ".venvs" / "dev_workspace" / "bin" / "python"
    ref = env_layout.workspace_of_interpreter(probe)
    assert ref is not None
    assert ref.name == tree.wrapper.name
    return ref


def _patch_interpreter(monkeypatch: pytest.MonkeyPatch, ref: object | None) -> None:
    monkeypatch.setattr(env_layout, "workspace_of_interpreter", lambda _prefix: ref)


def _patch_logger(monkeypatch: pytest.MonkeyPatch, calls: list) -> None:
    import finecode.logger_utils as logger_utils

    def _fake_init(*args: Any, **kwargs: Any):
        calls.append((args, kwargs))
        return Path("/nonexistent/cli.log")

    monkeypatch.setattr(logger_utils, "init_logger", _fake_init)


def _stderr(result: Any) -> str:
    try:
        err = result.stderr or ""
    except ValueError:
        err = ""
    out = getattr(result, "output", "") or ""
    return f"{out}\n{err}"


def test_run_workdir_a_from_cwd_in_b_is_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Serving --workdir in the interpreter's own workspace proceeds to the WM step."""
    from finecode.cli import cli
    from finecode.cli_app.commands import run_cmd

    tree_a, tree_b = _two_workspaces(tmp_path)
    _patch_interpreter(monkeypatch, _ref_for(tree_a))
    log_calls: list = []
    _patch_logger(monkeypatch, log_calls)
    run_calls: list = []

    async def _fake_run(workdir_path: Path, *args: Any, **kwargs: Any):
        run_calls.append(workdir_path)
        return types.SimpleNamespace(
            output="",
            return_code=0,
            scope_by_action_source={},
            result_by_project={},
            resolved_payload={},
            projects_requested=None,
        )

    monkeypatch.setattr(run_cmd, "run_actions", _fake_run)
    monkeypatch.chdir(tree_b.source)
    result = CliRunner().invoke(
        cli, ["run", f"--workdir={tree_a.source}", "some_action"]
    )
    assert result.exit_code == 0, _stderr(result)
    assert run_calls == [tree_a.source]


def test_run_workdir_b_refused_before_logging_and_wm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Serving another workspace through --workdir refuses before logging and WM start."""
    from finecode.cli import cli
    from finecode.cli_app.commands import run_cmd

    tree_a, tree_b = _two_workspaces(tmp_path)
    _patch_interpreter(monkeypatch, _ref_for(tree_a))
    log_calls: list = []
    _patch_logger(monkeypatch, log_calls)
    run_calls: list = []

    async def _fake_run(workdir_path: Path, *args: Any, **kwargs: Any):
        run_calls.append(workdir_path)
        return types.SimpleNamespace(
            output="",
            return_code=0,
            scope_by_action_source={},
            result_by_project={},
            resolved_payload={},
            projects_requested=None,
        )

    monkeypatch.setattr(run_cmd, "run_actions", _fake_run)
    monkeypatch.chdir(tree_a.source)
    result = CliRunner().invoke(
        cli, ["run", f"--workdir={tree_b.source}", "some_action"]
    )
    assert result.exit_code == 1, _stderr(result)
    text = _stderr(result)
    assert "other-workspace" in text
    assert "wsA" in text and "wsB" in text
    assert log_calls == []
    assert run_calls == []


def test_version_from_filesystem_root_and_from_l_finecode_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ancestors containing another workspace's source refuse with both names."""
    from finecode.cli import cli
    from finecode.cli_app.commands import version_cmd

    tree_a, _ = _two_workspaces(tmp_path)
    _patch_interpreter(monkeypatch, _ref_for(tree_a))
    log_calls: list = []
    _patch_logger(monkeypatch, log_calls)

    async def _fake_version(*args: Any, **kwargs: Any):
        return "9.9.9"

    monkeypatch.setattr(version_cmd, "get_version", _fake_version)
    for directory in (
        tmp_path,
        tmp_path / "L",
        tmp_path / "L" / "finecode",
    ):
        monkeypatch.chdir(directory)
        result = CliRunner().invoke(cli, ["version"])
        assert result.exit_code == 1, f"{directory}: {_stderr(result)}"
        text = _stderr(result)
        assert "other-workspace" in text
        assert "wsA" in text and "wsB" in text
    assert log_calls == []


_CWD_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("prepare-envs", "--shared-server"),
    ("bootstrap",),
    ("dump-config", "--project", "foo", "--shared-server"),
    ("reload-action", "--shared-server", "--action", "foo"),
    ("restart-runner", "--shared-server", "--all-projects"),
    ("reload-config", "--shared-server", "--all-projects"),
    ("restart-wm", "--shared-server"),
    ("stop-wm", "--shared-server"),
)


def _patch_cwd_command(
    monkeypatch: pytest.MonkeyPatch, command: str, calls: list
) -> None:
    if command == "prepare-envs":
        from finecode.cli_app.commands import prepare_envs_cmd

        async def _fake(*args: Any, **kwargs: Any):
            calls.append(command)

        monkeypatch.setattr(prepare_envs_cmd, "prepare_envs", _fake)
    elif command == "bootstrap":
        from finecode.cli_app.commands import bootstrap_cmd

        async def _fake_bootstrap(*args: Any, **kwargs: Any):
            calls.append(command)

        monkeypatch.setattr(bootstrap_cmd, "bootstrap", _fake_bootstrap)
    elif command == "dump-config":
        from finecode.cli_app.commands import dump_config_cmd

        async def _fake_dump(*args: Any, **kwargs: Any):
            calls.append(command)

        monkeypatch.setattr(dump_config_cmd, "dump_config", _fake_dump)
    else:
        from finecode.cli_app.commands import recover_cmd

        mapping = {
            "reload-action": "reload_action",
            "restart-runner": "restart_runner",
            "reload-config": "reload_config",
            "restart-wm": "restart_wm",
            "stop-wm": "stop_wm",
        }

        async def _fake_recover(*args: Any, **kwargs: Any):
            calls.append(command)

        monkeypatch.setattr(recover_cmd, mapping[command], _fake_recover)


@pytest.mark.parametrize("command", _CWD_COMMANDS)
def test_each_cwd_command_refuses_cwd_in_other_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...]
) -> None:
    """Every cwd-serving command refuses a sibling workspace before logging."""
    from finecode.cli import cli

    tree_a, tree_b = _two_workspaces(tmp_path)
    _patch_interpreter(monkeypatch, _ref_for(tree_a))
    log_calls: list = []
    _patch_logger(monkeypatch, log_calls)
    downstream: list = []
    _patch_cwd_command(monkeypatch, command[0], downstream)
    monkeypatch.chdir(tree_b.source)
    result = CliRunner().invoke(cli, list(command))
    assert result.exit_code == 1, f"{command}: {_stderr(result)}"
    text = _stderr(result)
    assert "other-workspace" in text
    assert "wsA" in text and "wsB" in text
    assert log_calls == []
    assert downstream == []


def test_start_mcp_workdir_b_writes_no_mcp_log_and_no_wm_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The MCP server refuses another workspace before its logger and port file."""
    from finecode.mcp_server import server
    from finecode.mcp_server.cli import start_mcp

    tree_a, tree_b = _two_workspaces(tmp_path)
    _patch_interpreter(monkeypatch, _ref_for(tree_a))
    log_calls: list = []
    _patch_logger(monkeypatch, log_calls)
    start_calls: list = []
    monkeypatch.setattr(server, "start", lambda *a, **k: start_calls.append(True))
    result = CliRunner().invoke(start_mcp, ["--workdir", str(tree_b.source)])
    assert log_calls == []
    assert start_calls == []
    assert result.exit_code == 1, _stderr(result)
    text = _stderr(result)
    assert "other-workspace" in text
    assert "wsA" in text and "wsB" in text


def test_mcp_prepare_wm_not_reached_when_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused MCP workdir never reaches WM preparation."""
    from finecode.mcp_server import server
    from finecode.mcp_server.cli import start_mcp

    tree_a, tree_b = _two_workspaces(tmp_path)
    _patch_interpreter(monkeypatch, _ref_for(tree_a))
    log_calls: list = []
    _patch_logger(monkeypatch, log_calls)
    prepare_calls: list = []

    def _fake_prepare(workdir: Path, port_file: object) -> int:
        prepare_calls.append((workdir, port_file))
        raise AssertionError("prepare_wm must not run for a refused directory")

    monkeypatch.setattr(server, "prepare_wm", _fake_prepare)
    result = CliRunner().invoke(start_mcp, ["--workdir", str(tree_b.source)])
    assert result.exit_code == 1, _stderr(result)
    assert prepare_calls == []
    assert log_calls == []
    text = _stderr(result)
    assert "other-workspace" in text


def test_unmanaged_interpreter_and_unmanaged_directory_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unmanaged interpreters and directories without workspaces behave as today."""
    from finecode.cli import cli
    from finecode.cli_app.commands import version_cmd

    tree_a, _ = _two_workspaces(tmp_path)
    ref_a = _ref_for(tree_a)
    plain = tmp_path / "isolated"
    plain.mkdir()
    log_calls: list = []
    _patch_logger(monkeypatch, log_calls)
    version_calls: list = []

    async def _fake_version(*args: Any, **kwargs: Any):
        version_calls.append(True)
        return "9.9.9"

    monkeypatch.setattr(version_cmd, "get_version", _fake_version)
    # Unmanaged interpreter serves a managed directory.
    _patch_interpreter(monkeypatch, None)
    monkeypatch.chdir(tree_a.source)
    result = CliRunner().invoke(cli, ["version"])
    assert result.exit_code == 0, _stderr(result)
    # Unmanaged interpreter serves an unmanaged directory.
    monkeypatch.chdir(plain)
    result = CliRunner().invoke(cli, ["version"])
    assert result.exit_code == 0, _stderr(result)
    # Managed interpreter serves an unmanaged directory containing nothing.
    _patch_interpreter(monkeypatch, ref_a)
    monkeypatch.chdir(plain)
    result = CliRunner().invoke(cli, ["version"])
    assert result.exit_code == 0, _stderr(result)
    assert len(version_calls) == 3


def test_managed_interpreter_unmanaged_dir_with_workspace_below_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory above the layout's workspaces refuses even though it holds no layout."""
    from finecode.cli import cli
    from finecode.cli_app.commands import version_cmd

    tree_a, _ = _two_workspaces(tmp_path)
    _patch_interpreter(monkeypatch, _ref_for(tree_a))
    log_calls: list = []
    _patch_logger(monkeypatch, log_calls)

    async def _fake_version(*args: Any, **kwargs: Any):
        return "9.9.9"

    monkeypatch.setattr(version_cmd, "get_version", _fake_version)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["version"])
    assert result.exit_code == 1, _stderr(result)
    text = _stderr(result)
    assert "other-workspace" in text
    assert "wsA" in text and "wsB" in text
    assert log_calls == []


def test_managed_python_maps_to_its_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The test helper copies the dev venv so a subprocess maps to that workspace."""
    from tests.managed_fixtures import managed_python

    tree_a, _ = _two_workspaces(tmp_path)
    python_path = managed_python(tree_a)
    assert str(python_path).startswith(str(tree_a.envs_root))
    ref = env_layout.workspace_of_interpreter(python_path.parent.parent.parent)
    # The venv root itself sits under the envs root, so it maps back.
    assert ref is not None
    assert ref.name == "wsA"
    assert sys.executable is not None
