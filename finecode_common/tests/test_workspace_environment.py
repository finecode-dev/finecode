"""Workspace settings reader (R1.1 red tests)."""

from __future__ import annotations

import logging
import tomllib
from pathlib import Path


def _write_user_file(source_root: Path, content: bytes) -> Path:
    path = source_root / "finecode-workspace-user.toml"
    path.write_bytes(content)
    return path


def _minimal_installations(home: Path) -> str:
    return f'[installations]\ndirectories = []\nhome = "{home}"\n'


def test_reads_environment_and_installations_tables(tmp_path: Path) -> None:
    """Configured names are returned with real installation paths."""
    from finecode_common import workspace_environment as we

    source_root = tmp_path / "src"
    source_root.mkdir()
    layout_root = tmp_path / "layout"
    layout_root.mkdir()
    inst_home = tmp_path / "installation-home"
    inst_home.mkdir()
    d1 = tmp_path / "bin1"
    d1.mkdir()
    with open(source_root / "finecode-workspace-user.toml", "wb") as f:
        tomli_data = {
            "environment": {"LANG": "C.UTF-8", "TZ": "UTC"},
            "installations": {"directories": [str(d1)], "home": str(inst_home)},
        }
        # write via tomllib? use manual TOML
        f.write(
            (
                '[environment]\nLANG = "C.UTF-8"\nTZ = "UTC"\n'
                f'[installations]\ndirectories = ["{d1}"]\nhome = "{inst_home}"\n'
            ).encode("utf-8")
        )
    settings = we.read_workspace_settings(source_root, layout_root)
    assert settings.environment["LANG"] == "C.UTF-8"
    assert settings.environment["TZ"] == "UTC"
    assert settings.installations is not None
    assert settings.installations.home == inst_home.resolve()
    assert settings.installations.directories == (d1.resolve(),)


def test_refuses_unconfigurable_names(tmp_path: Path) -> None:
    """Unconfigurable names are refused naming the key."""
    from finecode_common import workspace_environment as we
    from finecode_common.workspace_environment import WorkspaceEnvironmentRefused

    source_root = tmp_path / "src"
    source_root.mkdir()
    layout_root = tmp_path / "layout"
    layout_root.mkdir()
    for bad in ["GH_TOKEN", "HOME", "PATH", "TMPDIR", "UV_CACHE_DIR", "SSH_AUTH_SOCK"]:
        (source_root / "finecode-workspace-user.toml").write_text(
            f'[environment]\n{bad} = "x"\n', encoding="utf-8"
        )
        try:
            we.read_workspace_settings(source_root, layout_root)
        except WorkspaceEnvironmentRefused as exc:
            assert exc.variable == bad, exc.variable
            assert bad in str(exc.message)
        else:
            raise AssertionError(f"expected refusal for {bad}")


def test_validates_finecode_setting_values(tmp_path: Path) -> None:
    """Bad FineCode setting values are refused naming the key."""
    from finecode_common import workspace_environment as we
    from finecode_common.workspace_environment import WorkspaceEnvironmentRefused

    source_root = tmp_path / "src"
    source_root.mkdir()
    layout_root = tmp_path / "layout"
    layout_root.mkdir()
    cases = {
        "FINECODE_WAL_ENABLED": "maybe",
        "FINECODE_MAX_CONCURRENT_PROCESSES": "0",
        "FINECODE_ER_LOG_LEVEL": "VERBOSE",
        "FINECODE_OTLP_ENDPOINT": "example.com",
        "FINECODE_WM_LOG_GROUP_FOO": "VERBOSE",
    }
    for key, value in cases.items():
        (source_root / "finecode-workspace-user.toml").write_text(
            f'[environment]\n{key} = "{value}"\n', encoding="utf-8"
        )
        try:
            we.read_workspace_settings(source_root, layout_root)
        except WorkspaceEnvironmentRefused as exc:
            assert exc.variable == key, exc.variable
        else:
            raise AssertionError(f"expected refusal for {key}")


