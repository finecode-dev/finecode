"""The install-codex setup step reports skip, install, or failure correctly.

A broken install report leaves the operator believing Codex is ready when it is
not, so each outcome -- already present, fresh install, missing npm, failed npm
run, unstartable npm -- must land in exactly the right result list.
"""

from __future__ import annotations

import os
import pathlib
import typing
import unittest.mock

import pytest
from fine_system_setup.setup_system_action import (
    SetupSystemAction,
    SetupSystemRunPayload,
    SetupSystemRunResult,
)
from finecode_extension_api import code_action
from finecode_extension_api.interfaces import icommandrunner, isetupinstallations
from finecode_extension_api.interfaces.icommandrunner import ICommandRunner
from finecode_extension_runner.testing import run_handler

from fine_agent_codex import InstallCodexHandler, install_codex_handler


class _FakeProcess:
    def __init__(self, exit_code: int, stdout: str, stderr: str) -> None:
        self._exit_code = exit_code
        self._stdout = stdout
        self._stderr = stderr

    async def wait_for_end(self, timeout: float | None = None) -> None:
        return None

    def get_exit_code(self) -> int | None:
        return self._exit_code

    def get_output(self) -> str:
        return self._stdout

    def get_error_output(self) -> str:
        return self._stderr


class _FakeCommandRunner:
    """Serves queued `(exit_code, stdout, stderr)` results, recording each call.

    An empty queue raises `AssertionError` so a test that forgets a response
    fails loudly instead of silently changing what is being exercised.
    """

    def __init__(self, responses: list[tuple[int, str, str]]) -> None:
        self._responses = list(responses)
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
        icommandrunner.check_argv(cmd)
        self.calls.append((list(cmd), cwd, env))
        assert self._responses, f"no queued response for command: {cmd}"
        exit_code, stdout, stderr = self._responses.pop(0)
        return _FakeProcess(exit_code, stdout, stderr)

    async def run_to_completion(
        self,
        cmd: icommandrunner.Argv,
        cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None,
        new_process_group: bool = True,
        input: str | None = None,
        timeout: float | None = None,
    ) -> typing.Any:
        return await self.run(
            cmd, cwd=cwd, env=env, new_process_group=new_process_group
        )

    def run_sync(
        self,
        cmd: icommandrunner.Argv,
        cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None,
    ) -> _FakeProcess:
        raise AssertionError("run_sync is not expected")


class _RaisingCommandRunner:
    """Raises the given exception from `run()`, recording the call."""

    def __init__(self, error: Exception) -> None:
        self._error = error
        self.calls: list[list[str]] = []

    async def run(
        self,
        cmd: icommandrunner.Argv,
        cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None,
        new_process_group: bool = False,
    ) -> _FakeProcess:
        icommandrunner.check_argv(cmd)
        self.calls.append(list(cmd))
        raise self._error

    async def run_to_completion(
        self,
        cmd: icommandrunner.Argv,
        cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None,
        new_process_group: bool = True,
        input: str | None = None,
        timeout: float | None = None,
    ) -> typing.Any:
        return await self.run(
            cmd, cwd=cwd, env=env, new_process_group=new_process_group
        )

    def run_sync(
        self,
        cmd: icommandrunner.Argv,
        cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None,
    ) -> _FakeProcess:
        raise AssertionError("run_sync is not expected")


def _patch_which(
    monkeypatch: pytest.MonkeyPatch, codex: str | None, npm: str | None
) -> None:
    mapping = {"codex": codex, "npm": npm}

    def fake_which(name: str) -> str | None:
        return mapping.get(name)

    monkeypatch.setattr(install_codex_handler.shutil, "which", fake_which)


