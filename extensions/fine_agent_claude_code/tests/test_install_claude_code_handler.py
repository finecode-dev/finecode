"""The install-claude-code setup step installs only into recorded directories.

A Claude install that escapes the installation home writes assistant state
into the operator's workspace home, where the next migration would have to
move it again; an install that ignores the record leaves a `claude` the
agent backends refuse to launch. Each outcome -- already present, fresh
install, missing installation home, installer ignoring the record, broken
record -- must land in exactly the right result list.
"""

from __future__ import annotations

import os
import pathlib
import typing
import unittest.mock
from typing import Self

import pytest
from fine_system_setup.setup_system_action import (
    SetupSystemAction,
    SetupSystemRunPayload,
    SetupSystemRunResult,
)
from finecode_extension_api.interfaces import icommandrunner, isetupinstallations
from finecode_extension_api.interfaces.icommandrunner import ICommandRunner
from finecode_extension_api.interfaces.ihttpclient import IHttpClient
from finecode_extension_runner.testing import run_handler

from fine_agent_claude_code import install_claude_code_handler
from fine_agent_claude_code.install_claude_code_handler import InstallClaudeCodeHandler


class _FakeProcess:
    def __init__(self, exit_code: int, stdout: str, stderr: str) -> None:
        self._exit_code = exit_code
        self._stdout = stdout
        self._stderr = stderr

    async def wait_for_end(self, _timeout: float | None = None) -> None:
        return None

    def get_exit_code(self) -> int | None:
        return self._exit_code

    def get_output(self) -> str:
        return self._stdout

    def get_error_output(self) -> str:
        return self._stderr


class _FakeCommandRunner:
    """Serves queued `(exit_code, stdout, stderr)` results, recording each call.

    `on_run` emulates the native installer: it receives the command and the
    spawn environment and may write files, so the test observes where the
    installer would have written. An empty queue raises `AssertionError` so a
    test that forgets a response fails loudly instead of silently changing
    what is being exercised.
    """

    def __init__(
        self,
        responses: list[tuple[int, str, str]],
        *,
        on_run: typing.Callable[[list[str], dict[str, str] | None], None] | None = None,
    ) -> None:
        self._responses = list(responses)
        self._on_run = on_run
        self.calls: list[
            tuple[list[str], pathlib.Path | None, dict[str, str] | None]
        ] = []

    async def run(
        self,
        cmd: icommandrunner.Argv,
        cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None,
        new_process_group: bool = False,
    ) -> _FakeProcess:
        _ = new_process_group  # process groups are not emulated
        icommandrunner.check_argv(cmd)
        self.calls.append((list(cmd), cwd, dict(env) if env is not None else None))
        if self._on_run is not None:
            self._on_run(list(cmd), env)
        assert self._responses, f"no queued response for command: {cmd}"
        exit_code, stdout, stderr = self._responses.pop(0)
        return _FakeProcess(exit_code, stdout, stderr)

    async def run_to_completion(
        self,
        cmd: icommandrunner.Argv,
        cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None,
        _new_process_group: bool = True,
        _input: str | None = None,
        _timeout: float | None = None,
    ) -> typing.Any:
        return await self.run(
            cmd, cwd=cwd, env=env, new_process_group=_new_process_group
        )

    def run_sync(
        self,
        _cmd: icommandrunner.Argv,
        _cwd: pathlib.Path | None = None,
        _env: dict[str, str] | None = None,
    ) -> _FakeProcess:
        raise AssertionError("run_sync is not expected")


class _FakeHttpResponse:
    def __init__(self, text: str) -> None:
        self.text = text

    def raise_for_status(self) -> None:
        return None


class _FakeHttpSession:
    """Stands in for the HTTP session: serves one installer script."""

    def __init__(self, script: str) -> None:
        self._script = script
        self.get_calls: list[str] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get(self, url: str, **kwargs: object) -> _FakeHttpResponse:
        self.get_calls.append(url)
        return _FakeHttpResponse(self._script)


