"""ADR-0112 hardlink-reuse proof in the uv installer (P4.2, P4.4).

In a managed workspace the installer proves the cache link before
installing, passes `--link-mode=hardlink`, and verifies shared inodes
afterwards. Every failure names the env and the condition; unmanaged
installs run exactly as before.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fine_envs import install_deps_in_env_action
from finecode_extension_api.interfaces import (
    icommandrunner,
    ilogger,
    imanagedenvlayout,
)
from finecode_extension_api.resource_uri import path_to_resource_uri
from finecode_extension_runner.testing import NoOpLogger, run_handler

from fine_python_uv._uv_common import get_uv_executable
from fine_python_uv.install_deps_in_env_handler import (
    UvInstallDepsInEnvHandler,
    UvInstallDepsInEnvHandlerConfig,
)


def _make_managed_source(tmp_path: Path) -> Path:
    """Minimal S1 declaration (inline: extension envs cannot import `tests.*`)."""
    wrapper = tmp_path / "L" / "finecode" / "ws"
    source = wrapper / "source"
    (source / ".git" / "finecode").mkdir(parents=True)
    (wrapper / "finecode-layout.toml").write_text(
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{wrapper.resolve().as_posix()}"\n',
        encoding="utf-8",
    )
    (source / ".git" / "finecode" / "managed-workspace.toml").write_text(
        "format_version = 1\nlayout_file = '../finecode-layout.toml'\n",
        encoding="utf-8",
    )
    return source


def _managed_env(source: Path, env: str) -> Path:
    """Literal managed address for the fixtures' root project."""
    return source.parent / "envs" / ".venvs" / env


class _FakeProcess:
    def __init__(self, exit_code: int = 0, output: str = "") -> None:
        self._exit_code = exit_code
        self._output = output

    def get_exit_code(self) -> int | None:
        return self._exit_code

    def get_output(self) -> str:
        return self._output

    def get_error_output(self) -> str:
        return ""


class _ScriptedCommandRunner:
    """Fake runner answering `uv cache dir` and installs from a script."""

    def __init__(self, cache_dir: Path, install_exit: int = 0) -> None:
        self.cache_dir = cache_dir
        self.install_exit = install_exit
        self.commands: list[list[str]] = []

    async def run(self, cmd, cwd=None, env=None) -> _FakeProcess:
        raise NotImplementedError

    async def run_to_completion(
        self,
        cmd,
        cwd=None,
        env=None,
        new_process_group=True,
        input=None,
        timeout=None,
    ) -> _FakeProcess:
        self.commands.append([str(c) for c in cmd])
        if len(cmd) > 2 and cmd[1] == "cache":
            return _FakeProcess(0, str(self.cache_dir))
        return _FakeProcess(self.install_exit, "")

    def run_sync(self, cmd, cwd=None, env=None) -> Any:
        raise NotImplementedError


def _payload(
    project_dir: Path, venv_dir: Path, name: str = "sibling"
) -> install_deps_in_env_action.InstallDepsInEnvRunPayload:
    return install_deps_in_env_action.InstallDepsInEnvRunPayload(
        env_name=name,
        venv_dir_path=path_to_resource_uri(venv_dir),
        project_dir_path=path_to_resource_uri(project_dir),
        dependencies=[],
    )


def _overrides(runner: _ScriptedCommandRunner) -> dict[type, Any]:
    return {
        icommandrunner.ICommandRunner: runner,
        ilogger.ILogger: NoOpLogger(),
    }


async def _run_managed(
    tmp_path: Path,
    runner: _ScriptedCommandRunner,
    project_dir: Path | None = None,
    venv_dir: Path | None = None,
) -> Any:
    source = project_dir or _make_managed_source(tmp_path)
    venv = venv_dir or _managed_env(source, "sibling")
    venv.mkdir(parents=True, exist_ok=True)
    return await run_handler(
        UvInstallDepsInEnvHandler,
        _payload(source, venv),
        action_cls=install_deps_in_env_action.InstallDepsInEnvAction,
        project_dir=source,
        service_overrides=_overrides(runner),
        handler_config={"find_links": None, "editable_mode": None},
    )