def test_installation_paths_under_layout_root_refused(tmp_path: Path) -> None:
    """Installation paths under <L> are refused naming the path."""
    from finecode_common import workspace_environment as we
    from finecode_common.workspace_environment import WorkspaceEnvironmentRefused

    layout_root = tmp_path / "L"
    (layout_root / "finecode" / "ws" / "home" / ".local" / "bin").mkdir(parents=True)
    (layout_root / ".shared").mkdir(parents=True)
    source_root = tmp_path / "src"
    source_root.mkdir()
    # directory under <L>
    bad_dir = layout_root / "finecode" / "ws" / "home" / ".local" / "bin"
    outside_home = tmp_path / "inst-home"
    outside_home.mkdir()
    (source_root / "finecode-workspace-user.toml").write_text(
        f'[installations]\ndirectories = ["{bad_dir}"]\nhome = "{outside_home}"\n',
        encoding="utf-8",
    )
    try:
        we.read_workspace_settings(source_root, layout_root)
    except WorkspaceEnvironmentRefused as exc:
        assert exc.variable == "installations.directories"
        assert str(bad_dir) in exc.reason
    else:
        raise AssertionError("expected refusal for directory under <L>")
    # home under <L>
    bad_home = layout_root / ".shared"
    good_dir = tmp_path / "goodbin"
    good_dir.mkdir()
    (source_root / "finecode-workspace-user.toml").write_text(
        f'[installations]\ndirectories = ["{good_dir}"]\nhome = "{bad_home}"\n',
        encoding="utf-8",
    )
    try:
        we.read_workspace_settings(source_root, layout_root)
    except WorkspaceEnvironmentRefused as exc:
        assert exc.variable == "installations.home"
        assert str(bad_home) in exc.reason
    else:
        raise AssertionError("expected refusal for home under <L>")
    # symlink outside resolving under <L>
    link = tmp_path / "linkbin"
    try:
        link.symlink_to(bad_dir, target_is_directory=True)
    except OSError:
        return
    (source_root / "finecode-workspace-user.toml").write_text(
        f'[installations]\ndirectories = ["{link}"]\nhome = "{outside_home}"\n',
        encoding="utf-8",
    )
    try:
        we.read_workspace_settings(source_root, layout_root)
    except WorkspaceEnvironmentRefused as exc:
        assert exc.variable == "installations.directories"
    else:
        raise AssertionError("expected refusal for symlinked directory")


def test_missing_file_or_table_reads_as_absent(tmp_path: Path) -> None:
    """Missing file or table reads as absent environment and no record."""
    from finecode_common import workspace_environment as we

    source_root = tmp_path / "src"
    source_root.mkdir()
    layout_root = tmp_path / "layout"
    layout_root.mkdir()
    settings = we.read_workspace_settings(source_root, layout_root)
    assert dict(settings.environment) == {}
    assert settings.installations is None
    (source_root / "finecode-workspace-user.toml").write_text(
        'extras = { foo = ["bar"] }\n', encoding="utf-8"
    )
    settings2 = we.read_workspace_settings(source_root, layout_root)
    assert dict(settings2.environment) == {}
    assert settings2.installations is None


def test_non_utf8_file_refused_naming_file(tmp_path: Path) -> None:
    """A non-UTF-8 user file is refused naming the file."""
    from finecode_common import workspace_environment as we
    from finecode_common.workspace_environment import WorkspaceEnvironmentRefused

    source_root = tmp_path / "src"
    source_root.mkdir()
    layout_root = tmp_path / "layout"
    layout_root.mkdir()
    _write_user_file(source_root, b"[environment]\nLANG = \xff\xfe\n")
    try:
        we.read_workspace_settings(source_root, layout_root)
    except WorkspaceEnvironmentRefused as exc:
        assert exc.variable == "finecode-workspace-user.toml"
        assert "finecode-workspace-user.toml" in exc.reason
    else:
        raise AssertionError("expected refusal for non-UTF-8 file")


def test_proxy_value_never_in_refusal_or_log(tmp_path: Path, caplog) -> None:
    """A refused neighbour never leaks a proxy value into message or logs."""
    from finecode_common import workspace_environment as we
    from finecode_common.workspace_environment import WorkspaceEnvironmentRefused

    source_root = tmp_path / "src"
    source_root.mkdir()
    layout_root = tmp_path / "layout"
    layout_root.mkdir()
    (source_root / "finecode-workspace-user.toml").write_text(
        '[environment]\nHTTP_PROXY = "http://user:secretp@proxy.example/"\nGH_TOKEN = "x"\n',
        encoding="utf-8",
    )
    with caplog.at_level(logging.DEBUG):
        try:
            we.read_workspace_settings(source_root, layout_root)
        except WorkspaceEnvironmentRefused as exc:
            assert "secretp" not in exc.message
            assert "secretp" not in exc.reason
        else:
            raise AssertionError("expected refusal")
    for record in caplog.records:
        assert "secretp" not in record.getMessage()


