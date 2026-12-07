"""Stdlib CLI coverage: versions, help, options, paths, debug and metadata forms."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import tomllib
import typing
from importlib import metadata
from pathlib import Path

import pytest

FIXTURES_DIR = Path(__file__).parent / "data"

CLI_MODULE = "finecode_extension_runner.cli"


def _run(
    *argv: str, cwd: Path | None = None, **kwargs: typing.Any
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", CLI_MODULE, *argv],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=60,
        **kwargs,
    )


def _run_pkg(*argv: str, **kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "finecode_extension_runner", *argv],
        capture_output=True,
        text=True,
        timeout=60,
        **kwargs,
    )


def test_both_version_entry_points_print_installed_version() -> None:
    """Both documented version invocations report the installed runner version."""
    expected = (
        f"FineCode Extension Runner {metadata.version('finecode_extension_runner')}\n"
    )
    for completed in (_run("version"), _run_pkg("version")):
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout == expected


def test_source_manifest_omits_click_and_keeps_supported_python() -> None:
    """The runner source no longer requires Click but still targets Python 3.11+."""
    manifest = tomllib.loads(
        (Path(__file__).parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    )
    requires = manifest["project"]["dependencies"]
    names = [
        req.split()[0].split("==")[0].split(">=")[0].split(";")[0] for req in requires
    ]
    assert not any(name.strip().lower() == "click" for name in names)
    assert manifest["project"]["requires-python"].startswith(">=3.11")
    assert any(req.startswith("debugpy==") for req in requires)
    assert any(req.startswith("loguru==") for req in requires)

    source = (
        Path(__file__).parent.parent / "src" / "finecode_extension_runner" / "cli.py"
    ).read_text(encoding="utf-8")
    assert "click" not in source
    tests_text = "".join(
        path.read_text(encoding="utf-8")
        for path in Path(__file__).parent.glob("test_*.py")
    )
    for token in ("Cli" + "Runner", "standalone" + "_mode"):
        assert token not in tests_text


def test_help_lists_commands_and_options() -> None:
    """Top-level and command help advertise the three commands and their options."""
    top = _run("--help")
    assert top.returncode == 0, top.stderr
    assert "start" in top.stdout
    assert "dump-action-meta" in top.stdout
    assert "version" in top.stdout

    start_help = _run("start", "--help")
    assert start_help.returncode == 0, start_help.stderr
    for option in (
        "--log-level",
        "--debug",
        "--wal",
        "--project-path",
        "--env-name",
        "--venv-dir",
    ):
        assert option in start_help.stdout

    dump_help = _run("dump-action-meta", "--help")
    assert dump_help.returncode == 0, dump_help.stderr
    assert "--project-path" in dump_help.stdout


def test_version_and_help_stay_out_of_server_stack() -> None:
    """Version output and help leave the server, debugger and logging stack unloaded."""
    script = (
        "import sys\n"
        "sys.argv = ['cli', 'version']\n"
        "from finecode_extension_runner import cli\n"
        "cli.main()\n"
        "print('LOGURU_ABSENT' if 'loguru' not in sys.modules else 'LOGURU_PRESENT', file=sys.stderr)\n"
        "print('ERSERVER_ABSENT' if 'finecode_extension_runner.er_server' not in sys.modules else 'ERSERVER_PRESENT', file=sys.stderr)\n"
        "print('DEBUGPY_ABSENT' if 'debugpy' not in sys.modules else 'DEBUGPY_PRESENT', file=sys.stderr)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert "FineCode Extension Runner " in completed.stdout
    assert "LOGURU_ABSENT" in completed.stderr
    assert "ERSERVER_ABSENT" in completed.stderr
    assert "DEBUGPY_ABSENT" in completed.stderr


_START_PROBE = (
    "import json, sys\n"
    "from finecode_extension_runner import cli, global_state\n"
    "import finecode_extension_runner.start as rs\n"
    "import finecode_extension_runner.logs as logs\n"
    "import finecode_extension_runner.er_wal as er_wal\n"
    "calls = {}\n"
    "logs.setup_logging = lambda log_level, log_file_path: calls.update(log_level=log_level, log_file=str(log_file_path)) or 'dummy.log'\n"
    "er_wal.ErWalWriter = lambda *a, **k: calls.update(wal=True) or 'WAL_SENTINEL'\n"
    "rs.start_runner_sync = lambda wal_writer=None: calls.update(sync_wal=wal_writer)\n"
    "cli.main()\n"
    "print(json.dumps({'log_level': global_state.log_level, 'project': str(global_state.project_dir_path), 'env': global_state.env_name, 'venv': str(global_state.venv_dir_path), 'calls': {k: str(v) for k, v in calls.items()}}))\n"
)


def _probe_start(
    argv: list[str], cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _START_PROBE, *argv],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(cwd) if cwd is not None else None,
    )


_WRAPPER_PROBE = (
    "import json, sys\n"
    "from finecode_extension_runner import cli, global_state\n"
    "import finecode_extension_runner.start as rs\n"
    "import finecode_extension_runner.logs as logs\n"
    "import finecode_extension_runner.er_wal as er_wal\n"
    "calls = {}\n"
    "logs.setup_logging = lambda log_level, log_file_path: calls.update(log_level=log_level, log_file=str(log_file_path)) or 'dummy.log'\n"
    "er_wal.ErWalWriter = lambda *a, **k: calls.update(wal=True) or 'WAL_SENTINEL'\n"
    "rs.start_runner_sync = lambda wal_writer=None: calls.update(sync_wal=wal_writer)\n"
    "cli.main()\n"
    "print(json.dumps({'wrapper': str(global_state.workspace_wrapper)}))\n"
)


def _probe_wrapper(
    argv: list[str], cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _WRAPPER_PROBE, *argv],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(cwd) if cwd is not None else None,
        check=False,
    )


def test_start_accepts_workspace_wrapper_absent_and_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The optional wrapper flag parses when given and defaults to none."""
    project = tmp_path / "proj"
    project.mkdir()
    venv = str(tmp_path / "venv")
    absent = _probe_wrapper(
        ["start", "--project-path", str(project), "--env-name", "e", "--venv-dir", venv]
    )
    assert absent.returncode == 0, absent.stderr
    assert json.loads(absent.stdout)["wrapper"] == "None"
    wrapper = tmp_path / "L" / "finecode" / "ws"
    (wrapper / "home").mkdir(parents=True)
    _ = (wrapper / "finecode-layout.toml").write_text(
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{wrapper.resolve().as_posix()}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(wrapper / "home"))
    present = _probe_wrapper(
        [
            "start",
            "--project-path",
            str(project),
            "--env-name",
            "e",
            "--venv-dir",
            venv,
            f"--workspace-wrapper={wrapper}",
        ]
    )
    assert present.returncode == 0, present.stderr
    assert json.loads(present.stdout)["wrapper"] == str(wrapper)