@pytest.mark.asyncio
async def test_present_codex_is_skipped_without_spawning_anything(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Re-running setup where Codex is already installed changes nothing and spawns nothing.

    Without the skip, every setup run would reinstall the CLI over a working
    install and report a fresh install that never happened.
    """
    _patch_which(monkeypatch, codex="/fake/bin/codex", npm="/fake/bin/npm")
    runner = _FakeCommandRunner([])

    result = await run_handler(
        InstallCodexHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={ICommandRunner: runner},
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.installed == []
    assert result.skipped == ["codex"]
    assert result.failed == []
    assert runner.calls == []


@pytest.mark.asyncio
async def test_missing_codex_is_installed_with_a_single_global_npm_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A machine without Codex ends up with it installed after one npm invocation.

    The exact install command is the contract other tooling relies on; a wrong
    flag or package name here silently installs the wrong thing.
    """
    _patch_which(monkeypatch, codex=None, npm="/fake/bin/npm")
    runner = _FakeCommandRunner([(0, "", "")])

    result = await run_handler(
        InstallCodexHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={ICommandRunner: runner},
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.installed == ["codex"]
    assert result.skipped == []
    assert result.failed == []
    assert [list(cmd) for cmd, _cwd, _env in runner.calls] == [
        ["npm", "install", "-g", "--ignore-scripts", "@openai/codex"]
    ]


@pytest.mark.asyncio
async def test_missing_npm_fails_with_guidance_and_spawns_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Without npm the step fails with an actionable message instead of a shell error.

    Attempting the install anyway would surface as an opaque spawn failure; naming
    Node.js tells the operator exactly what to install first.
    """
    _patch_which(monkeypatch, codex=None, npm=None)
    runner = _FakeCommandRunner([])

    result = await run_handler(
        InstallCodexHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={ICommandRunner: runner},
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.failed == ["codex: npm not found in PATH, install Node.js first"]
    assert result.installed == []
    assert result.skipped == []
    assert result.return_code == code_action.RunReturnCode.ERROR
    assert runner.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stdout", "stderr", "expected"),
    [
        ("", "E404 boom\n", "codex: E404 boom"),
        ("out msg", "", "codex: out msg"),
    ],
)
async def test_failed_npm_run_reports_the_command_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    stdout: str,
    stderr: str,
    expected: str,
) -> None:
    """A failed npm install surfaces npm's own error text in the result.

    An empty explanation would leave the operator with a red step and no hint
    whether the registry, the network, or permissions caused it.
    """
    _patch_which(monkeypatch, codex=None, npm="/fake/bin/npm")
    runner = _FakeCommandRunner([(1, stdout, stderr)])

    result = await run_handler(
        InstallCodexHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={ICommandRunner: runner},
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.failed == [expected]
    assert result.installed == []


@pytest.mark.asyncio
async def test_unstartable_npm_reports_which_program_could_not_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """An npm that cannot even start is reported as a spawn failure naming npm.

    A vanished executable between the PATH check and the spawn would otherwise
    escape as an unhandled exception instead of a collected setup failure.
    """
    _patch_which(monkeypatch, codex=None, npm="/fake/bin/npm")
    runner = _RaisingCommandRunner(
        icommandrunner.ProgramStartError(
            "npm", None, FileNotFoundError(2, "No such file or directory")
        )
    )

    result = await run_handler(
        InstallCodexHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={ICommandRunner: runner},
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.failed == ["codex: could not start npm: No such file or directory"]
    assert result.installed == []


class _FakeInstallations:
    """An installations service rooted at scratch directories.

    `directories=None` serves the unmanaged answer (`None`); `error` makes
    `paths()` raise, standing in for a missing or unreadable record.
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

    def paths(self) -> typing.Any:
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
) -> tuple[pathlib.Path, pathlib.Path]:
    """A workspace home plus one recorded directory on `PATH`.

    Returns `(ws_home, install_bin)`. The ambient `HOME` points at the
    workspace home and `PATH` holds only the recorded bin, so the stale-record
    check sees exactly the recorded directories.
    """
    ws_home = tmp_path / "L" / "finecode" / "ws" / "home"
    ws_home.mkdir(parents=True)
    install_bin = tmp_path / "inst" / "bin"
    install_bin.mkdir(parents=True)
    scratch_tmp = tmp_path / "tmp"
    scratch_tmp.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(ws_home))
    monkeypatch.setenv("TMPDIR", str(scratch_tmp))
    monkeypatch.setenv("PATH", str(install_bin))
    return ws_home, install_bin


def _place_exe(directory: pathlib.Path, name: str) -> pathlib.Path:
    exe = directory / name
    _ = exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(exe, 0o755)
    return exe


def _construct_with_installations(
    installations: typing.Any,
) -> InstallCodexHandler:
    """Build the handler the way dependency injection will: with `installations`."""
    return InstallCodexHandler(
        unittest.mock.MagicMock(),
        unittest.mock.MagicMock(),
        installations=installations,
    )