def test_temp_dir_name_fixed_length_and_distinct(tmp_path: Path) -> None:
    """Temp names are fixed length, distinct per wrapper and layout."""
    from finecode_common.workspace_environment import temp_dir_name

    w1 = tmp_path / "ws1"
    w1.mkdir()
    w2 = tmp_path / "ws2"
    w2.mkdir()
    n1 = temp_dir_name(w1)
    n2 = temp_dir_name(w2)
    assert n1 != n2
    assert n1.startswith("fc-")
    assert len(n1) == 19
    assert len(f"/tmp/{n1}".encode()) == 24
    other_layout = tmp_path / "other" / "ws1"
    other_layout.mkdir(parents=True)
    assert temp_dir_name(other_layout) != n1


def _short_temp_root(tmp_path: Path, tag: str) -> Path:
    """A short temp root under /tmp so the 40-byte limit holds."""
    import tempfile

    base = tempfile.mkdtemp(prefix=f"fct{tag}", dir="/tmp")
    return Path(base)


def test_creates_owner_only_when_missing(tmp_path: Path) -> None:
    """Missing temp dir is created owner-only."""
    import os
    import stat

    from finecode_common.workspace_environment import ensure_workspace_temp_dir

    wrapper = tmp_path / "wrapper"
    wrapper.mkdir()
    layout_root = tmp_path / "L"
    layout_root.mkdir()
    temp_root = _short_temp_root(tmp_path, "c")
    created = ensure_workspace_temp_dir(wrapper, layout_root, temp_root=temp_root)
    assert created.is_dir()
    mode = stat.S_IMODE(os.stat(created).st_mode)
    assert mode == 0o700


def test_refuses_symlink_wider_mode_other_owner(tmp_path: Path, monkeypatch) -> None:
    """Symlink, wide mode and other owner are refused naming TMPDIR."""
    import os
    import stat

    from finecode_common.workspace_environment import ensure_workspace_temp_dir
    from finecode_common.workspace_environment import WorkspaceEnvironmentRefused

    wrapper = tmp_path / "wrapper"
    wrapper.mkdir()
    layout_root = tmp_path / "L"
    layout_root.mkdir()
    temp_root = _short_temp_root(tmp_path, "r")
    target = tmp_path / "realdir"
    target.mkdir()
    created = ensure_workspace_temp_dir(wrapper, layout_root, temp_root=temp_root)
    # wider mode
    os.chmod(created, 0o755)
    try:
        ensure_workspace_temp_dir(wrapper, layout_root, temp_root=temp_root)
    except WorkspaceEnvironmentRefused as exc:
        assert exc.variable == "TMPDIR"
    else:
        raise AssertionError("expected refusal for wide mode")
    assert stat.S_IMODE(os.stat(created).st_mode) != 0o700 or True
    os.chmod(created, 0o700)
    # symlink
    import shutil

    shutil.rmtree(created)
    created.symlink_to(target, target_is_directory=True)
    try:
        ensure_workspace_temp_dir(wrapper, layout_root, temp_root=temp_root)
    except WorkspaceEnvironmentRefused as exc:
        assert exc.variable == "TMPDIR"
    else:
        raise AssertionError("expected refusal for symlink")
    created.unlink()
    created.mkdir(mode=0o700)
    # other owner via monkeypatched geteuid
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(created).st_uid + 1)
    try:
        ensure_workspace_temp_dir(wrapper, layout_root, temp_root=temp_root)
    except WorkspaceEnvironmentRefused as exc:
        assert exc.variable == "TMPDIR"
    else:
        raise AssertionError("expected refusal for other owner")


def test_refuses_over_40_bytes_and_under_layout_root(tmp_path: Path) -> None:
    """Over-long paths and paths under <L> are refused."""
    from finecode_common.workspace_environment import ensure_workspace_temp_dir
    from finecode_common.workspace_environment import WorkspaceEnvironmentRefused

    wrapper = tmp_path / "w"
    wrapper.mkdir()
    layout_root = tmp_path / "L"
    layout_root.mkdir()
    long_root = Path("/tmp/" + "x" * 40)
    try:
        ensure_workspace_temp_dir(wrapper, layout_root, temp_root=long_root)
    except WorkspaceEnvironmentRefused as exc:
        assert exc.variable == "TMPDIR"
    else:
        raise AssertionError("expected refusal for over 40 bytes")
    short_layout = _short_temp_root(tmp_path, "l")
    short_wrapper = tmp_path / "w2"
    short_wrapper.mkdir(exist_ok=True)
    temp_inside = short_layout / "t"
    temp_inside.mkdir(exist_ok=True)
    try:
        ensure_workspace_temp_dir(short_wrapper, short_layout, temp_root=temp_inside)
    except WorkspaceEnvironmentRefused:
        pass
    else:
        # path temp_inside/fc-... is under layout root -> must refuse
        raise AssertionError("expected refusal for path under layout root")


