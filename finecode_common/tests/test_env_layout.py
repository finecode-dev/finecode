"""Managed layout resolver: declarations resolve, breakage refuses loudly.

A managed checkout keeps environments outside the source root. Every
breakage of that declaration must refuse with a named case instead of
silently falling back to in-source paths.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from finecode_common import env_layout
from finecode_common.env_layout import (
    DeclarationRefused,
    env_address,
    find_layout,
    refuse_in_source_interpreter,
)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text, encoding="utf-8")


def _make_managed(tmp_path: Path) -> dict[str, Path]:
    wrapper = tmp_path / "L" / "finecode" / "ws"
    source = wrapper / "source"
    (source / ".git" / "finecode").mkdir(parents=True)
    wrapper_real = wrapper.resolve()
    # Ensure the wrapper exists on disk so resolve() is stable.
    wrapper.mkdir(parents=True, exist_ok=True)
    source.mkdir(parents=True, exist_ok=True)
    (source / ".git").mkdir(parents=True, exist_ok=True)
    _write_text(
        wrapper / "finecode-layout.toml",
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        'mounted_at = "{}"\n'.format(wrapper_real.as_posix()),
    )
    _write_text(
        source / ".git" / "finecode" / "managed-workspace.toml",
        'format_version = 1\nlayout_file = "../finecode-layout.toml"\n',
    )
    return {"wrapper": wrapper, "source": source}


def test_unmanaged_returns_none(tmp_path: Path) -> None:
    assert find_layout(tmp_path) is None
    assert (
        env_address(tmp_path / "proj", "env1") == tmp_path / "proj" / ".venvs" / "env1"
    )


def test_s1_same_address_from_root_and_subdir(tmp_path: Path) -> None:
    parts = _make_managed(tmp_path)
    source = parts["source"].resolve()
    project = source / "proj"
    project.mkdir(parents=True)
    deep = project / "a" / "b"
    deep.mkdir(parents=True)
    assert find_layout(source) == find_layout(deep)
    assert env_address(project, "dev").parent.parent.name == "proj"


def test_nested_git_without_flag_is_passed_over(tmp_path: Path) -> None:
    parts = _make_managed(tmp_path)
    source = parts["source"].resolve()
    nested = source / "sub" / ".agents" / ".git"
    nested.mkdir(parents=True)
    project = source / "sub"
    project.mkdir(parents=True, exist_ok=True)
    layout = find_layout(project)
    assert layout is not None
    assert layout.source_root == source


def test_symlinked_start_resolves_to_real_address(tmp_path: Path) -> None:
    parts = _make_managed(tmp_path)
    source = parts["source"].resolve()
    project = source / "proj"
    project.mkdir(parents=True)
    link = tmp_path / "link-proj"
    try:
        link.symlink_to(project, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert env_address(link, "dev") == env_address(project, "dev")


def test_in_source_venvs_refuses(tmp_path: Path) -> None:
    parts = _make_managed(tmp_path)
    source = parts["source"].resolve()
    (source / ".venvs").mkdir(parents=True)
    with pytest.raises(DeclarationRefused) as exc_info:
        env_address(source, "dev")
    assert exc_info.value.case == "in-source-environments"
    assert str(source / ".venvs") in exc_info.value.message


def test_flag_without_layout(tmp_path: Path) -> None:
    source = tmp_path / "source"
    flag = source / ".git" / "finecode" / "managed-workspace.toml"
    _write_text(flag, "format_version = 1\nlayout_file = 'x.toml'\n")
    with pytest.raises(DeclarationRefused) as exc_info:
        find_layout(source)
    assert exc_info.value.case == "flag-without-layout"
    assert str(flag) in exc_info.value.message


def test_layout_without_flag(tmp_path: Path) -> None:
    wrapper = tmp_path / "w"
    layout_file = wrapper / "finecode-layout.toml"
    _write_text(
        layout_file,
        "format_version = 1\nsource_root = 'source'\n"
        "envs_root = 'envs'\nmounted_at = '{}'\n".format(wrapper.resolve().as_posix()),
    )
    with pytest.raises(DeclarationRefused) as exc_info:
        find_layout(wrapper / "source")
    assert exc_info.value.case == "layout-without-flag"
    assert str(layout_file) in exc_info.value.message


def test_declaration_mismatch(tmp_path: Path) -> None:
    parts = _make_managed(tmp_path)
    flag = parts["source"] / ".git" / "finecode" / "managed-workspace.toml"
    _write_text(flag, "format_version = 1\nlayout_file = 'other.toml'\n")
    with pytest.raises(DeclarationRefused) as exc_info:
        find_layout(parts["source"])
    assert exc_info.value.case == "declaration-mismatch"
    assert str(flag) in exc_info.value.message


def test_git_not_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parts = _make_managed(tmp_path)
    source = parts["source"].resolve()
    real_is_dir = Path.is_dir

    def _fake_is_dir(self: Path) -> bool:
        if self == source / ".git":
            return False
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", _fake_is_dir)
    with pytest.raises(DeclarationRefused) as exc_info:
        find_layout(source)
    assert exc_info.value.case == "git-not-directory"
    assert str(source / ".git") in exc_info.value.message
    assert str(source) in exc_info.value.message


def test_envs_root_out_of_bounds(tmp_path: Path) -> None:
    parts = _make_managed(tmp_path)
    wrapper = parts["wrapper"]
    layout_file = wrapper / "finecode-layout.toml"
    _write_text(
        layout_file,
        "format_version = 1\nsource_root = 'source'\n"
        "envs_root = 'source/envs'\nmounted_at = '{}'\n".format(
            wrapper.resolve().as_posix()
        ),
    )
    with pytest.raises(DeclarationRefused) as exc_info:
        find_layout(parts["source"])
    assert exc_info.value.case == "envs-root-out-of-bounds"
    assert str(layout_file) in exc_info.value.message


def test_layout_malformed(tmp_path: Path) -> None:
    source = tmp_path / "source"
    flag = source / ".git" / "finecode" / "managed-workspace.toml"
    _write_text(flag, "format_version = 1\nlayout_file = '../finecode-layout.toml'\n")
    layout_file = tmp_path / "finecode-layout.toml"
    if layout_file.parent != source.parent:
        # Place the layout where the flag points: source/../finecode-layout.toml
        layout_file = source.parent / "finecode-layout.toml"
    _write_text(layout_file, "format_version = 999\nsource_root = 42\n")
    # Point the search at source; the layout's source_root must contain it,
    # but malformed files fail closed before containment is decided.
    with pytest.raises(DeclarationRefused) as exc_info:
        find_layout(source)
    assert exc_info.value.case in ("layout-malformed", "layout-without-flag")


def test_layout_malformed_unknown_keys(tmp_path: Path) -> None:
    parts = _make_managed(tmp_path)
    layout_file = parts["wrapper"] / "finecode-layout.toml"
    _write_text(
        layout_file,
        "format_version = 1\nsource_root = 'source'\n"
        "envs_root = 'envs'\nmounted_at = '{}'\nextra = 1\n".format(
            parts["wrapper"].resolve().as_posix()
        ),
    )
    with pytest.raises(DeclarationRefused) as exc_info:
        find_layout(parts["source"])
    assert exc_info.value.case == "layout-malformed"
    assert str(layout_file) in exc_info.value.message


def test_seen_at_other_path(tmp_path: Path) -> None:
    parts = _make_managed(tmp_path)
    layout_file = parts["wrapper"] / "finecode-layout.toml"
    _write_text(
        layout_file,
        "format_version = 1\nsource_root = 'source'\n"
        "envs_root = 'envs'\nmounted_at = '/elsewhere/wrapper'\n",
    )
    with pytest.raises(DeclarationRefused) as exc_info:
        find_layout(parts["source"])
    assert exc_info.value.case == "seen-at-other-path"
    assert "/elsewhere/wrapper" in exc_info.value.message
    assert str(parts["wrapper"].resolve()) in exc_info.value.message


def test_in_source_interpreter(tmp_path: Path) -> None:
    parts = _make_managed(tmp_path)
    source = parts["source"].resolve()
    with pytest.raises(DeclarationRefused) as exc_info:
        refuse_in_source_interpreter(source / "proj" / ".venv")
    assert exc_info.value.case == "in-source-interpreter"
    assert str(source) in exc_info.value.message


def test_interpreter_at_managed_env_address_passes(tmp_path: Path) -> None:
    """The managed address sits under the layout dir but outside the source
    root, where no flag covers it: that is the intended place, not a refusal."""
    parts = _make_managed(tmp_path)
    refuse_in_source_interpreter(
        parts["wrapper"].resolve() / "envs" / ".venvs" / "dev_workspace"
    )


def test_refuse_in_source_interpreter_unmanaged_passes(tmp_path: Path) -> None:
    refuse_in_source_interpreter(tmp_path / "elsewhere")


def test_python_too_old(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parts = _make_managed(tmp_path)
    monkeypatch.setitem(sys.modules, "tomllib", None)
    with pytest.raises(DeclarationRefused) as exc_info:
        find_layout(parts["source"])
    assert exc_info.value.case == "python-too-old"
    assert "3.11" in exc_info.value.message


def test_module_parses_on_python_38() -> None:
    import finecode_common

    module_file = Path(finecode_common.__file__).parent / "env_layout.py"
    source = module_file.read_text(encoding="utf-8")
    ast.parse(source, feature_version=(3, 8))