def test_start_option_forms_and_defaults(tmp_path: Path) -> None:
    """Equals and space-separated options reach startup; unset flags keep their defaults."""
    project = tmp_path / "proj"
    project.mkdir()
    expected = str(project.resolve())

    equals = _probe_start(
        [
            "start",
            "--log-level=INFO",
            f"--project-path={project}",
            "--env-name=env1",
            f"--venv-dir={tmp_path / 'venv1'}",
        ]
    )
    assert equals.returncode == 0, equals.stderr
    payload = json.loads(equals.stdout)
    assert payload["log_level"] == "INFO"
    assert payload["project"] == expected
    assert payload["env"] == "env1"
    assert payload["venv"] == str(tmp_path / "venv1")
    assert "wal" not in payload["calls"]

    space = _probe_start(
        [
            "start",
            "--log-level",
            "DEBUG",
            "--project-path",
            str(project),
            "--env-name",
            "env2",
            "--venv-dir",
            str(tmp_path / "venv2"),
            "--wal",
        ]
    )
    assert space.returncode == 0, space.stderr
    payload = json.loads(space.stdout)
    assert payload["log_level"] == "DEBUG"
    assert payload["project"] == expected
    assert payload["env"] == "env2"
    assert payload["venv"] == str(tmp_path / "venv2")
    assert payload["calls"].get("wal") == "True"


