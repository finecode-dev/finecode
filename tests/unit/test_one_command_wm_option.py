"""A1/A2: hidden one-command WM option and CLI plumbing."""

from __future__ import annotations

import ast
import pathlib

from click.testing import CliRunner

from finecode.wm_server import cli as wm_cli


def _unmanaged(monkeypatch) -> None:
    monkeypatch.setattr(
        "finecode_common.env_layout.workspace_of_interpreter",
        lambda prefix: None,
    )


def test_start_wm_server_refuses_one_command_with_detach(monkeypatch):
    """Detached and one-command servers are incompatible lifetimes."""
    _unmanaged(monkeypatch)
    result = CliRunner().invoke(
        wm_cli.start_wm_server, ["--detach", "--one-command-run"]
    )
    assert result.exit_code != 0
    assert "--detach cannot be combined with --one-command-run." in result.output


def test_start_wm_server_passes_one_command_to_standalone(monkeypatch):
    _unmanaged(monkeypatch)
    """The CLI flag reaches the standalone server entry point."""
    import asyncio

    calls: dict = {}

    async def _fake(**kwargs):
        calls.update(kwargs)

    monkeypatch.setattr("finecode.wm_server.wm_server.start_standalone", _fake)
    result = CliRunner().invoke(
        wm_cli.start_wm_server,
        ["--port-file", "/tmp/x.port", "--one-command-run"],
    )
    assert result.exit_code == 0, result.output
    assert calls.get("one_command_run") is True
    calls.clear()
    result = CliRunner().invoke(wm_cli.start_wm_server, ["--port-file", "/tmp/x.port"])
    assert result.exit_code == 0, result.output
    assert calls.get("one_command_run") is False


def test_start_standalone_sets_residency_only_with_option(monkeypatch):
    """A one-command WM owns residency limits derived from the work cap."""
    import asyncio

    from finecode.wm_server import wm_server
    from finecode.wm_server.runner import residency

    seen: dict = {}

    async def _fake_start(ws_context, **kwargs):
        seen["residency"] = ws_context.runner_residency

    monkeypatch.setattr(wm_server, "start", _fake_start)
    asyncio.run(wm_server.start_standalone(one_command_run=True))
    assert isinstance(seen["residency"], residency.RunnerResidency)
    assert seen["residency"].limits.in_flight_limit >= 2
    asyncio.run(wm_server.start_standalone(one_command_run=False))
    assert isinstance(seen["residency"], residency.KeepRunners)


def test_one_command_signal_reaches_no_child_process(monkeypatch):
    """The one-command signal is process-local, never inherited."""
    import asyncio
    import os

    from finecode.wm_server import wm_server

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(wm_server, "start", _noop)
    before = set(os.environ)
    asyncio.run(wm_server.start_standalone(one_command_run=True))
    # start_standalone with patched start returns quickly; env unchanged
    assert set(os.environ) == before
    import inspect

    from finecode_jsonrpc import client as _c

    src = inspect.getsource(_c)
    assert "one-command" not in src


def test_start_own_server_appends_option_only_when_asked(monkeypatch):
    """Only an explicit request adds the hidden argv flag."""
    from finecode.wm_server import wm_lifecycle

    seen: dict = {}

    class _Popen:
        def __init__(self, command, **kwargs):
            seen["cmd"] = command

    monkeypatch.setattr("subprocess.Popen", _Popen)
    monkeypatch.setattr(
        "finecode.wm_server.wm_lifecycle.refuse_wm_start_if_removing"
        if hasattr(wm_lifecycle, "refuse_wm_start_if_removing")
        else "os.getpid",
        lambda *a, **k: None,
        raising=False,
    )
    import pathlib as _pl

    # Patch env_layout refusal to no-op
    import finecode_common.env_layout as _el

    monkeypatch.setattr(_el, "refuse_wm_start_if_removing", lambda *a, **k: None)
    wm_lifecycle.start_own_server(
        _pl.Path("/tmp"), port_file=_pl.Path("/tmp/x.port"), one_command_run=True
    )
    assert "--one-command-run" in seen["cmd"]
    wm_lifecycle.start_own_server(
        _pl.Path("/tmp"), port_file=_pl.Path("/tmp/x.port"), one_command_run=False
    )
    assert "--one-command-run" not in seen["cmd"]


def test_only_run_cmd_requests_one_command_wm():
    """No client except `run` asks for a one-command WM."""
    root = pathlib.Path("src/finecode")
    hits: list[str] = []
    for path in root.rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and getattr(node.func, "attr", "") == "start_own_server"
            ):
                for kw in node.keywords:
                    if kw.arg == "one_command_run":
                        hits.append(str(path))
    assert hits == ["src/finecode/cli_app/commands/run_cmd.py"]


def test_run_cmd_requests_only_streaming_batch():
    """`run` uses a streaming batch against a one-command WM."""
    import inspect

    from finecode.cli_app.commands import run_cmd

    src = inspect.getsource(run_cmd.run_actions)
    assert "one_command_run=True" in src
    assert "run_batch" in src
    assert "partial_result_token" in src
