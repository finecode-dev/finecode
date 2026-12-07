"""The managed post-create client step (P7.1, P7.2, P7.4).

In a managed checkout the post-create step registers the workspace MCP
server with the harness CLI and points the VS Code extension at the managed
interpreter. Unmanaged checkouts and non-JSON settings files are left alone.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from finecode_common import env_layout

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / ".devcontainer" / "setup-managed-clients.sh"


def _fake_source(tmp_path: Path, *, managed: bool) -> Path:
    src = tmp_path / "src"
    scripts = src / "scripts"
    scripts.mkdir(parents=True)
    _ = shutil.copy(_REPO_ROOT / "scripts" / "fc-env", scripts / "fc-env")
    _ = (scripts / "fc-env").chmod(0o755)
    _ = shutil.copy(
        _REPO_ROOT / "scripts" / "vscode_machine_settings.py",
        scripts / "vscode_machine_settings.py",
    )
    pkg = src / "finecode_common" / "src" / "finecode_common"
    pkg.mkdir(parents=True)
    _ = shutil.copy(
        _REPO_ROOT / "finecode_common" / "src" / "finecode_common" / "env_layout.py",
        pkg / "env_layout.py",
    )
    if managed:
        wrapper = tmp_path / "L" / "finecode" / "ws"
        (src / ".git" / "finecode").mkdir(parents=True)
        wrapper.mkdir(parents=True)
        _ = (wrapper / "finecode-layout.toml").write_text(
            "format_version = 1\n"
            'source_root = "source"\n'
            'envs_root = "envs"\n'
            f'mounted_at = "{wrapper.resolve().as_posix()}"\n',
            encoding="utf-8",
        )
        _ = (src / ".git" / "finecode" / "managed-workspace.toml").write_text(
            "format_version = 1\nlayout_file = '../finecode-layout.toml'\n",
            encoding="utf-8",
        )
        target = wrapper / "source"
        for child in list(src.iterdir()):
            _ = shutil.move(str(child), target / child.name)
        return target
    return src


def _fake_claude(bin_dir: Path, log: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    claude = bin_dir / "claude"
    _ = claude.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{log}"\n'
        'if [ "$1" = "mcp" ] && [ "$2" = "remove" ]; then exit 1; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    _ = claude.chmod(claude.stat().st_mode | stat.S_IXUSR)


def _run_step(
    cwd: Path, home: Path, extra_path: Path | None
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, HOME=str(home))
    if extra_path is not None:
        env["PATH"] = f"{extra_path}{os.pathsep}{env['PATH']}"
    else:
        # No harness CLI on PATH, but a python must stay reachable.
        env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}/usr/bin:/bin"
    return subprocess.run(
        ["sh", str(_SCRIPT)],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=env,
    )


def test_managed_registers_mcp_and_vscode_setting(tmp_path: Path) -> None:
    """Managed: claude remove/add run and Machine settings name the address."""
    source = _fake_source(tmp_path, managed=True)
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "fakebin"
    log = tmp_path / "claude.log"
    _fake_claude(bin_dir, log)

    completed = _run_step(source, home, bin_dir)

    assert completed.returncode == 0, completed.stderr
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "mcp remove --scope local finecode"
    address = env_layout.env_address(source, "dev_workspace")
    assert lines[1] == (
        f"mcp add --scope local finecode -- {address / 'bin' / 'python'} "
        "-m finecode start-mcp"
    )
    settings = json.loads(
        (home / ".vscode-server" / "data" / "Machine" / "settings.json").read_text(
            encoding="utf-8"
        )
    )
    assert settings["finecode.devWorkspacePythonPath"] == str(
        address / "bin" / "python"
    )


def test_managed_without_claude_skips_mcp_but_writes_setting(
    tmp_path: Path,
) -> None:
    """Without claude on PATH the step reports a skip and still writes settings."""
    source = _fake_source(tmp_path, managed=True)
    home = tmp_path / "home"
    home.mkdir()

    completed = _run_step(source, home, None)

    assert completed.returncode == 0
    assert "not on PATH" in completed.stdout
    settings_path = home / ".vscode-server" / "data" / "Machine" / "settings.json"
    assert settings_path.exists()


def test_unmanaged_writes_nothing(tmp_path: Path) -> None:
    """Unmanaged: no MCP call, no settings file, tracked files untouched."""
    source = _fake_source(tmp_path, managed=False)
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "fakebin"
    log = tmp_path / "claude.log"
    _fake_claude(bin_dir, log)

    completed = _run_step(source, home, bin_dir)

    assert completed.returncode == 0
    assert not log.exists()
    assert not (home / ".vscode-server").exists()


def test_existing_settings_merge_and_non_json_left_alone(tmp_path: Path) -> None:
    """Existing JSON merges; non-JSON is reported and left unchanged."""
    source = _fake_source(tmp_path, managed=True)
    home = tmp_path / "home"
    settings = home / ".vscode-server" / "data" / "Machine" / "settings.json"
    settings.parent.mkdir(parents=True)
    _ = settings.write_text('{"editor.fontSize": 14}', encoding="utf-8")

    completed = _run_step(source, home, None)

    assert completed.returncode == 0
    merged = json.loads(settings.read_text(encoding="utf-8"))
    assert merged["editor.fontSize"] == 14
    assert "finecode.devWorkspacePythonPath" in merged

    _ = settings.write_text("{ not json", encoding="utf-8")
    rerun = _run_step(source, home, None)

    assert rerun.returncode != 0
    assert "not plain JSON" in rerun.stderr
    assert settings.read_text(encoding="utf-8") == "{ not json"


def test_setup_checks_entry_after_writing_and_reruns_if_dropped(
    tmp_path: Path,
) -> None:
    """A concurrent writer dropping the entry is retried, then reported."""
    source = _fake_source(tmp_path, managed=True)
    home = tmp_path / "home"
    settings = home / ".vscode-server" / "data" / "Machine" / "settings.json"
    settings.parent.mkdir(parents=True)
    _ = settings.write_text('{"editor.fontSize": 14}', encoding="utf-8")
    dropper = subprocess.Popen(
        [
            "sh",
            "-c",
            f'while :; do printf \'{{"editor.fontSize": 14}}\' > "{settings}"; done',
        ],
    )
    try:
        completed = _run_step(source, home, None)
    finally:
        dropper.kill()
        _ = dropper.wait()

    assert completed.returncode != 0
    assert "vscode" in completed.stderr.lower()