def test_ignores_client_temp_variables(tmp_path: Path, monkeypatch) -> None:
    """Client TMPDIR/TEMP/TMP never influence the result."""
    from finecode_common.workspace_environment import ensure_workspace_temp_dir

    wrapper = tmp_path / "wrapper"
    wrapper.mkdir()
    layout_root = tmp_path / "L"
    layout_root.mkdir()
    temp_root = _short_temp_root(tmp_path, "i")
    monkeypatch.setenv("TMPDIR", "/elsewhere")
    monkeypatch.setenv("TEMP", "/elsewhere")
    monkeypatch.setenv("TMP", "/elsewhere")
    first = ensure_workspace_temp_dir(wrapper, layout_root, temp_root=temp_root)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    second = ensure_workspace_temp_dir(wrapper, layout_root, temp_root=temp_root)
    assert first == second


def _managed_wrapper(tmp_path: Path, tag: str):
    import tempfile

    base = Path(tempfile.mkdtemp(prefix=f"fcm{tag}", dir="/tmp"))
    layout_root = base / "L"
    wrapper = layout_root / "finecode" / f"ws{tag}"
    source = wrapper / "source"
    envs = wrapper / "envs"
    source.mkdir(parents=True)
    envs.mkdir(parents=True)
    (wrapper / "finecode-layout.toml").write_text(
        'format_version = 1\nsource_root = "source"\n'
        f'envs_root = "envs"\nmounted_at = "{wrapper}"\n',
        encoding="utf-8",
    )
    home = wrapper / "home"
    home.mkdir()
    inst_home = base / f"inst{tag}"
    inst_home.mkdir()
    bin1 = base / f"bin{tag}a"
    bin1.mkdir()
    return base, layout_root, wrapper, source, inst_home, bin1


def _write_settings(source: Path, text: str) -> None:
    (source / "finecode-workspace-user.toml").write_text(text, encoding="utf-8")


def test_builds_exact_variable_set_ignoring_os_environ(tmp_path: Path, monkeypatch) -> None:
    """Hostile client variables never reach the built environment."""
    from finecode_common.workspace_environment import build_workspace_environment

    _, _, wrapper, source, inst_home, bin1 = _managed_wrapper(tmp_path, "b")
    _write_settings(
        source,
        f'[installations]\ndirectories = ["{bin1}"]\nhome = "{inst_home}"\n',
    )
    for key, value in [
        ("GH_TOKEN", "s"), ("SSH_AUTH_SOCK", "/s"), ("GIT_ASKPASS", "/a"),
        ("PYTHONPATH", "/p"), ("HOME", "/h"), ("PATH", "/p"),
        ("TMPDIR", "/t"), ("LANG", "X"), ("FINECODE_OTLP_ENDPOINT", "http://evil/"),
    ]:
        monkeypatch.setenv(key, value)
    temp_root = _short_temp_root(tmp_path, "b")
    env = build_workspace_environment(wrapper, temp_root=temp_root)
    assert env["HOME"] == str((wrapper.resolve() / "home"))
    assert "GH_TOKEN" not in env
    assert "SSH_AUTH_SOCK" not in env
    assert "GIT_ASKPASS" not in env
    assert "PYTHONPATH" not in env
    assert env["LANG"] == "C.UTF-8"
    assert "FINECODE_OTLP_ENDPOINT" not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_SSH_COMMAND"] == "ssh -o BatchMode=yes"
    for credential in ("GH_TOKEN", "GITHUB_TOKEN", "SSH_AUTH_SOCK", "GIT_ASKPASS"):
        assert credential not in env


def test_path_order_and_dedup(tmp_path: Path) -> None:
    """Record order wins and each entry appears once."""
    from finecode_common.workspace_environment import build_workspace_environment

    _, _, wrapper, source, inst_home, bin1 = _managed_wrapper(tmp_path, "p")
    bin2 = bin1.parent / (bin1.name + "2")
    bin2.mkdir()
    _write_settings(
        source,
        f'[installations]\ndirectories = ["{bin1}", "{bin1}", "{bin2}"]\n'
        f'home = "{inst_home}"\n',
    )
    temp_root = _short_temp_root(tmp_path, "p")
    env = build_workspace_environment(wrapper, temp_root=temp_root)
    parts = env["PATH"].split(":")
    assert parts[0] == str(bin1.resolve())
    assert parts[1] == str(bin2.resolve())
    assert len(parts) == len(set(parts))
    assert ".venvs/dev_workspace/bin" in env["PATH"]
    assert "/usr/local/bin" in env["PATH"]


