from pathlib import Path
from typing import Any

from fine_envs import install_deps_in_env_action
from finecode_extension_api.interfaces import (
    icommandrunner,
    ilogger,
    imanagedenvlayout,
)
from finecode_extension_api.resource_uri import path_to_resource_uri
from finecode_extension_runner.testing import (
    NoOpLogger,
    nonexistent_abs_path,
    run_handler,
)

from fine_python_pip.install_deps_in_env_handler import (
    PipInstallDepsInEnvHandler,
    PipInstallDepsInEnvHandlerConfig,
)

_VENV_PYTHON = nonexistent_abs_path("venv", "bin", "python")


def _managed_env(source: Path, env: str) -> Path:
    """Literal managed address for the fixtures' root project."""
    return source.parent / "envs" / ".venvs" / env


def _handler(editable_mode: str | None = None) -> PipInstallDepsInEnvHandler:
    return PipInstallDepsInEnvHandler(
        config=PipInstallDepsInEnvHandlerConfig(editable_mode=editable_mode),
        command_runner=None,  # type: ignore[arg-type]
        logger=None,  # type: ignore[arg-type]
        managed_env_layout=None,  # type: ignore[arg-type]
    )


def _dep(
    name: str,
    version_or_source: str,
    *,
    editable: bool = False,
    extras: list[str] | None = None,
) -> install_deps_in_env_action.Dependency:
    return install_deps_in_env_action.Dependency(
        name=name,
        version_or_source=version_or_source,
        editable=editable,
        extras=extras or [],
    )


def test_pip_editable_dep_emits_extras() -> None:
    """An editable spec with extras appends the bracket group to the file URI."""
    cmd = _handler()._construct_pip_install_cmd(
        python_executable=_VENV_PYTHON,
        dependencies=[_dep("pkg", " @ file:///tmp/pkg", editable=True, extras=["a"])],
    )

    assert "file:///tmp/pkg[a]" in cmd


def test_pip_non_editable_dep_emits_extras() -> None:
    cmd = _handler()._construct_pip_install_cmd(
        python_executable=_VENV_PYTHON,
        dependencies=[_dep("pkg", "~=1.0", extras=["a"])],
    )

    assert "pkg[a]~=1.0" in cmd


def test_pip_cmd_argv_is_exact() -> None:
    """Each requirement is one argv element and no token carries quoting.

    The quoting this test used to assert (double-quoting requirements for
    cmd.exe) went away with the argv API: no shell parses these arguments, so
    on every platform pip receives exactly these tokens.
    """
    cmd = _handler(editable_mode="compat")._construct_pip_install_cmd(
        python_executable=_VENV_PYTHON,
        dependencies=[
            _dep("pkg", " @ file:///D:/a/pkg", editable=True, extras=["a"]),
            _dep("other", ">=1.0"),
            _dep("pkg", ' ; python_version < "3.12"'),
        ],
    )

    assert cmd == [
        str(_VENV_PYTHON),
        "-m",
        "pip",
        "--disable-pip-version-check",
        "install",
        "--config-settings",
        "editable_mode=compat",
        "-e",
        "file:///D:/a/pkg[a]",
        "other>=1.0",
        'pkg ; python_version < "3.12"',
    ]


def test_pip_marker_string_survives_verbatim() -> None:
    """A PEP 508 marker string with double quotes reaches pip as one token.

    Under exec the marker quotes need no escaping at all: pip (not a shell)
    parses the marker, so `"` inside the requirement stays a marker quote.
    """
    cmd = _handler()._construct_pip_install_cmd(
        python_executable=_VENV_PYTHON,
        dependencies=[_dep("pkg", ' ; python_version < "3.12"')],
    )

    assert cmd[-1] == 'pkg ; python_version < "3.12"'


