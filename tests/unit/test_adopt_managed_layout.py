"""One-time adoption into the managed layout (P9.2-P9.4, AC 8, P-5).

The owner-authorized host run moves the checkout, the uv cache and every
in-source environment out of the source root; the container run verifies the
post-create effects and reports. Every refusal happens before any change.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from finecode_common import env_layout

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "adopt_managed_layout.py"

import importlib.util

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "adopt_managed_layout.py"

_spec = importlib.util.spec_from_file_location("adopt_managed_layout", str(SCRIPT))
assert _spec is not None and _spec.loader is not None
adopt = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = adopt
_spec.loader.exec_module(adopt)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text, encoding="utf-8")


def _checkout(tmp_path: Path, *, with_envs: bool = True) -> Path:
    checkout = tmp_path / "old-checkout"
    _ = (checkout / ".git").mkdir(parents=True)
    _write(checkout / "pyproject.toml", '[project]\nname = "t"\nversion = "0.1.0"\n')
    if with_envs:
        _write(checkout / ".venvs" / "dev_workspace" / "bin" / "python", "x")
        _write(checkout / ".venv" / "pyvenv.cfg", "x")
    _write(checkout / ".uv-cache" / "cache-file", "payload")
    _write(
        checkout / ".devcontainer" / "devcontainer.json",
        "{\n"
        '  "name": "FineCode", // friendly name\n'
        '  "workspaceFolder": "/workspaces/finecode",\n'
        '  "customizations": {"vscode": {"extensions": []}}\n'
        "}\n",
    )
    scripts = checkout / "scripts"
    _ = scripts.mkdir(parents=True, exist_ok=True)
    _ = shutil.copy(REPO_ROOT / "scripts" / "fc-env", scripts / "fc-env")
    _ = (scripts / "fc-env").chmod(0o755)
    pkg = checkout / "finecode_common" / "src" / "finecode_common"
    pkg.mkdir(parents=True, exist_ok=True)
    _ = shutil.copy(
        REPO_ROOT / "finecode_common" / "src" / "finecode_common" / "env_layout.py",
        pkg / "env_layout.py",
    )
    return checkout


def _shims(
    tmp_path: Path,
    *,
    ps_output: str = "",
    compose_ls: str = "[]",
    hooks_path: str | None = "hooks-dir",
    git_status: str = "",
) -> Path:
    bin_dir = tmp_path / "shims"
    bin_dir.mkdir(exist_ok=True)
    docker = bin_dir / "docker"
    ps_file = bin_dir / "docker-ps-output.txt"
    _ = ps_file.write_text(ps_output, encoding="utf-8")
    ls_file = bin_dir / "docker-compose-ls-output.txt"
    _ = ls_file.write_text(compose_ls, encoding="utf-8")
    _ = docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "compose" ] && [ "$2" = "version" ]; then\n'
        '  echo "Docker Compose version v2.29.0"; exit 0\n'
        "fi\n"
        'if [ "$1" = "ps" ]; then\n'
        f'  cat "{ps_file}"; exit 0\n'
        "fi\n"
        'if [ "$1" = "compose" ] && [ "$2" = "ls" ]; then\n'
        f'  cat "{ls_file}"; exit 0\n'
        "fi\n"
        'echo "unexpected docker call: $*" >&2; exit 9\n',
        encoding="utf-8",
    )
    git = bin_dir / "git"
    _ = git.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "config" ] && [ "$2" = "--get" ]; then\n'
        + (
            f'  echo "{hooks_path}"; exit 0\n'
            if hooks_path is not None
            else "  exit 1\n"
        )
        + "fi\n"
        'if [ "$1" = "config" ] && [ "$2" = "--unset" ]; then\n'
        '  echo "$@" >> "$GIT_UNSET_LOG"; exit 0\n'
        "fi\n"
        'if [ "$1" = "ls-files" ]; then\n'
        "  exit 1\n"
        "fi\n"
        'if [ "$1" = "status" ]; then\n'
        f'  printf "%s" "{git_status}"; exit 0\n'
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    for tool in (docker, git):
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    return bin_dir


def _run_host(
    checkout: Path,
    layout_root: Path,
    bin_dir: Path,
    *extra: str,
    env: dict[str, str] | None = None,
    mount: str = "/workspaces/finecode-layout",
) -> subprocess.CompletedProcess[str]:
    merged: dict[str, str] = dict(
        os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
    )
    if env:
        merged.update(env)
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "host",
            "--layout-root",
            str(layout_root),
            "--workspace-name",
            "main",
            "--mount-path",
            mount,
            "--yes",
            *extra,
        ],
        cwd=checkout,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=merged,
    )


def _record(layout_root: Path) -> Path:
    return layout_root / "finecode" / "main" / "adoption-record.jsonl"


def _entries(layout_root: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in _record(layout_root).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _managed_source(layout_root: Path) -> Path:
    return layout_root / "finecode" / "main" / "source"


def test_stop_after_each_step_then_complete(tmp_path: Path) -> None:
    """--stop-after reruns to completion; the record matches the effects (G9)."""
    checkout = _checkout(tmp_path)
    layout = tmp_path / "L"
    shims = _shims(tmp_path)

    for step in adopt.HOST_STEPS:
        cwd = (
            checkout
            if step
            in (
                "flag",
                "hold-in-source-envs",
                "move-uv-cache",
                "move-checkout",
            )
            else _managed_source(layout)
        )
        completed = _run_host(cwd, layout, shims, "--stop-after", step)
        assert completed.returncode == 0, completed.stderr

    entries = _entries(layout)
    done = [e["step"] for e in entries if e["status"] == "done"]
    assert done == adopt.HOST_STEPS

    source = _managed_source(layout)
    assert not list(source.rglob(".venvs"))
    with pytest.raises(env_layout.DeclarationRefused) as exc_info:
        _ = env_layout.find_layout(source)
    assert exc_info.value.case == "seen-at-other-path"

    # Rerun without --stop-after: skips done steps, records container intended.
    rerun = _run_host(source, layout, shims)
    assert rerun.returncode == 0, rerun.stderr
    entries = _entries(layout)
    for step in ("env-creation", "mcp-entry", "vscode-setting"):
        assert any(e["step"] == step and e["side"] == "container" for e in entries)


def test_s3_before_layout_and_empty_venvs_after_hold(tmp_path: Path) -> None:
    """Before the layout file the source refuses as S3; holds empty .venvs."""
    checkout = _checkout(tmp_path)
    layout = tmp_path / "L"
    shims = _shims(tmp_path)

    completed = _run_host(checkout, layout, shims, "--stop-after", "flag")
    assert completed.returncode == 0, completed.stderr
    with pytest.raises(env_layout.DeclarationRefused) as exc_info:
        _ = env_layout.find_layout(checkout)
    assert exc_info.value.case == "flag-without-layout"

    moved = _run_host(checkout, layout, shims, "--stop-after", "hold-in-source-envs")
    assert moved.returncode == 0, moved.stderr
    assert not list(checkout.rglob(".venvs"))


def test_host_refuses_running_container(tmp_path: Path) -> None:
    """A running container from the checkout blocks adoption before changes."""
    checkout = _checkout(tmp_path)
    layout = tmp_path / "L"
    ps = json.dumps(
        {"ID": "abc", "Labels": {"devcontainer.local_folder": str(checkout)}}
    )
    shims = _shims(tmp_path, ps_output=ps)

    completed = _run_host(checkout, layout, shims)

    assert completed.returncode != 0
    assert "started from this checkout" in completed.stderr
    assert not _record(layout).exists()
    assert not (checkout / ".git" / "finecode" / "managed-workspace.toml").exists()


def test_host_refuses_shared_mount_and_crowded_root(tmp_path: Path) -> None:
    """Mount equal to <L>, or a crowded <L>, refuses before any change."""
    checkout = _checkout(tmp_path)
    layout = tmp_path / "L"
    layout.mkdir()
    shims = _shims(tmp_path)

    same = _run_host(checkout, layout, shims, mount=str(layout.resolve()))
    assert same.returncode != 0
    assert "must differ" in same.stderr

    other = tmp_path / "L2"
    _ = (other / "stray").mkdir(parents=True)
    crowded = _run_host(checkout, other, shims)
    assert crowded.returncode != 0
    assert "dedicated" in crowded.stderr
    assert not _record(other).exists()


def test_host_refuses_devices(tmp_path: Path) -> None:
    """Adoption across devices refuses (skipped when the devices match)."""
    import finecode_common

    repo_root = Path(finecode_common.__file__).resolve().parents[3]
    checkout = _checkout(tmp_path)
    layout = Path(__import__("tempfile").mkdtemp(dir=repo_root, prefix=".adopt-L-"))
    try:
        if os.stat(layout).st_dev == os.stat(checkout).st_dev:
            pytest.skip("checkout and candidate layout share a device")
        shims = _shims(tmp_path)
        completed = _run_host(checkout, layout, shims)
        assert completed.returncode != 0
        assert "different devices" in completed.stderr
    finally:
        _ = shutil.rmtree(layout, ignore_errors=True)


def test_python_version_gate_simulated() -> None:
    """Old host Pythons refuse with a named message (unit-level)."""
    with pytest.raises(SystemExit, match=">= 3.11"):
        adopt.check_python_version((3, 10, 0))
    adopt.check_python_version((3, 11, 0))
    adopt.check_python_version((3, 14, 1))
    assert adopt.parse_compose_version("Docker Compose version v2.29.0") == (2, 29, 0)
    assert adopt.parse_compose_version("v2.24.4") == (2, 24, 4)
    assert adopt.parse_compose_version("nope") is None


def test_rerun_passes_dedicated_root(tmp_path: Path) -> None:
    """Record and holding live in layout content, so reruns stay dedicated."""
    checkout = _checkout(tmp_path)
    layout = tmp_path / "L"
    shims = _shims(tmp_path)

    first = _run_host(checkout, layout, shims, "--stop-after", "layout-file")
    assert first.returncode == 0, first.stderr
    second = _run_host(_managed_source(layout), layout, shims)
    assert second.returncode == 0, second.stderr


def test_drift_guard_matches_tracked_keys(tmp_path: Path) -> None:
    """Managed config keys equal the tracked devcontainer.json except two."""
    checkout = _checkout(tmp_path)
    layout = tmp_path / "L"
    shims = _shims(tmp_path)

    completed = _run_host(checkout, layout, shims)
    assert completed.returncode == 0, completed.stderr
    source = _managed_source(layout)
    managed = json.loads(
        (source / ".devcontainer" / "managed" / "devcontainer.json").read_text(
            encoding="utf-8"
        )
    )
    tracked = json.loads(
        adopt._strip_jsonc(
            (source / ".devcontainer" / "devcontainer.json").read_text(encoding="utf-8")
        )
    )
    assert set(managed) - set(tracked) <= {"dockerComposeFile", "workspaceFolder"}
    assert set(tracked) - set(managed) == set()
    for key in tracked:
        if key in ("dockerComposeFile", "workspaceFolder"):
            continue
        assert managed[key] == tracked[key]
    assert managed["dockerComposeFile"] == [
        "../../docker-compose.otel.yml",
        "../docker-compose.devcontainer.yml",
        "docker-compose.managed.yml",
    ]
    assert (
        managed["workspaceFolder"] == "/workspaces/finecode-layout/finecode/main/source"
    )


def _container_fixture(
    tmp_path: Path, *, prepare_exit: str = "0", map_only: bool = False
) -> tuple[Path, Path, dict[str, str]]:
    """Host-adopted fixture, remounted at the recorded path, plus fakes."""
    checkout = _checkout(tmp_path)
    layout = tmp_path / "L"
    mount_root = tmp_path / "M"
    mount_root.mkdir()
    shims = _shims(tmp_path)
    completed = _run_host(checkout, layout, shims, mount=str(mount_root.resolve()))
    assert completed.returncode == 0, completed.stderr
    # Simulate the container mount: the same tree visible at mounted_at.
    _ = shutil.copytree(layout / "finecode", mount_root / "finecode")
    mounted_layout = mount_root
    source = _managed_source(mounted_layout)

    address = env_layout.env_address(source, "dev_workspace")
    venv_bin = address / "bin"
    venv_bin.mkdir(parents=True)
    fake_python = venv_bin / "python"
    _ = fake_python.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *prepare-envs*) exit "$FAKE_PREPARE_EXIT";;\n'
        "  *) exit 0;;\n"
        "esac\n",
        encoding="utf-8",
    )
    _ = fake_python.chmod(fake_python.stat().st_mode | stat.S_IXUSR)

    bin_dir = tmp_path / "cbin"
    _ = bin_dir.mkdir()
    claude_log = tmp_path / "claude.log"
    claude = bin_dir / "claude"
    _ = claude.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{claude_log}"\n'
        'if [ "$1" = "mcp" ] && [ "$2" = "list" ]; then\n'
        f'  echo "finecode {address.as_posix()}";\n'
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    _ = claude.chmod(claude.stat().st_mode | stat.S_IXUSR)

    home = tmp_path / "home"
    settings = home / ".vscode-server" / "data" / "Machine" / "settings.json"
    _ = settings.parent.mkdir(parents=True)
    expected = str(address / "bin" / "python")
    if map_only:
        payload = {
            "finecode.devWorkspacePythonPaths": {source.resolve().as_posix(): expected}
        }
    else:
        payload = {
            "finecode.devWorkspacePythonPath": expected,
            "finecode.devWorkspacePythonPaths": {source.resolve().as_posix(): expected},
        }
    _ = settings.write_text(json.dumps(payload), encoding="utf-8")
    env = dict(
        os.environ,
        PATH=f"{bin_dir}{os.pathsep}{shims}{os.pathsep}{os.environ['PATH']}",
        HOME=str(home),
        FAKE_PREPARE_EXIT=prepare_exit,
    )
    return source, mounted_layout, env


def _run_container(
    source: Path, env: dict[str, str], *extra: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "container", *extra],
        cwd=source,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        env=env,
    )


def test_container_completes_and_reports(tmp_path: Path) -> None:
    """Passing checks mark container steps done and write the report."""
    source, layout, env = _container_fixture(tmp_path)

    completed = _run_container(source, env)

    assert completed.returncode == 0, completed.stderr
    entries = _entries(layout)
    for step in ("env-creation", "mcp-entry", "vscode-setting", "hooks-reinstall"):
        assert any(e["step"] == step and e["status"] == "done" for e in entries), step
    intended = [e for e in entries if e["step"] == "delete-holding"]
    assert intended and intended[-1]["status"] == "intended"
    report = layout / "finecode" / "main" / "adoption-report.md"
    assert report.exists()
    assert "AC 1 counts" in report.read_text(encoding="utf-8")
    holding = layout / "finecode" / "main" / "adoption-holding"
    assert holding.exists()

    deletion = _run_container(source, env, "--delete-holding")
    assert deletion.returncode == 0, deletion.stderr
    assert not holding.exists()


def test_container_refuses_delete_holding_without_checks(tmp_path: Path) -> None:
    """A failing pass check refuses the holding deletion and keeps it."""
    source, layout, env = _container_fixture(tmp_path, prepare_exit="1")

    completed = _run_container(source, env, "--delete-holding")

    assert completed.returncode != 0
    assert "prepare-envs failed" in completed.stderr
    holding = layout / "finecode" / "main" / "adoption-holding"
    assert holding.exists()


def test_adoption_container_step_accepts_map_entry(tmp_path: Path) -> None:
    """The container check accepts the map entry when the string is absent."""
    source, _layout, env = _container_fixture(tmp_path, map_only=True)

    completed = _run_container(source, env)

    assert completed.returncode == 0, completed.stderr


def test_adoption_one_shot_adopt_script_refuses_when_shared_holds_more_than_uv_cache(
    tmp_path: Path,
) -> None:
    """A non-cache shared entry stops the one-shot adoption (D12.cost-rerun)."""
    layout = tmp_path / "L"
    _ = (layout / ".shared" / "uv-cache").mkdir(parents=True)
    _ = (layout / ".shared" / "reservations").mkdir(parents=True)

    with pytest.raises(SystemExit, match="holds more than"):
        adopt.check_dedicated_root(layout, "main")

    shutil.rmtree(layout / ".shared" / "reservations")
    adopt.check_dedicated_root(layout, "main")