@pytest.mark.asyncio
async def test_install_with_explicit_prefix_despite_npmrc(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A managed install names its own prefix, ignoring a hostile `.npmrc`.

    The workspace home's `.npmrc` may set `prefix` to anywhere; the explicit
    `--prefix` on the command line wins over the file, so the package lands
    in the recorded prefix. The spawn inherits the environment unchanged.
    """
    ws_home, install_bin = _managed_tree(tmp_path, monkeypatch)
    _ = (ws_home / ".npmrc").write_text("prefix=/elsewhere\n", encoding="utf-8")
    npm = _place_exe(install_bin, "npm")
    runner = _FakeCommandRunner([(0, "", "")])
    fake = _FakeInstallations((install_bin,), tmp_path / "inst")
    _ = _construct_with_installations(fake)

    result = await run_handler(
        InstallCodexHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={
            ICommandRunner: runner,
            isetupinstallations.ISetupInstallations: fake,
        },
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.installed == ["codex"]
    assert result.failed == []
    assert [list(cmd) for cmd, _cwd, _env in runner.calls] == [
        [
            str(npm),
            "install",
            "-g",
            "--prefix",
            str(install_bin.parent),
            "--ignore-scripts",
            "@openai/codex",
        ]
    ]
    assert runner.calls[0][2] is None


@pytest.mark.asyncio
async def test_npm_missing_fails_naming_npm(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an `npm` in a recorded directory the step fails naming `npm`.

    Falling back to a `PATH` lookup would install through an npm outside the
    record, whose prefix the handler does not control.
    """
    _ws_home, install_bin = _managed_tree(tmp_path, monkeypatch)
    runner = _FakeCommandRunner([])
    fake = _FakeInstallations((install_bin,), tmp_path / "inst")
    _ = _construct_with_installations(fake)

    result = await run_handler(
        InstallCodexHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={
            ICommandRunner: runner,
            isetupinstallations.ISetupInstallations: fake,
        },
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.installed == []
    assert len(result.failed) == 1
    assert "npm" in result.failed[0]
    assert runner.calls == []


@pytest.mark.asyncio
async def test_record_under_layout_root_fails(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record the reader refuses fails the step with the record's own text.

    A recorded path under the layout root can never hold an installed
    assistant; the handler reports the refusal instead of installing over it.
    """
    _ws_home, _install_bin = _managed_tree(tmp_path, monkeypatch)
    runner = _FakeCommandRunner([])
    error = isetupinstallations.InstallationsRecordError(
        str(tmp_path / "finecode-workspace-user.toml"),
        f"{tmp_path}/L is under the layout root",
    )
    fake = _FakeInstallations(None, tmp_path / "inst", error=error)
    _ = _construct_with_installations(fake)

    result = await run_handler(
        InstallCodexHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={
            ICommandRunner: runner,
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

    Unmanaged workspaces keep the `shutil.which` skip, the `PATH` npm lookup
    and the bare global install without an explicit prefix.
    """
    _patch_which(monkeypatch, codex=None, npm="/fake/bin/npm")
    runner = _FakeCommandRunner([(0, "", "")])

    result = await run_handler(
        InstallCodexHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={ICommandRunner: runner},
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.installed == ["codex"]
    assert result.failed == []
    assert [list(cmd) for cmd, _cwd, _env in runner.calls] == [
        ["npm", "install", "-g", "--ignore-scripts", "@openai/codex"]
    ]


@pytest.mark.asyncio
async def test_codex_present_installs_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `codex` already in a recorded directory skips without spawning anything.

    Re-running setup over a working install must change nothing; otherwise
    every setup run reinstalls the CLI over a working one.
    """
    _ws_home, install_bin = _managed_tree(tmp_path, monkeypatch)
    _ = _place_exe(install_bin, "codex")
    _ = _place_exe(install_bin, "npm")
    runner = _FakeCommandRunner([])
    fake = _FakeInstallations((install_bin,), tmp_path / "inst")
    _ = _construct_with_installations(fake)

    result = await run_handler(
        InstallCodexHandler,
        SetupSystemRunPayload(),
        action_cls=SetupSystemAction,
        project_dir=tmp_path,
        service_overrides={
            ICommandRunner: runner,
            isetupinstallations.ISetupInstallations: fake,
        },
    )

    assert isinstance(result, SetupSystemRunResult)
    assert result.skipped == ["codex"]
    assert result.installed == []
    assert result.failed == []
    assert runner.calls == []