async def test_managed_workspace_refuses_pip_install(tmp_path: Path) -> None:
    """pip cannot prove hardlink reuse, so it refuses in a managed workspace."""
    wrapper = tmp_path / "L" / "finecode" / "ws"
    source = wrapper / "source"
    (source / ".git" / "finecode").mkdir(parents=True)
    _ = (wrapper / "finecode-layout.toml").write_text(
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{wrapper.resolve().as_posix()}"\n',
        encoding="utf-8",
    )
    _ = (source / ".git" / "finecode" / "managed-workspace.toml").write_text(
        "format_version = 1\nlayout_file = '../finecode-layout.toml'\n",
        encoding="utf-8",
    )

    class _UnusedRunner:
        async def run(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("pip must not run in a managed workspace")

        async def run_to_completion(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("pip must not run in a managed workspace")

        def run_sync(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("pip must not run in a managed workspace")

    result = await run_handler(
        PipInstallDepsInEnvHandler,
        install_deps_in_env_action.InstallDepsInEnvRunPayload(
            env_name="sibling",
            venv_dir_path=path_to_resource_uri(_managed_env(source, "sibling")),
            project_dir_path=path_to_resource_uri(source),
            dependencies=[],
        ),
        action_cls=install_deps_in_env_action.InstallDepsInEnvAction,
        project_dir=source,
        service_overrides={
            icommandrunner.ICommandRunner: _UnusedRunner(),
            ilogger.ILogger: NoOpLogger(),
        },
    )

    assert result is not None
    assert isinstance(result, install_deps_in_env_action.InstallDepsInEnvRunResult)
    assert result.errors
    assert "ADR-0112" in result.errors[0]
    assert "sibling" in result.errors[0]


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_managed_source(tmp_path: Path) -> Path:
    wrapper = tmp_path / "L" / "finecode" / "ws"
    source = wrapper / "source"
    (source / ".git" / "finecode").mkdir(parents=True)
    _write_text(
        wrapper / "finecode-layout.toml",
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{wrapper.resolve().as_posix()}"\n',
    )
    _write_text(
        source / ".git" / "finecode" / "managed-workspace.toml",
        "format_version = 1\nlayout_file = '../finecode-layout.toml'\n",
    )
    return source


async def _run_for_project(
    tmp_path: Path, session_project: Path, payload_project: Path
) -> Any:
    from typing import Any as _Any

    class _UnusedRunner:
        async def run(self, *args: _Any, **kwargs: _Any) -> _Any:
            raise AssertionError("pip must not run in a managed workspace")

        async def run_to_completion(self, *args: _Any, **kwargs: _Any) -> _Any:
            raise AssertionError("pip must not run in a managed workspace")

        def run_sync(self, *args: _Any, **kwargs: _Any) -> _Any:
            raise AssertionError("pip must not run in a managed workspace")

    venv = _managed_env(payload_project, "sibling")
    if session_project != payload_project or True:
        venv.mkdir(parents=True, exist_ok=True)
    return await run_handler(
        PipInstallDepsInEnvHandler,
        install_deps_in_env_action.InstallDepsInEnvRunPayload(
            env_name="sibling",
            venv_dir_path=path_to_resource_uri(venv),
            project_dir_path=path_to_resource_uri(payload_project),
            dependencies=[],
        ),
        action_cls=install_deps_in_env_action.InstallDepsInEnvAction,
        project_dir=session_project,
        service_overrides={
            icommandrunner.ICommandRunner: _UnusedRunner(),
            ilogger.ILogger: NoOpLogger(),
        },
    )


async def test_answers_for_payload_project_not_session_project(
    tmp_path: Path,
) -> None:
    """pip refuses for a managed payload even with an unmanaged session."""
    source = _make_managed_source(tmp_path)
    session_plain = tmp_path / "plain-session"
    session_plain.mkdir()
    result = await _run_for_project(tmp_path, session_plain, source)
    assert result is not None
    assert result.errors
    assert "ADR-0112" in result.errors[0]


async def test_managed_session_unmanaged_payload_is_unmanaged(
    tmp_path: Path,
) -> None:
    """With a managed session and an unmanaged payload pip proceeds past the gate."""
    source = _make_managed_source(tmp_path)
    plain = tmp_path / "plain-payload"
    plain_venv = plain / ".venvs" / "sibling"
    plain_venv.mkdir(parents=True)

    class _OkProcess:
        def get_exit_code(self) -> int:
            return 0

        def get_output(self) -> str:
            return ""

        def get_error_output(self) -> str:
            return ""

    class _RecordingRunner:
        def __init__(self) -> None:
            self.commands: list[list[str]] = []

        async def run(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

        async def run_to_completion(self, cmd, cwd=None, env=None, **kwargs):  # type: ignore[no-untyped-def]
            self.commands.append([str(c) for c in cmd])
            return _OkProcess()

        def run_sync(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

    runner = _RecordingRunner()
    result = await run_handler(
        PipInstallDepsInEnvHandler,
        install_deps_in_env_action.InstallDepsInEnvRunPayload(
            env_name="sibling",
            venv_dir_path=path_to_resource_uri(plain_venv),
            project_dir_path=path_to_resource_uri(plain),
            dependencies=[],
        ),
        action_cls=install_deps_in_env_action.InstallDepsInEnvAction,
        project_dir=source,
        service_overrides={
            icommandrunner.ICommandRunner: runner,
            ilogger.ILogger: NoOpLogger(),
        },
    )
    assert result is not None
    assert result.errors == []
    assert len(runner.commands) == 1


async def _refusal_for_fixture(tmp_path: Path, fixture: str, case: str) -> None:
    if fixture == "flag":
        source = tmp_path / "flagonly" / "source"
        _write_text(
            source / ".git" / "finecode" / "managed-workspace.toml",
            "format_version = 1\nlayout_file = 'x.toml'\n",
        )
    else:
        source = _make_managed_source(tmp_path)
        wrapper = source.parent
        _write_text(
            wrapper / "finecode-layout.toml",
            "format_version = 1\nsource_root = 'source'\n"
            "envs_root = 'envs'\nmounted_at = '/elsewhere/wrapper'\n",
        )
    venv = tmp_path / "venv-target"

    class _RefusingRunner:
        async def run(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("no command may run on refusal")

        async def run_to_completion(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("no command may run on refusal")

        def run_sync(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("no command may run on refusal")

    result = await run_handler(
        PipInstallDepsInEnvHandler,
        install_deps_in_env_action.InstallDepsInEnvRunPayload(
            env_name="sibling",
            venv_dir_path=path_to_resource_uri(venv),
            project_dir_path=path_to_resource_uri(source),
            dependencies=[],
        ),
        action_cls=install_deps_in_env_action.InstallDepsInEnvAction,
        project_dir=source,
        service_overrides={
            icommandrunner.ICommandRunner: _RefusingRunner(),
            ilogger.ILogger: NoOpLogger(),
        },
    )
    assert result is not None
    assert result.errors
    assert result.errors[0].startswith(f"FineCode: {case}:")


async def test_refusal_cases_return_named_error(tmp_path: Path) -> None:
    """S3 and S4 return a named refusal and run nothing."""
    await _refusal_for_fixture(tmp_path / "a", "flag", "flag-without-layout")
    await _refusal_for_fixture(tmp_path / "b", "other", "seen-at-other-path")
