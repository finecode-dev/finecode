"""The fc-env launcher resolves and execs managed envs (P5.1, P5.3, P5.4).

In-source scripts reach environments through one stdlib launcher instead
of hardcoding `.venvs` paths. Every form refuses with a named case before
execing anything foreign, and the launched interpreter's own prefix is the
managed address — so discovery files stay outside the source root.
"""

from __future__ import annotations

import ast
import os
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LAUNCHER = _REPO_ROOT / "scripts" / "fc-env"
_ENV_LAYOUT = (
    _REPO_ROOT / "finecode_common" / "src" / "finecode_common" / "env_layout.py"
)


def _fake_source(tmp_path: Path) -> Path:
    """A source root containing a working launcher copy (hermetic)."""
    src = tmp_path / "src"
    scripts = src / "scripts"
    scripts.mkdir(parents=True)
    _ = shutil.copy(_LAUNCHER, scripts / "fc-env")
    _ = (scripts / "fc-env").chmod(0o755)
    pkg = src / "finecode_common" / "src" / "finecode_common"
    pkg.mkdir(parents=True)
    _ = shutil.copy(_ENV_LAYOUT, pkg / "env_layout.py")
    _ = (src / ".git" / "finecode").mkdir(parents=True, exist_ok=True)
    return src


def _declare_managed(src: Path, *, name: str = "ws") -> tuple[Path, Path]:
    wrapper = src.parent / "L" / "finecode" / name
    wrapper.mkdir(parents=True, exist_ok=True)
    _ = (src / ".git" / "finecode").mkdir(parents=True, exist_ok=True)
    _ = (wrapper / "finecode-layout.toml").write_text(
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{wrapper.resolve().as_posix()}"\n',
        encoding="utf-8",
    )
    # The source lives at <wrapper>/source for the declaration to close.
    return wrapper, src