def test_start_accepts_paths_with_spaces_and_resolves_links(tmp_path: Path) -> None:
    """Directories with spaces parse, and relative or symlinked paths arrive resolved."""
    spaced = tmp_path / "my proj"
    spaced.mkdir()
    venv = str(tmp_path / "venv")
    probe = _probe_start(
        ["start", "--project-path", str(spaced), "--env-name", "e", "--venv-dir", venv]
    )
    assert probe.returncode == 0, probe.stderr
    assert json.loads(probe.stdout)["project"] == str(spaced.resolve())
    assert json.loads(probe.stdout)["venv"] == venv

    sub = tmp_path / "sub"
    sub.mkdir()
    relative = _probe_start(
        ["start", "--project-path", "sub", "--env-name", "e", "--venv-dir", venv],
        cwd=tmp_path,
    )
    assert relative.returncode == 0, relative.stderr
    assert json.loads(relative.stdout)["project"] == str(sub.resolve())

    link = tmp_path / "link"
    try:
        link.symlink_to(sub, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable on this platform")
    linked = _probe_start(
        ["start", "--project-path", str(link), "--env-name", "e", "--venv-dir", venv]
    )
    assert linked.returncode == 0, linked.stderr
    assert json.loads(linked.stdout)["project"] == str(sub.resolve())

    missing = _run(
        "start",
        "--project-path",
        str(tmp_path / "nope"),
        "--env-name",
        "e",
        "--venv-dir",
        venv,
    )
    assert missing.returncode != 0
    assert missing.stderr

    as_file = tmp_path / "file.txt"
    as_file.write_text("x", encoding="utf-8")
    not_dir = _run(
        "start", "--project-path", str(as_file), "--env-name", "e", "--venv-dir", venv
    )
    assert not_dir.returncode != 0
    assert not_dir.stderr


def test_start_rejects_missing_args_and_unknown_options(tmp_path: Path) -> None:
    """Omitted arguments and unknown flags fail loudly instead of starting anything."""
    project = tmp_path / "proj"
    project.mkdir()

    no_env = subprocess.run(
        [sys.executable, "-m", CLI_MODULE, "start", "--project-path", str(project)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert no_env.returncode != 0
    assert "env-name" in no_env.stderr

    no_venv = subprocess.run(
        [
            sys.executable,
            "-m",
            CLI_MODULE,
            "start",
            "--project-path",
            str(project),
            "--env-name",
            "e",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert no_venv.returncode != 0
    assert "venv-dir" in no_venv.stderr

    no_project = _run("start", "--env-name", "e")
    assert no_project.returncode != 0
    assert no_project.stderr

    unknown_option = _run(
        "start",
        "--project-path",
        str(project),
        "--env-name",
        "e",
        "--venv-dir",
        str(tmp_path / "venv"),
        "--bogus",
    )
    assert unknown_option.returncode != 0
    assert unknown_option.stderr

    unknown_command = _run("frobnicate")
    assert unknown_command.returncode != 0
    assert unknown_command.stderr

    no_command = _run()
    assert no_command.returncode != 0
    assert no_command.stderr


_DEBUG_PREAMBLE = (
    "import sys, types\n"
    "events = []\n"
    "mode = sys.argv[1]\n"
    "fake = types.ModuleType('debugpy')\n"
    "fake.listen = lambda port: events.append(('listen', port))\n"
    "if mode == 'block':\n"
    "    import threading\n"
    "    gate = threading.Event()\n"
    "    def _wait():\n"
    "        events.append(('wait', None))\n"
    "        gate.wait(60)\n"
    "    fake.wait_for_client = _wait\n"
    "elif mode == 'fail':\n"
    "    def _boom(port):\n"
    "        events.append(('listen', port))\n"
    "        raise RuntimeError('no debugger here')\n"
    "    fake.listen = _boom\n"
    "    fake.wait_for_client = lambda: events.append(('wait', None))\n"
    "else:\n"
    "    fake.wait_for_client = lambda: events.append(('wait', None))\n"
    "fake.breakpoint = lambda: events.append(('breakpoint', None))\n"
    "sys.modules['debugpy'] = fake\n"
    "from finecode_extension_runner import cli\n"
    "import finecode_extension_runner.start as rs\n"
    "import finecode_extension_runner.logs as logs\n"
    "import finecode_extension_runner.er_wal as er_wal\n"
    "logs.setup_logging = lambda log_level, log_file_path: 'dummy.log'\n"
    "er_wal.ErWalWriter = lambda *a, **k: 'WAL_SENTINEL'\n"
    "rs.start_runner_sync = lambda wal_writer=None: events.append(('sync', wal_writer))\n"
    "sys.argv = ['cli', 'start', '--debug', '--project-path', sys.argv[2], '--env-name', 'e', '--venv-dir', sys.argv[3]]\n"
)


def test_debug_announcement_is_readable_while_wait_is_blocked(tmp_path: Path) -> None:
    """A piped reader sees the exact debug line while the debugger wait is still blocked."""
    project = tmp_path / "proj"
    project.mkdir()
    script = _DEBUG_PREAMBLE + (
        "import json\n"
        "cli.main()\n"
        "print('EVENTS:' + json.dumps(events), file=sys.stderr)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, "block", str(project), str(tmp_path / "venv")],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        assert line.startswith("Debug session: 127.0.0.1:")
        port = int(line.strip().rsplit(":", 1)[1])
        assert port > 0
        time.sleep(0.5)
        assert proc.poll() is None
    finally:
        proc.kill()
        _ = proc.wait(timeout=10)
    _, stderr = proc.communicate(timeout=10)
    assert "EVENTS" not in stderr


def test_debug_attach_precedes_breakpoint_and_startup(tmp_path: Path) -> None:
    """Listener attach comes before the announcement, breakpoint and server startup."""
    project = tmp_path / "proj"
    project.mkdir()
    script = _DEBUG_PREAMBLE + (
        "import json\n"
        "cli.main()\n"
        "print('EVENTS:' + json.dumps([[k, (v if not isinstance(v, str) else 'sentinel')] for k, v in events]), file=sys.stderr)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script, "ok", str(project), str(tmp_path / "venv")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.startswith("Debug session: 127.0.0.1:")
    kinds: list[str] = []
    for line in completed.stderr.splitlines():
        if line.startswith("EVENTS:"):
            kinds = [item[0] for item in json.loads(line[len("EVENTS:") :])]
    assert kinds[:4] == ["listen", "wait", "breakpoint", "sync"]


def test_debug_setup_failure_keeps_startup_and_skips_debugpy_without_flag(
    tmp_path,
) -> None:
    """A debugger that fails to attach does not stop startup; plain startup never loads it."""
    project = tmp_path / "proj"
    project.mkdir()
    script = _DEBUG_PREAMBLE + (
        "import json\n"
        "cli.main()\n"
        "print('EVENTS:' + json.dumps([k for k, _ in events]), file=sys.stderr)\n"
    )
    failed = subprocess.run(
        [sys.executable, "-c", script, "fail", str(project), str(tmp_path / "venv")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert failed.returncode == 0, failed.stderr
    assert 'EVENTS:["listen", "sync"]' in failed.stderr

    plain_script = (
        "import sys\n"
        "sys.argv = ['cli', 'start', '--project-path', sys.argv[1], '--env-name', 'e', '--venv-dir', sys.argv[2]]\n"
        "from finecode_extension_runner import cli\n"
        "import finecode_extension_runner.start as rs\n"
        "import finecode_extension_runner.logs as logs\n"
        "logs.setup_logging = lambda log_level, log_file_path: 'dummy.log'\n"
        "rs.start_runner_sync = lambda wal_writer=None: None\n"
        "cli.main()\n"
        "print('DEBUGPY_ABSENT' if 'debugpy' not in sys.modules else 'DEBUGPY_PRESENT', file=sys.stderr)\n"
    )
    plain = subprocess.run(
        [sys.executable, "-c", plain_script, str(project), str(tmp_path / "venv")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert plain.returncode == 0, plain.stderr
    assert "DEBUGPY_ABSENT" in plain.stderr


def test_metadata_valid_failing_and_empty_sources() -> None:
    """Answered dumps exit 0 for valid, failing and empty source lists alike."""
    payload = json.dumps(
        {
            "sources": [
                "action_meta_fixtures.simple.SimpleAction",
                "action_meta_fixtures.nope.Missing",
            ]
        }
    )
    for argv in (
        ["dump-action-meta", f"--project-path={FIXTURES_DIR}"],
        ["dump-action-meta", "--project-path", str(FIXTURES_DIR)],
    ):
        completed = subprocess.run(
            [sys.executable, "-m", CLI_MODULE, *argv],
            input=payload,
            capture_output=True,
            text=True,
            cwd=str(FIXTURES_DIR),
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr
        document = json.loads(completed.stdout)
        assert document["format"] == 1
        assert "action_meta_fixtures.simple.SimpleAction" in document["entries"]
        assert "action_meta_fixtures.nope.Missing" in document["failures"]

    pkg = subprocess.run(
        [
            sys.executable,
            "-m",
            "finecode_extension_runner",
            "dump-action-meta",
            "--project-path",
            str(FIXTURES_DIR),
        ],
        input=payload,
        capture_output=True,
        text=True,
        cwd=str(FIXTURES_DIR),
        timeout=60,
    )
    assert pkg.returncode == 0, pkg.stderr
    assert json.loads(pkg.stdout)["format"] == 1

    empty = subprocess.run(
        [
            sys.executable,
            "-m",
            CLI_MODULE,
            "dump-action-meta",
            "--project-path",
            str(FIXTURES_DIR),
        ],
        input=json.dumps({"sources": []}),
        capture_output=True,
        text=True,
        cwd=str(FIXTURES_DIR),
        timeout=60,
    )
    assert empty.returncode == 0, empty.stderr
    assert json.loads(empty.stdout)["format"] == 1


def test_metadata_rejects_bad_input_and_keeps_stdout_clean() -> None:
    """Malformed payloads fail on stderr while noisy imports never touch the document."""
    for bad in (
        "not json",
        json.dumps({"sources": "nope"}),
        json.dumps({"sources": [1]}),
        json.dumps({}),
    ):
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                CLI_MODULE,
                "dump-action-meta",
                "--project-path",
                str(FIXTURES_DIR),
            ],
            input=bad,
            capture_output=True,
            text=True,
            cwd=str(FIXTURES_DIR),
            timeout=60,
        )
        assert completed.returncode != 0, bad
        assert completed.stderr

    noisy = subprocess.run(
        [
            sys.executable,
            "-m",
            CLI_MODULE,
            "dump-action-meta",
            "--project-path",
            str(FIXTURES_DIR),
        ],
        input=json.dumps({"sources": ["action_meta_fixtures.noisy.NoisyAction"]}),
        capture_output=True,
        text=True,
        cwd=str(FIXTURES_DIR),
        timeout=60,
    )
    assert noisy.returncode == 0, noisy.stderr
    document = json.loads(noisy.stdout)
    assert "action_meta_fixtures.noisy.NoisyAction" in document["entries"]
    assert "noisy stdout at import" in noisy.stderr
    assert "noisy fd1 at import" in noisy.stderr

    missing_dir = subprocess.run(
        [
            sys.executable,
            "-m",
            CLI_MODULE,
            "dump-action-meta",
            "--project-path",
            "/nonexistent-dir-xyz",
        ],
        input=json.dumps({"sources": []}),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert missing_dir.returncode != 0
    assert missing_dir.stderr
    assert os.path.exists("/nonexistent-dir-xyz") is False