async def test_managed_install_proves_reuse_and_passes_hardlink_flag(
    tmp_path: pathlib.Path,
) -> None:
    """A managed install probes first, passes --link-mode=hardlink, verifies."""
    cache = tmp_path / "cache"
    cache.mkdir()
    venv_parent = tmp_path / "venvs"
    venv_parent.mkdir()
    runner = _ScriptedCommandRunner(cache)
    source = _make_managed_source(tmp_path)
    venv = _managed_env(source, "sibling")
    venv.mkdir(parents=True, exist_ok=True)

    result = await run_handler(
        UvInstallDepsInEnvHandler,
        _payload(source, venv),
        action_cls=install_deps_in_env_action.InstallDepsInEnvAction,
        project_dir=source,
        service_overrides=_overrides(runner),
        handler_config={"find_links": None, "editable_mode": None},
    )

    assert result is not None
    assert result.errors == []
    assert runner.commands[0][1:3] == ["cache", "dir"]
    install_cmd = runner.commands[1]
    assert "--link-mode=hardlink" in install_cmd


async def test_managed_probe_failure_names_condition_and_env(
    tmp_path: pathlib.Path,
) -> None:
    """An unusable cache refuses before uv runs, naming env and condition."""
    cache_file = tmp_path / "cache-file"
    cache_file.write_text("not a dir", encoding="utf-8")
    runner = _ScriptedCommandRunner(cache_file)

    result = await _run_managed(tmp_path, runner)

    assert result is not None
    assert result.errors
    assert "sibling" in result.errors[0]
    assert "cache-dir-missing" in result.errors[0]
    assert len(runner.commands) == 1  # only `uv cache dir`; no install ran


async def test_managed_verify_failure_after_zero_exit(
    tmp_path: pathlib.Path,
) -> None:
    """A copied payload fails verification after a zero-exit install."""
    cache = tmp_path / "cache"
    archive_payload = cache / "archive-v0" / "ab12" / "pkg" / "__init__.py"
    archive_payload.parent.mkdir(parents=True)
    archive_payload.write_bytes(b"payload")
    dist = cache / "archive-v0" / "ab12" / "pkg-1.0.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text("Name: pkg\n", encoding="utf-8")
    (dist / "RECORD").write_text("pkg/__init__.py,,\n", encoding="utf-8")
    runner = _ScriptedCommandRunner(cache)
    source = _make_managed_source(tmp_path)
    venv = _managed_env(source, "sibling")
    site = venv / "lib" / "python3.11" / "site-packages"
    env_dist = site / "pkg-1.0.dist-info"
    env_dist.mkdir(parents=True)
    (env_dist / "METADATA").write_text("Name: pkg\n", encoding="utf-8")
    (env_dist / "RECORD").write_text("pkg/__init__.py,,\n", encoding="utf-8")
    payload_file = site / "pkg" / "__init__.py"
    payload_file.parent.mkdir(parents=True)
    payload_file.write_bytes(b"payload")

    result = await run_handler(
        UvInstallDepsInEnvHandler,
        _payload(source, venv),
        action_cls=install_deps_in_env_action.InstallDepsInEnvAction,
        project_dir=source,
        service_overrides=_overrides(runner),
        handler_config={"find_links": None, "editable_mode": None},
    )

    assert result is not None
    assert result.errors
    assert "payload-copied" in result.errors[0]
    assert "sibling" in result.errors[0]


def test_hardlink_flag_absent_by_default() -> None:
    """Unmanaged installs build the exact argv as before (no new flag)."""
    handler = UvInstallDepsInEnvHandler(
        config=UvInstallDepsInEnvHandlerConfig(),
        command_runner=None,  # type: ignore[arg-type]
        logger=None,  # type: ignore[arg-type]
        managed_env_layout=None,  # type: ignore[arg-type]
    )
    cmd = handler._construct_uv_install_cmd(
        uv_executable=Path("uv"),
        venv_dir_path=Path("/tmp/x/.venvs/e"),
        dependencies=[],
    )
    assert "--link-mode=hardlink" not in cmd