class _FakeHttpClient:
    """Stands in for `IHttpClient`: a session factory, not a direct GET caller."""

    def __init__(self, script: str) -> None:
        self._session = _FakeHttpSession(script)

    def session(self) -> _FakeHttpSession:
        return self._session


class _FakeInstallations:
    """An installations service rooted at scratch directories.

    `directories=None` serves the unmanaged answer (`None`); `error` makes
    `paths()` raise, standing in for a missing or unreadable record. Every
    call is counted so the single-read rule is observable.
    """

    def __init__(
        self,
        directories: tuple[pathlib.Path, ...] | None,
        home: pathlib.Path,
        *,
        error: Exception | None = None,
    ) -> None:
        self._directories = directories
        self._home = home
        self._error = error
        self.paths_calls = 0

    def paths(self) -> typing.Any:
        self.paths_calls += 1
        if self._error is not None:
            raise self._error
        if self._directories is None:
            return None
        return isetupinstallations.InstallationPaths(
            directories=self._directories,
            installation_home=self._home,
        )


def _managed_tree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    """A workspace home plus an installation home with a recorded bin dir.

    Returns `(ws_home, inst_home, inst_bin)`. The workspace home starts empty;
    the ambient `HOME` points at it and `PATH` holds only the recorded bin,
    so any write outside the installation home is visible.
    """
    ws_home = tmp_path / "L" / "finecode" / "ws" / "home"
    ws_home.mkdir(parents=True)
    inst_home = tmp_path / "inst"
    inst_bin = inst_home / ".local" / "bin"
    inst_bin.mkdir(parents=True)
    scratch_tmp = tmp_path / "tmp"
    scratch_tmp.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(ws_home))
    monkeypatch.setenv("TMPDIR", str(scratch_tmp))
    monkeypatch.setenv("PATH", str(inst_bin))
    return ws_home, inst_home, inst_bin


def _patch_which(monkeypatch: pytest.MonkeyPatch, claude: str | None) -> None:
    real_which = install_claude_code_handler.shutil.which

    def fake_which(name: str) -> str | None:
        if name == "claude":
            return claude
        return real_which(name)

    monkeypatch.setattr(install_claude_code_handler.shutil, "which", fake_which)


def _place_claude(inst_bin: pathlib.Path) -> pathlib.Path:
    exe = inst_bin / "claude"
    _ = exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(exe, 0o755)
    return exe


def _construct_with_installations(
    installations: typing.Any,
    runner: typing.Any,
    http_client: typing.Any,
) -> InstallClaudeCodeHandler:
    """Build the handler the way dependency injection will: with `installations`."""
    return InstallClaudeCodeHandler(
        unittest.mock.MagicMock(),
        runner,
        http_client,
        installations=installations,
    )