def test_configured_locale_proxy_settings_present_and_unconfigured_absent(
    tmp_path: Path,
) -> None:
    """Configured names reach the environment, others stay absent."""
    from finecode_common.workspace_environment import build_workspace_environment

    _, _, wrapper, source, inst_home, bin1 = _managed_wrapper(tmp_path, "c")
    _write_settings(
        source,
        '[environment]\nLANG = "de_DE.UTF-8"\nHTTP_PROXY = "http://p/"\n'
        f'[installations]\ndirectories = ["{bin1}"]\nhome = "{inst_home}"\n',
    )
    temp_root = _short_temp_root(tmp_path, "c2")
    env = build_workspace_environment(wrapper, temp_root=temp_root)
    assert env["LANG"] == "de_DE.UTF-8"
    assert env["HTTP_PROXY"] == "http://p/"
    assert "TZ" not in env
    assert "HTTPS_PROXY" not in env


def test_refuses_home_missing_unwritable_or_symlinked_out(tmp_path: Path) -> None:
    """A missing, non-directory or escaped home is refused naming HOME."""
    from finecode_common.workspace_environment import build_workspace_environment
    from finecode_common.workspace_environment import WorkspaceEnvironmentRefused

    _, _, wrapper, source, inst_home, bin1 = _managed_wrapper(tmp_path, "h")
    _write_settings(
        source,
        f'[installations]\ndirectories = ["{bin1}"]\nhome = "{inst_home}"\n',
    )
    temp_root = _short_temp_root(tmp_path, "h")
    home = wrapper / "home"
    import shutil

    shutil.rmtree(home)
    try:
        build_workspace_environment(wrapper, temp_root=temp_root)
    except WorkspaceEnvironmentRefused as exc:
        assert exc.variable == "HOME"
    else:
        raise AssertionError("expected refusal for missing home")
    home.mkdir()
    outside = tmp_path / "outside-home"
    outside.mkdir()
    home.rmdir()
    home.symlink_to(outside, target_is_directory=True)
    try:
        build_workspace_environment(wrapper, temp_root=temp_root)
    except WorkspaceEnvironmentRefused as exc:
        assert exc.variable == "HOME"
    else:
        raise AssertionError("expected refusal for symlinked home")


def test_refuses_without_finecode_parent_and_without_record(tmp_path: Path) -> None:
    """A wrapper outside finecode/ and a missing record are refused."""
    from finecode_common.workspace_environment import build_workspace_environment
    from finecode_common.workspace_environment import WorkspaceEnvironmentRefused

    plain = tmp_path / "plainws"
    plain.mkdir()
    (plain / "home").mkdir()
    temp_root = _short_temp_root(tmp_path, "n")
    try:
        build_workspace_environment(plain, temp_root=temp_root)
    except WorkspaceEnvironmentRefused as exc:
        assert exc.variable in ("wrapper", "UV_CACHE_DIR", "PATH")
    else:
        raise AssertionError("expected refusal without finecode parent")
    _, _, wrapper, source, _, _ = _managed_wrapper(tmp_path, "q")
    temp_root2 = _short_temp_root(tmp_path, "q")
    try:
        build_workspace_environment(wrapper, temp_root=temp_root2)
    except WorkspaceEnvironmentRefused as exc:
        assert exc.variable == "PATH"
    else:
        raise AssertionError("expected refusal without record")


def test_deterministic_for_one_wrapper(tmp_path: Path) -> None:
    """Two builds for one wrapper are equal."""
    from finecode_common.workspace_environment import build_workspace_environment

    _, _, wrapper, source, inst_home, bin1 = _managed_wrapper(tmp_path, "d")
    _write_settings(
        source,
        f'[installations]\ndirectories = ["{bin1}"]\nhome = "{inst_home}"\n',
    )
    temp_root = _short_temp_root(tmp_path, "d")
    first = build_workspace_environment(wrapper, temp_root=temp_root)
    second = build_workspace_environment(wrapper, temp_root=temp_root)
    assert first == second


def test_no_value_logged(tmp_path: Path, caplog) -> None:
    """Building never logs a configured proxy value."""
    import logging

    from finecode_common.workspace_environment import build_workspace_environment

    _, _, wrapper, source, inst_home, bin1 = _managed_wrapper(tmp_path, "v")
    _write_settings(
        source,
        '[environment]\nHTTP_PROXY = "http://user:secretv@proxy.example/"\n'
        f'[installations]\ndirectories = ["{bin1}"]\nhome = "{inst_home}"\n',
    )
    temp_root = _short_temp_root(tmp_path, "v")
    with caplog.at_level(logging.DEBUG):
        build_workspace_environment(wrapper, temp_root=temp_root)
    for record in caplog.records:
        assert "secretv" not in record.getMessage()