def _run_launcher(
    args: list[str],
    cwd: Path,
    launcher_src: Path | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    root = launcher_src if launcher_src is not None else cwd
    return subprocess.run(
        [sys.executable, str(root / "scripts" / "fc-env"), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def _make_real_venv(address: Path) -> Path:
    import venv as _venv

    builder = _venv.EnvBuilder(with_pip=False, clear=True)
    builder.create(address)
    python = address / (
        "Scripts/python.exe" if sys.platform == "win32" else "bin/python"
    )
    assert python.exists()
    return python


def test_launcher_parses_on_old_python() -> None:
    """The launcher must reach the python-too-old refusal on old Pythons."""
    source = _LAUNCHER.read_text(encoding="utf-8")
    _ = ast.parse(source, feature_version=(3, 8))


def test_address_form_unmanaged(tmp_path: Path) -> None:
    """Unmanaged `address` prints the in-source spelling from any cwd."""
    src = _fake_source(tmp_path)
    _ = (src / "sub").mkdir()
    for cwd in (src, src / "sub"):
        completed = _run_launcher(
            ["address", ".", "dev_workspace"], cwd, launcher_src=src
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == str(src / ".venvs" / "dev_workspace")


def test_address_form_managed(tmp_path: Path) -> None:
    """Managed `address` prints the envs-root spelling from any cwd."""
    src = _fake_source(tmp_path)
    wrapper, _ = _declare_managed(src)
    _ = (src / ".git" / "finecode" / "managed-workspace.toml").write_text(
        "format_version = 1\nlayout_file = '../finecode-layout.toml'\n",
        encoding="utf-8",
    )
    # Move the source under the wrapper so the declaration closes.
    target = wrapper / "source"
    for child in list(src.iterdir()):
        _ = shutil.move(str(child), target / child.name)
    _ = (target / "sub").mkdir(exist_ok=True)
    for cwd in (target, target / "sub"):
        completed = _run_launcher(
            ["address", ".", "dev_workspace"], cwd, launcher_src=target
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == str(
            wrapper / "envs" / ".venvs" / "dev_workspace"
        )


def test_env_path_missing_unmanaged_is_silent_exit_1(tmp_path: Path) -> None:
    """A missing unmanaged env exits 1 with no output (shell keeps going)."""
    src = _fake_source(tmp_path)
    completed = _run_launcher(["env-path", ".", "dev_workspace"], src)
    assert completed.returncode == 1
    assert completed.stdout == ""
    assert completed.stderr == ""


def test_env_path_missing_managed_names_it(tmp_path: Path) -> None:
    """A missing managed env exits 2 with environment-missing."""
    src = _fake_source(tmp_path)
    wrapper, _ = _declare_managed(src)
    _ = (src / ".git" / "finecode" / "managed-workspace.toml").write_text(
        "format_version = 1\nlayout_file = '../finecode-layout.toml'\n",
        encoding="utf-8",
    )
    target = wrapper / "source"
    for child in list(src.iterdir()):
        _ = shutil.move(str(child), target / child.name)
    completed = _run_launcher(["env-path", ".", "dev_workspace"], target)
    assert completed.returncode == 2
    assert "environment-missing" in completed.stderr


def test_run_missing_env_refuses(tmp_path: Path) -> None:
    """`run` never execs a missing interpreter; it names environment-missing."""
    src = _fake_source(tmp_path)
    completed = _run_launcher(["run", ".", "dev_workspace", "-c", "pass"], src)
    assert completed.returncode == 2
    assert "environment-missing" in completed.stderr


def test_refusal_names_case(tmp_path: Path) -> None:
    """A broken declaration exits 2 naming the case on every form."""
    src = _fake_source(tmp_path)
    _ = (src / ".git" / "finecode").mkdir(parents=True, exist_ok=True)
    _ = (src / ".git" / "finecode" / "managed-workspace.toml").write_text(
        "format_version = 1\nlayout_file = 'x.toml'\n", encoding="utf-8"
    )
    for form in ("address", "env-path", "run"):
        completed = _run_launcher([form, ".", "dev_workspace"], src)
        assert completed.returncode == 2
        assert "flag-without-layout" in completed.stderr


def test_run_launches_managed_prefix_and_passes_status(tmp_path: Path) -> None:
    """The launched interpreter's prefix is the address; status passes through."""
    src = _fake_source(tmp_path)
    wrapper, _ = _declare_managed(src)
    _ = (src / ".git" / "finecode" / "managed-workspace.toml").write_text(
        "format_version = 1\nlayout_file = '../finecode-layout.toml'\n",
        encoding="utf-8",
    )
    target = wrapper / "source"
    for child in list(src.iterdir()):
        _ = shutil.move(str(child), target / child.name)
    from finecode_common import env_layout

    address = env_layout.env_address(target, "dev_workspace")
    _ = _make_real_venv(address)

    prefix = _run_launcher(
        ["run", ".", "dev_workspace", "-c", "import sys; print(sys.prefix)"], target
    )
    assert prefix.returncode == 0, prefix.stderr
    assert prefix.stdout.strip() == str(address)

    discovery = _run_launcher(
        [
            "run",
            ".",
            "dev_workspace",
            "-c",
            (
                "import sys; from pathlib import Path;"
                " print(Path(sys.executable).parent.parent"
                " / 'cache' / 'finecode' / 'wm_port')"
            ),
        ],
        target,
    )
    assert discovery.returncode == 0, discovery.stderr
    assert discovery.stdout.strip().startswith(str(address))

    status = _run_launcher(
        ["run", ".", "dev_workspace", "-c", "import sys; sys.exit(42)"], target
    )
    assert status.returncode == 42

    sig = _run_launcher(
        [
            "run",
            ".",
            "dev_workspace",
            "-c",
            "import os, signal; os.kill(os.getpid(), signal.SIGTERM)",
        ],
        target,
    )
    assert sig.returncode == -int(signal.SIGTERM)


def test_python_too_old_simulated(tmp_path: Path) -> None:
    """Without tomllib a declaration refuses as python-too-old (P-6)."""
    src = _fake_source(tmp_path / "m")
    _ = (src / ".git" / "finecode" / "managed-workspace.toml").write_text(
        "format_version = 1\nlayout_file = '../finecode-layout.toml'\n",
        encoding="utf-8",
    )
    _ = (src.parent / "finecode-layout.toml").write_text(
        "format_version = 1\nsource_root = 'src'\n"
        "envs_root = 'envs'\nmounted_at = '/x'\n",
        encoding="utf-8",
    )
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    _ = (shadow / "tomllib.py").write_text('raise ImportError("blocked")\n')
    env = dict(os.environ, PYTHONPATH=str(shadow))
    managed = subprocess.run(
        [sys.executable, str(src / "scripts" / "fc-env"), "address", ".", "e"],
        cwd=src,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env=env,
    )
    assert managed.returncode == 2
    assert "python-too-old" in managed.stderr
    assert "3.11" in managed.stderr

    plain = _fake_source(tmp_path / "plain-src")
    unmanaged = subprocess.run(
        [sys.executable, str(plain / "scripts" / "fc-env"), "address", ".", "e"],
        cwd=plain,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env=env,
    )
    assert unmanaged.returncode == 0


def _write_seed_fixture(
    tmp_path: Path, *, mounted_at: str | None
) -> tuple[Path, Path, Path]:
    """Seed fixture: a managed checkout root with launcher/resolver/seed copies."""
    wrapper = tmp_path / "L" / "finecode" / "ws"
    src = wrapper / "source"
    scripts = src / "scripts"
    scripts.mkdir(parents=True)
    _ = shutil.copy(_LAUNCHER, scripts / "fc-env")
    _ = (scripts / "fc-env").chmod(0o755)
    pkg = src / "finecode_common" / "src" / "finecode_common"
    pkg.mkdir(parents=True)
    _ = shutil.copy(_ENV_LAYOUT, pkg / "env_layout.py")
    _ = shutil.copy(
        _REPO_ROOT / "finecode_common" / "src" / "finecode_common" / "cache_reuse.py",
        pkg / "cache_reuse.py",
    )
    wrapper.mkdir(parents=True, exist_ok=True)
    if mounted_at is None:
        mounted = wrapper.resolve().as_posix()
    else:
        mounted = mounted_at
    _ = (wrapper / "finecode-layout.toml").write_text(
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{mounted}"\n',
        encoding="utf-8",
    )
    _ = (src / ".git" / "finecode").mkdir(parents=True, exist_ok=True)
    _ = (src / ".git" / "finecode" / "managed-workspace.toml").write_text(
        "format_version = 1\nlayout_file = '../finecode-layout.toml'\n",
        encoding="utf-8",
    )
    # The seed is written for a checkout root; point it at the fixture by
    # running it with cwd=src (all paths inside are relative).
    seed = src / "scripts" / "setup-dev-workspace.sh"
    _ = shutil.copy(_REPO_ROOT / "scripts" / "setup-dev-workspace.sh", seed)
    env_dir = wrapper / "envs" / ".venvs" / "dev_workspace"
    return src, env_dir, seed


def test_seed_refuses_foreign_mount_before_rm(tmp_path: Path) -> None:
    """S4: the seed exits non-zero before rm -rf; the sentinel survives (P5.4)."""
    src, env_dir, seed = _write_seed_fixture(tmp_path, mounted_at="/elsewhere/wrapper")
    env_dir.mkdir(parents=True)
    sentinel = env_dir / "sentinel.txt"
    _ = sentinel.write_text("do not delete", encoding="utf-8")

    completed = subprocess.run(
        ["sh", str(seed)],
        cwd=src,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert completed.returncode != 0
    assert "seen-at-other-path" in completed.stderr
    assert sentinel.read_text(encoding="utf-8") == "do not delete"


def test_seed_skips_valid_env(tmp_path: Path) -> None:
    """S1 with a valid env prints 'valid; skipping' without recreating (P5.4)."""
    src, env_dir, seed = _write_seed_fixture(tmp_path, mounted_at=None)
    bin_dir = env_dir / "bin"
    bin_dir.mkdir(parents=True)
    fake_python = bin_dir / "python"
    _ = fake_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_python.chmod(
        fake_python.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    )

    completed = subprocess.run(
        ["sh", str(seed)],
        cwd=src,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "valid; skipping" in completed.stdout


def _run_seed_recreate(tmp_path: Path, *, pipx_list: str) -> tuple[Path, Path]:
    """Run the seed's recreate path with a fake pipx; stop before the install.

    Returns the pipx call log and the marker the stub editables lister writes
    when the seed gets past the uv step.
    """
    src, _env_dir, seed = _write_seed_fixture(tmp_path, mounted_at=None)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    pipx_log = tmp_path / "pipx-calls.txt"
    reached = tmp_path / "reached-editables.txt"
    pipx = fakebin / "pipx"
    _ = pipx.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{pipx_log}"\n'
        'if [ "$1" = list ]; then\n'
        f"    printf '%s' '{pipx_list}'\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    pipx.chmod(0o755)
    (fakebin / "python").symlink_to(sys.executable)
    _ = (src / "scripts" / "list_dev_workspace_editables.py").write_text(
        f"from pathlib import Path\nPath({str(reached)!r}).touch()\nraise SystemExit(1)\n",
        encoding="utf-8",
    )

    _ = subprocess.run(
        ["sh", str(seed)],
        cwd=src,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env={"PATH": f"{fakebin}:/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    return pipx_log, reached


def test_seed_skips_pipx_when_pinned_uv_is_installed(tmp_path: Path) -> None:
    """A pipx-managed uv 0.11.x is not force-reinstalled.

    pipx's uv backend recreates the venv with `uv venv`, which refuses an
    existing venv without --clear, so a forced reinstall fails every run.
    """
    pipx_log, reached = _run_seed_recreate(
        tmp_path, pipx_list="pipx 1.14.0\nuv 0.11.33\n"
    )

    assert reached.exists()
    calls = pipx_log.read_text(encoding="utf-8") if pipx_log.exists() else ""
    assert "install" not in calls


def test_seed_installs_uv_when_pipx_lacks_pinned_version(tmp_path: Path) -> None:
    """Without a pipx-managed uv 0.11.x the seed installs it."""
    pipx_log, reached = _run_seed_recreate(
        tmp_path, pipx_list="pipx 1.14.0\nuv 0.13.10\n"
    )

    assert reached.exists()
    assert "install --force uv==0.11.*" in pipx_log.read_text(encoding="utf-8")


def _run_setup_shell(home: Path) -> None:
    completed = subprocess.run(
        ["sh", str(_REPO_ROOT / ".devcontainer" / "setup-shell.sh")],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env=dict(os.environ, HOME=str(home)),
    )
    assert completed.returncode == 0, completed.stderr


def _sourced_marker(home: Path, cwd: Path) -> tuple[str, str, str]:
    """Source the generated .bashrc in sh and report marker/out/err."""
    script = (
        "MARKER=unset; "
        '. "$HOME/.bashrc" >"$HOME/rc-out.txt" 2>"$HOME/rc-err.txt"; '
        'echo "marker=${MARKER-unset}"'
    )
    completed = subprocess.run(
        ["sh", "-c", script],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env=dict(os.environ, HOME=str(home)),
    )
    out = (home / "rc-out.txt").read_text(encoding="utf-8")
    err = (home / "rc-err.txt").read_text(encoding="utf-8")
    return completed.stdout.strip(), out, err


def _managed_case(tmp_path: Path, name: str, *, mounted_ok: bool) -> Path:
    src = _fake_source(tmp_path / name)
    wrapper = tmp_path / name / "L" / "finecode" / "ws"
    wrapper.mkdir(parents=True)
    _ = (src / ".git" / "finecode").mkdir(parents=True, exist_ok=True)
    mounted = wrapper.resolve().as_posix() if mounted_ok else "/elsewhere/wrapper"
    _ = (wrapper / "finecode-layout.toml").write_text(
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{mounted}"\n',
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


def _s1_env_with_activate(target: Path) -> None:
    from finecode_common import env_layout

    address = env_layout.env_address(target, "dev_workspace")
    bin_dir = address / "bin"
    bin_dir.mkdir(parents=True)
    _ = (bin_dir / "python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    _ = (bin_dir / "python").chmod(0o755)
    _ = (bin_dir / "activate").write_text("MARKER=sourced\n", encoding="utf-8")


@pytest.mark.parametrize("case", ["s1", "s2-missing", "s3", "s4"])
def test_activation_stanza(tmp_path: Path, case: str) -> None:
    """The shell stanza activates on exit 0, stays silent on 1, errors on 2."""
    home = tmp_path / "home"
    home.mkdir()
    if case == "s1":
        target = _managed_case(tmp_path, "act-s1", mounted_ok=True)
        _s1_env_with_activate(target)
        cwd = target
    elif case == "s2-missing":
        cwd = _fake_source(tmp_path / "act-s2")
    elif case == "s3":
        src = _fake_source(tmp_path / "act-s3")
        _ = (src / ".git" / "finecode").mkdir(parents=True, exist_ok=True)
        _ = (src / ".git" / "finecode" / "managed-workspace.toml").write_text(
            "format_version = 1\nlayout_file = 'x.toml'\n", encoding="utf-8"
        )
        cwd = src
    else:
        cwd = _managed_case(tmp_path, "act-s4", mounted_ok=False)

    _run_setup_shell(home)
    marker, _out, err = _sourced_marker(home, cwd)

    if case == "s1":
        assert marker == "marker=sourced"
    elif case == "s2-missing":
        assert marker == "marker=unset"
        assert err == ""
    else:
        assert marker == "marker=unset"
        assert "fc-env:" in err


def _managed_target(tmp_path: Path) -> tuple[Path, Path]:
    """A closed managed tree; returns (wrapper, source-under-wrapper)."""
    src = _fake_source(tmp_path)
    wrapper, _ = _declare_managed(src)
    _ = (src / ".git" / "finecode" / "managed-workspace.toml").write_text(
        "format_version = 1\nlayout_file = '../finecode-layout.toml'\n",
        encoding="utf-8",
    )
    target = wrapper / "source"
    for child in list(src.iterdir()):
        _ = shutil.move(str(child), target / child.name)
    return wrapper, target


def test_layout_subcommand_prints_each_field_for_managed_tree(
    tmp_path: Path,
) -> None:
    """`layout` prints the wrapper, source, envs and layout roots of a managed tree."""
    wrapper, target = _managed_target(tmp_path)
    expected = {
        "layout-root": wrapper.parent.parent,
        "wrapper": wrapper,
        "source": wrapper / "source",
        "envs": wrapper / "envs",
    }
    for field, path in expected.items():
        completed = _run_launcher(["layout", field], target, launcher_src=target)
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == str(path)


def test_layout_subcommand_exit_3_when_unmanaged(tmp_path: Path) -> None:
    """`layout` exits 3 naming unmanaged when no declaration is present."""
    src = _fake_source(tmp_path)
    completed = _run_launcher(["layout", "layout-root"], src)
    assert completed.returncode == 3
    assert "unmanaged" in completed.stderr


def test_layout_subcommand_refuses_broken_declaration_with_case_name(
    tmp_path: Path,
) -> None:
    """`layout` on a broken declaration exits 1 with the refusal case."""
    src = _fake_source(tmp_path)
    _ = (src / ".git" / "finecode").mkdir(parents=True, exist_ok=True)
    _ = (src / ".git" / "finecode" / "managed-workspace.toml").write_text(
        "format_version = 1\nlayout_file = 'x.toml'\n", encoding="utf-8"
    )
    completed = _run_launcher(["layout", "wrapper"], src)
    assert completed.returncode == 1
    assert "flag-without-layout" in completed.stderr