@pytest.mark.asyncio
async def test_claude_installer_writes_only_under_installation_home(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The installer runs with the installation home and writes nowhere else.

    The native installer follows `$HOME`, so the handler swaps only `HOME` in
    an otherwise complete environment; a fresh workspace home must stay empty
    afterwards, or assistant state has leaked into the workspace.
    """
    ws_home, inst_home, inst_bin = _managed_tree(tmp_path, monkeypatch)
    monkeypatch.setenv("FINECODE_OTLP_ENDPOINT", "http://otel:4318")
    fake = _FakeInstallations((inst_bin,), inst_home)
    runner = _FakeCommandRunner([(0, "", "")])
    http_client = _FakeHttpClient("#!/bin/sh\necho hi\n")
    _ = _construct_with_installations(fake, runner, http_client)

    def emulate_installer(_cmd: list[str], env: dict[str, str] | None) -> None:
        assert env is not None
        home = pathlib.Path(env["HOME"])
        for rel in (
            ".local/bin/claude",
            ".claude/downloads/v",
            ".local/share/claude/d",
        ):
            target = home / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            _ = target.write_text("x", encoding="utf-8")
        os.chmod(home / ".local" / "bin" / "claude", 0o755)

    runner = _FakeCommandRunner([(0, "", "")], on_run=emulate_installer)

    result = await run_handler(
        InstallClaudeCodeHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={
            ICommandRunner: runner,
            IHttpClient: http_client,
            isetupinstallations.ISetupInstallations: fake,
        },
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.installed == ["claude-code"]
    assert result.failed == []
    assert len(runner.calls) == 1
    _cmd, _cwd, env = runner.calls[0]
    assert env is not None
    assert env["HOME"] == str(inst_home)
    assert env["FINECODE_OTLP_ENDPOINT"] == "http://otel:4318"
    assert (inst_bin / "claude").is_file()
    assert list(ws_home.rglob("*")) == []


@pytest.mark.asyncio
async def test_claude_skip_and_install_read_one_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One record read decides both the skip and the install target.

    A second read between the skip check and the installer could observe a
    replaced record, sending the installer somewhere the skip check did not
    approve.
    """
    _ws_home, inst_home, inst_bin = _managed_tree(tmp_path, monkeypatch)
    _patch_which(monkeypatch, None)
    runner = _FakeCommandRunner([(0, "", "")])
    http_client = _FakeHttpClient("#!/bin/sh\n")
    fake = _FakeInstallations(None, inst_home)
    _ = _construct_with_installations(fake, runner, http_client)

    _ = _place_claude(inst_bin)
    present = _FakeInstallations((inst_bin,), inst_home)
    result = await run_handler(
        InstallClaudeCodeHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={
            ICommandRunner: runner,
            IHttpClient: _FakeHttpClient("#!/bin/sh\n"),
            isetupinstallations.ISetupInstallations: present,
        },
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.skipped == ["claude-code"]
    assert present.paths_calls == 1
    (inst_bin / "claude").unlink()

    def emulate_installer(_cmd: list[str], env: dict[str, str] | None) -> None:
        assert env is not None
        target = pathlib.Path(env["HOME"]) / ".local" / "bin" / "claude"
        target.parent.mkdir(parents=True, exist_ok=True)
        _ = target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(target, 0o755)

    installing_runner = _FakeCommandRunner([(0, "", "")], on_run=emulate_installer)
    absent = _FakeInstallations((inst_bin,), inst_home)
    result = await run_handler(
        InstallClaudeCodeHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={
            ICommandRunner: installing_runner,
            IHttpClient: _FakeHttpClient("#!/bin/sh\n"),
            isetupinstallations.ISetupInstallations: absent,
        },
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.installed == ["claude-code"]
    assert absent.paths_calls == 1


@pytest.mark.asyncio
async def test_claude_present_installs_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `claude` already in a recorded directory skips without spawning anything.

    Re-running setup over a working install must change nothing and download
    nothing; otherwise every setup run reinstalls the CLI over a working one.
    """
    _ws_home, inst_home, inst_bin = _managed_tree(tmp_path, monkeypatch)
    _patch_which(monkeypatch, None)
    runner = _FakeCommandRunner([])
    http_client = _FakeHttpClient("#!/bin/sh\n")
    fake = _FakeInstallations((inst_bin,), inst_home)
    _ = _construct_with_installations(fake, runner, http_client)

    _ = _place_claude(inst_bin)

    result = await run_handler(
        InstallClaudeCodeHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={
            ICommandRunner: runner,
            IHttpClient: http_client,
            isetupinstallations.ISetupInstallations: fake,
        },
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.skipped == ["claude-code"]
    assert result.installed == []
    assert result.failed == []
    assert runner.calls == []
    assert http_client.session().get_calls == []


@pytest.mark.asyncio
async def test_missing_installation_home_fails_naming_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An installation home setup never created fails instead of being made.

    The handler never creates the home; only setup provides it, so a missing
    one names itself in the failure rather than being silently created with
    the wrong owner.
    """
    _ws_home, _inst_home, _inst_bin = _managed_tree(tmp_path, monkeypatch)
    missing = tmp_path / "no-such-home"
    runner = _FakeCommandRunner([])
    http_client = _FakeHttpClient("#!/bin/sh\n")
    fake = _FakeInstallations((missing / ".local" / "bin",), missing)
    _ = _construct_with_installations(fake, runner, http_client)

    result = await run_handler(
        InstallClaudeCodeHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={
            ICommandRunner: runner,
            IHttpClient: http_client,
            isetupinstallations.ISetupInstallations: fake,
        },
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.installed == []
    assert len(result.failed) == 1
    assert str(missing) in result.failed[0]
    assert runner.calls == []


@pytest.mark.asyncio
async def test_claude_install_outside_record_fails_naming_bin(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An installer that ignores the installation home fails naming the bin dir.

    When the installer writes `claude` somewhere the record does not cover,
    the backends would refuse to launch it; the setup step must fail naming
    the expected recorded directory instead of reporting success.
    """
    _ws_home, inst_home, inst_bin = _managed_tree(tmp_path, monkeypatch)
    runner = _FakeCommandRunner([(0, "", "")])
    http_client = _FakeHttpClient("#!/bin/sh\n")
    fake = _FakeInstallations((inst_bin,), inst_home)
    _ = _construct_with_installations(fake, runner, http_client)

    elsewhere = tmp_path / "elsewhere" / "bin"
    elsewhere.mkdir(parents=True)

    def emulate_rogue_installer(_cmd: list[str], _env: dict[str, str] | None) -> None:
        target = elsewhere / "claude"
        _ = target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(target, 0o755)

    runner = _FakeCommandRunner([(0, "", "")], on_run=emulate_rogue_installer)

    result = await run_handler(
        InstallClaudeCodeHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={
            ICommandRunner: runner,
            IHttpClient: http_client,
            isetupinstallations.ISetupInstallations: fake,
        },
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.installed == []
    assert len(result.failed) == 1
    assert str(inst_bin) in result.failed[0]


@pytest.mark.asyncio
async def test_record_under_layout_root_fails(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record the reader refuses fails the step with the record's own text.

    A recorded path under the layout root can never hold an installed
    assistant; the handler reports the refusal instead of installing over it.
    """
    _ws_home, _inst_home, _inst_bin = _managed_tree(tmp_path, monkeypatch)
    runner = _FakeCommandRunner([])
    http_client = _FakeHttpClient("#!/bin/sh\n")
    error = isetupinstallations.InstallationsRecordError(
        str(tmp_path / "finecode-workspace-user.toml"),
        f"{tmp_path}/L is under the layout root",
    )
    fake = _FakeInstallations(None, _inst_home, error=error)
    _ = _construct_with_installations(fake, runner, http_client)

    result = await run_handler(
        InstallClaudeCodeHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={
            ICommandRunner: runner,
            IHttpClient: http_client,
            isetupinstallations.ISetupInstallations: fake,
        },
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.installed == []
    assert result.skipped == []
    assert len(result.failed) == 1
    assert str(error) in result.failed[0]
    assert runner.calls == []


@pytest.mark.asyncio
async def test_unmanaged_install_unchanged(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a record the step installs exactly as it always has.

    Unmanaged workspaces keep the `shutil.which` skip and the inherited
    installer environment; the record changes nothing for them.
    """
    _patch_which(monkeypatch, None)
    runner = _FakeCommandRunner([(0, "", "")])
    http_client = _FakeHttpClient("#!/bin/sh\necho hi\n")

    result = await run_handler(
        InstallClaudeCodeHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={
            ICommandRunner: runner,
            IHttpClient: http_client,
        },
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.installed == ["claude-code"]
    assert result.failed == []
    assert len(runner.calls) == 1
    cmd, _cwd, env = runner.calls[0]
    assert cmd[0] == "bash"
    assert env is None