# ---------------------------------------------------------------------------
# Real-uv integration: offline synthetic wheel, managed fixture
# ---------------------------------------------------------------------------


class _RealProcess:
    def __init__(self, exit_code: int, output: str, error: str) -> None:
        self._exit_code = exit_code
        self._output = output
        self._error = error

    def get_exit_code(self) -> int | None:
        return self._exit_code

    def get_output(self) -> str:
        return self._output

    def get_error_output(self) -> str:
        return self._error


class _RealCommandRunner:
    """Executes argv for real, inheriting the test process environment."""

    async def run(self, cmd, cwd=None, env=None) -> _RealProcess:
        raise NotImplementedError

    async def run_to_completion(
        self,
        cmd,
        cwd=None,
        env=None,
        new_process_group=True,
        input=None,
        timeout=None,
    ) -> _RealProcess:
        merged = dict(os.environ)
        if env:
            merged.update(env)
        proc = await asyncio.create_subprocess_exec(
            *[str(c) for c in cmd],
            cwd=str(cwd) if cwd is not None else None,
            env=merged,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate(
            input.encode() if isinstance(input, str) else input
        )
        return _RealProcess(proc.returncode or 0, out.decode(), err.decode())

    def run_sync(self, cmd, cwd=None, env=None) -> Any:
        raise NotImplementedError


def _build_synthetic_wheel(wheel_dir: Path) -> None:
    name, version = "finecoctestpkg", "0.1"
    dist_info = f"{name}-{version}.dist-info"
    init = f"{name}/__init__.py".encode()
    init_code = b"VALUE = 42\n"
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n".encode()
    wheel_meta = (
        b"Wheel-Version: 1.0\nGenerator: managed-reuse-test\n"
        b"Root-Is-Purelib: true\nTag: py3-none-any\n"
    )

    def record_row(path: str, data: bytes) -> str:
        digest = (
            base64.urlsafe_b64encode(hashlib.sha256(data).digest())
            .rstrip(b"=")
            .decode()
        )
        return f"{path},sha256={digest},{len(data)}"

    rows = [
        record_row(f"{name}/__init__.py", init_code) + "\n",
        record_row(f"{dist_info}/METADATA", metadata) + "\n",
        record_row(f"{dist_info}/WHEEL", wheel_meta) + "\n",
    ]
    record = "".join(rows) + f"{dist_info}/RECORD,,\n"
    wheel_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(
        wheel_dir / f"{name}-{version}-py3-none-any.whl", "w", zipfile.ZIP_DEFLATED
    ) as zf:
        zf.writestr(f"{name}/__init__.py", init_code)
        zf.writestr(f"{dist_info}/METADATA", metadata)
        zf.writestr(f"{dist_info}/WHEEL", wheel_meta)
        zf.writestr(f"{dist_info}/RECORD", record)


def _run_uv(args: list[str], cwd: Path, env: dict[str, str]) -> None:
    merged = dict(os.environ)
    merged.update(env)
    completed = subprocess.run(
        [str(get_uv_executable()), *args],
        cwd=cwd,
        env=merged,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert completed.returncode == 0, (
        f"uv {' '.join(args)} failed:\n{completed.stdout}\n{completed.stderr}"
    )


def _installed_identity(venv: Path, dist_name: str, rel: str) -> tuple[int, int]:
    for site in list(venv.glob("lib/python*/site-packages")) + [
        venv / "Lib" / "site-packages"
    ]:
        candidate = site / rel
        if candidate.exists():
            st = candidate.stat()
            return (st.st_dev, st.st_ino)
    raise AssertionError(f"{rel} not installed in {venv}")


def _cache_identity_for(cache: Path, dist_name: str, rel: str) -> tuple[int, int]:
    archive = cache / "archive-v0"
    for entry in archive.iterdir():
        candidate = entry / rel
        if candidate.exists() and (entry / dist_name).is_dir():
            st = candidate.stat()
            return (st.st_dev, st.st_ino)
    raise AssertionError(f"{rel} of {dist_name} not found in cache {cache}")


async def _real_install(
    source: Path,
    venv: Path,
    wheel_dir: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    """Run the real handler with an isolated uv cache."""
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    _run_uv(["venv", str(venv)], cwd=source, env={"UV_CACHE_DIR": str(cache)})
    return await run_handler(
        UvInstallDepsInEnvHandler,
        install_deps_in_env_action.InstallDepsInEnvRunPayload(
            env_name=venv.name,
            venv_dir_path=path_to_resource_uri(venv),
            project_dir_path=path_to_resource_uri(source),
            dependencies=[
                install_deps_in_env_action.Dependency(
                    name="finecoctestpkg",
                    version_or_source="",
                    editable=False,
                    extras=[],
                )
            ],
        ),
        action_cls=install_deps_in_env_action.InstallDepsInEnvAction,
        project_dir=source,
        service_overrides={
            icommandrunner.ICommandRunner: _RealCommandRunner(),
            ilogger.ILogger: NoOpLogger(),
        },
        handler_config={"find_links": [str(wheel_dir)], "editable_mode": None},
    )


async def test_real_install_shares_inodes_with_cache(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An offline wheel install into a managed env shares inodes (AC 5)."""
    source = _make_managed_source(tmp_path)
    venv = _managed_env(source, "sibling")
    wheel_dir = tmp_path / "wheels"
    _build_synthetic_wheel(wheel_dir)
    cache = tmp_path / "uv-cache"

    result = await _real_install(source, venv, wheel_dir, cache, monkeypatch)

    assert result is not None
    assert result.errors == []
    installed = _installed_identity(
        venv, "finecoctestpkg-0.1.dist-info", "finecoctestpkg/__init__.py"
    )
    cached = _cache_identity_for(
        cache, "finecoctestpkg-0.1.dist-info", "finecoctestpkg/__init__.py"
    )
    assert installed == cached


async def test_real_install_cross_device_cache_fails_named(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cache on another device fails with link-probe-failed (AC 5)."""
    repo_root = Path(__file__).resolve().parents[3]
    if os.stat(repo_root).st_dev == os.stat(tmp_path).st_dev:
        pytest.skip("checkout and tmp share a device")
    holder = Path(tempfile.mkdtemp(dir=repo_root, prefix=".reuse-cache-"))
    try:
        source = _make_managed_source(tmp_path)
        venv = _managed_env(source, "sibling")
        wheel_dir = tmp_path / "wheels"
        _build_synthetic_wheel(wheel_dir)

        result = await _real_install(source, venv, wheel_dir, holder, monkeypatch)
    finally:
        shutil.rmtree(holder, ignore_errors=True)

    assert result is not None
    assert result.errors
    assert "link-probe-failed" in result.errors[0]
    assert "sibling" in result.errors[0]


def test_real_install_skipped_without_uv(tmp_path: Path) -> None:
    """The real-uv tests need the uv binary next to the test interpreter."""
    assert get_uv_executable().exists()
    assert sys.version_info >= (3, 11)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _flag_only_source(tmp_path: Path) -> Path:
    source = tmp_path / "flagonly" / "source"
    _write_text(
        source / ".git" / "finecode" / "managed-workspace.toml",
        "format_version = 1\nlayout_file = 'x.toml'\n",
    )
    return source


def _other_path_source(tmp_path: Path) -> Path:
    source = _make_managed_source(tmp_path)
    wrapper = source.parent
    _write_text(
        wrapper / "finecode-layout.toml",
        "format_version = 1\nsource_root = 'source'\n"
        "envs_root = 'envs'\nmounted_at = '/elsewhere/wrapper'\n",
    )
    return source


async def test_answers_for_payload_project_not_session_project(
    tmp_path: Path,
) -> None:
    """The managed decision follows the payload project, not the session's."""
    source = _make_managed_source(tmp_path)
    venv = _managed_env(source, "sibling")
    venv.mkdir(parents=True, exist_ok=True)
    cache = tmp_path / "cache"
    cache.mkdir()
    runner = _ScriptedCommandRunner(cache)

    session_plain = tmp_path / "plain-session"
    session_plain.mkdir()
    result = await run_handler(
        UvInstallDepsInEnvHandler,
        _payload(source, venv),
        action_cls=install_deps_in_env_action.InstallDepsInEnvAction,
        project_dir=session_plain,
        service_overrides=_overrides(runner),
        handler_config={"find_links": None, "editable_mode": None},
    )
    assert result is not None
    assert result.errors == []
    assert any("--link-mode=hardlink" in cmd for cmd in runner.commands)

    plain = tmp_path / "plain-payload"
    plain_venv = plain / ".venvs" / "sibling"
    plain_venv.mkdir(parents=True)
    runner2 = _ScriptedCommandRunner(tmp_path / "cache2")
    result2 = await run_handler(
        UvInstallDepsInEnvHandler,
        _payload(plain, plain_venv),
        action_cls=install_deps_in_env_action.InstallDepsInEnvAction,
        project_dir=source,
        service_overrides=_overrides(runner2),
        handler_config={"find_links": None, "editable_mode": None},
    )
    assert result2 is not None
    assert result2.errors == []
    assert all("--link-mode=hardlink" not in cmd for cmd in runner2.commands)


@pytest.mark.parametrize(
    ("fixture", "case"),
    [
        pytest.param("flag", "flag-without-layout", id="flag-without-layout"),
        pytest.param("other", "seen-at-other-path", id="seen-at-other-path"),
    ],
)
async def test_refusal_cases_return_named_error(
    tmp_path: Path, fixture: str, case: str
) -> None:
    """S3 and S4 return FineCode case and message, run nothing, write nothing."""
    source = (
        _flag_only_source(tmp_path)
        if fixture == "flag"
        else _other_path_source(tmp_path)
    )
    venv = tmp_path / "venv-target"
    before = set(venv.rglob("*")) if venv.exists() else set()

    class _RefusingRunner(_ScriptedCommandRunner):
        def __init__(self) -> None:
            super().__init__(tmp_path / "cache")

        async def run_to_completion(self, cmd, cwd=None, env=None, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("no command may run on refusal")

    result = await run_handler(
        UvInstallDepsInEnvHandler,
        _payload(source, venv),
        action_cls=install_deps_in_env_action.InstallDepsInEnvAction,
        project_dir=source,
        service_overrides=_overrides(_RefusingRunner()),
        handler_config={"find_links": None, "editable_mode": None},
    )
    assert result is not None
    assert result.errors
    assert result.errors[0].startswith(f"FineCode: {case}:")
    after = set(venv.rglob("*")) if venv.exists() else set()
    assert after == before


@pytest.mark.parametrize("managed", [True, False], ids=["managed", "unmanaged"])
async def test_unbound_service_fails_named(tmp_path: Path, managed: bool) -> None:
    """Without a binding the handler fails naming IManagedEnvLayout."""
    if managed:
        project = _make_managed_source(tmp_path)
        venv = _managed_env(project, "sibling")
    else:
        project = tmp_path / "plain"
        venv = project / ".venvs" / "sibling"
    venv.mkdir(parents=True, exist_ok=True)
    runner = _ScriptedCommandRunner(tmp_path / "cache")
    with pytest.raises(Exception) as exc_info:
        _ = await run_handler(
            UvInstallDepsInEnvHandler,
            _payload(project, venv),
            action_cls=install_deps_in_env_action.InstallDepsInEnvAction,
            project_dir=project,
            service_overrides=_overrides(runner),
            handler_config={"find_links": None, "editable_mode": None},
            unbound_services={imanagedenvlayout.IManagedEnvLayout},
        )
    assert "IManagedEnvLayout" in str(exc_info.value)
    assert runner.commands == []
