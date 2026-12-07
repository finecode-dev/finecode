"""Workspace identity reader: interpreter prefix to workspace, workspace listing.

An interpreter running from a managed environment belongs to exactly one
workspace. Anything else (a source checkout, /usr, a sibling wrapper) belongs
to none, so callers can allow it without consulting a sibling list.
"""

from __future__ import annotations

import typing
from pathlib import Path

import pytest

from finecode_common import env_layout
from finecode_common.env_layout import (
    DeclarationRefused,
    list_workspaces,
    refuse_other_workspace,
    refuse_wm_start_if_removing,
    workspace_of_interpreter,
)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text, encoding="utf-8")


def _make_workspace(layout_root: Path, name: str) -> dict[str, Path]:
    wrapper = layout_root / "finecode" / name
    source = wrapper / "source"
    (source / ".git" / "finecode").mkdir(parents=True, exist_ok=True)
    wrapper.mkdir(parents=True, exist_ok=True)
    source.mkdir(parents=True, exist_ok=True)
    (source / ".git").mkdir(parents=True, exist_ok=True)
    wrapper_real = wrapper.resolve()
    _write_text(
        wrapper / "finecode-layout.toml",
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{wrapper_real.as_posix()}"\n',
    )
    _write_text(
        source / ".git" / "finecode" / "managed-workspace.toml",
        'format_version = 1\nlayout_file = "../finecode-layout.toml"\n',
    )
    (wrapper / "envs" / ".venvs" / "dev_workspace").mkdir(parents=True, exist_ok=True)
    return {"wrapper": wrapper, "source": source}


def test_interpreter_in_env_root_maps_to_its_workspace(tmp_path: Path) -> None:
    """An interpreter inside the workspace env root maps to that workspace."""
    parts = _make_workspace(tmp_path / "L", "ws")
    prefix = parts["wrapper"].resolve() / "envs" / ".venvs" / "dev_workspace"
    ref = workspace_of_interpreter(prefix)
    assert ref is not None
    assert ref.name == "ws"
    assert ref.wrapper == parts["wrapper"].resolve()
    assert ref.source_root == (parts["wrapper"].resolve() / "source")
    assert ref.envs_root == (parts["wrapper"].resolve() / "envs")


def test_interpreter_in_source_or_elsewhere_maps_to_none(tmp_path: Path) -> None:
    """Source checkouts, /usr and sibling dirs belong to no workspace."""
    parts = _make_workspace(tmp_path / "L", "ws")
    source = parts["source"].resolve()
    assert workspace_of_interpreter(source / "proj" / ".venv") is None
    assert workspace_of_interpreter(source) is None
    assert workspace_of_interpreter(Path("/usr")) is None
    assert workspace_of_interpreter(tmp_path / "elsewhere") is None


def test_symlinked_spelling_resolves_to_same_workspace(tmp_path: Path) -> None:
    """A prefix reached through a symlink resolves to the real wrapper."""
    parts = _make_workspace(tmp_path / "L", "ws")
    wrapper_real = parts["wrapper"].resolve()
    link = tmp_path / "link-ws"
    try:
        link.symlink_to(wrapper_real, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    ref = workspace_of_interpreter(link / "envs" / ".venvs" / "dev_workspace")
    assert ref is not None
    assert ref.wrapper == wrapper_real
    assert ref.name == "ws"


def test_list_workspaces_lists_each_readable_sibling(tmp_path: Path) -> None:
    """Every sibling with a readable layout file is listed by name."""
    layout_root = tmp_path / "L"
    _ = _make_workspace(layout_root, "ws1")
    _ = _make_workspace(layout_root, "ws2")
    refs = list_workspaces(layout_root)
    assert sorted(r.name for r in refs) == ["ws1", "ws2"]


def test_list_workspaces_skips_malformed_sibling_and_non_workspace_entries(
    tmp_path: Path,
) -> None:
    """Malformed layouts and stray directories are skipped, not refused."""
    layout_root = tmp_path / "L"
    _ = _make_workspace(layout_root, "good")
    bad = layout_root / "finecode" / "bad"
    bad.mkdir(parents=True, exist_ok=True)
    _write_text(bad / "finecode-layout.toml", "format_version = 999\n")
    stray = layout_root / "finecode" / "stray"
    stray.mkdir(parents=True, exist_ok=True)
    refs = list_workspaces(layout_root)
    assert [r.name for r in refs] == ["good"]


def test_layout_root_is_none_when_wrapper_is_not_under_a_finecode_directory(
    tmp_path: Path,
) -> None:
    """A managed wrapper outside <L>/finecode/ has no layout root."""
    wrapper = tmp_path / "standalone" / "ws"
    source = wrapper / "source"
    (source / ".git" / "finecode").mkdir(parents=True, exist_ok=True)
    wrapper.mkdir(parents=True, exist_ok=True)
    source.mkdir(parents=True, exist_ok=True)
    (source / ".git").mkdir(parents=True, exist_ok=True)
    wrapper_real = wrapper.resolve()
    _write_text(
        wrapper / "finecode-layout.toml",
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{wrapper_real.as_posix()}"\n',
    )
    _write_text(
        source / ".git" / "finecode" / "managed-workspace.toml",
        'format_version = 1\nlayout_file = "../finecode-layout.toml"\n',
    )
    ref = workspace_of_interpreter(wrapper_real / "envs" / ".venvs" / "dev_workspace")
    assert ref is not None
    assert ref.layout_root is None
    assert ref.wrapper == wrapper_real


def _make_two_workspaces(tmp_path: Path) -> dict[str, Path]:
    layout_root = tmp_path / "L"
    a = _make_workspace(layout_root, "wsA")
    b = _make_workspace(layout_root, "wsB")
    return {
        "layout_root": layout_root,
        "a_wrapper": a["wrapper"].resolve(),
        "a_source": a["source"].resolve(),
        "b_wrapper": b["wrapper"].resolve(),
        "b_source": b["source"].resolve(),
    }


def _prefix_a(parts: dict[str, Path]) -> Path:
    return parts["a_wrapper"] / "envs" / ".venvs" / "dev_workspace"


def test_other_workspace_source_dir_refused_naming_both(tmp_path: Path) -> None:
    """Serving another workspace's source dir refuses and names both."""
    parts = _make_two_workspaces(tmp_path)
    with pytest.raises(DeclarationRefused) as exc_info:
        refuse_other_workspace(parts["b_source"], _prefix_a(parts))
    assert exc_info.value.case == "other-workspace"
    assert "wsA" in exc_info.value.message and "wsB" in exc_info.value.message


def test_directory_above_workspaces_refused(tmp_path: Path) -> None:
    """Ancestors containing another workspace's source refuse."""
    parts = _make_two_workspaces(tmp_path)
    for directory in (
        parts["layout_root"].resolve(),
        parts["layout_root"].resolve() / "finecode",
        tmp_path.resolve(),
    ):
        with pytest.raises(DeclarationRefused) as exc_info:
            refuse_other_workspace(directory, _prefix_a(parts))
        assert exc_info.value.case == "other-workspace"
        assert "wsA" in exc_info.value.message
        assert "wsB" in exc_info.value.message


def test_own_workspace_directories_allowed(tmp_path: Path) -> None:
    """The interpreter's own wrapper, source and subdirs stay servable."""
    parts = _make_two_workspaces(tmp_path)
    prefix = _prefix_a(parts)
    assert refuse_other_workspace(parts["a_source"], prefix) is None
    assert refuse_other_workspace(parts["a_source"] / "proj", prefix) is None
    assert refuse_other_workspace(parts["a_wrapper"], prefix) is None


def test_directory_in_no_workspace_and_containing_none_allowed(
    tmp_path: Path,
) -> None:
    """Unrelated directories and the shared tree link target stay servable."""
    parts = _make_two_workspaces(tmp_path)
    prefix = _prefix_a(parts)
    unrelated = tmp_path / "x"
    unrelated.mkdir()
    assert refuse_other_workspace(unrelated, prefix) is None
    shared_issues = parts["layout_root"].resolve() / ".shared" / "issues"
    shared_issues.mkdir(parents=True)
    assert refuse_other_workspace(shared_issues, prefix) is None


def test_unmanaged_interpreter_allows_managed_directory(tmp_path: Path) -> None:
    """Without a managed interpreter every directory stays servable."""
    parts = _make_two_workspaces(tmp_path)
    assert refuse_other_workspace(parts["b_source"], Path("/usr")) is None


def test_RT1_wrapper_and_envs_of_b_refuse_with_other_workspace_not_layout_family(
    tmp_path: Path,
) -> None:
    """A sibling wrapper or its envs refuse as other-workspace (RT1)."""
    parts = _make_two_workspaces(tmp_path)
    prefix = _prefix_a(parts)
    for directory in (parts["b_wrapper"], parts["b_wrapper"] / "envs"):
        with pytest.raises(DeclarationRefused) as exc_info:
            refuse_other_workspace(directory, prefix)
        assert exc_info.value.case == "other-workspace"
        assert "wsA" in exc_info.value.message
        assert "wsB" in exc_info.value.message


def test_managed_layout_outside_l_finecode_below_directory_not_refused(
    tmp_path: Path,
) -> None:
    """A non-<L> layout below the served directory does not refuse."""
    parts = _make_two_workspaces(tmp_path)
    outside = tmp_path / "standalone" / "ws"
    source = outside / "source"
    (source / ".git" / "finecode").mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)
    source.mkdir(parents=True, exist_ok=True)
    (source / ".git").mkdir(parents=True, exist_ok=True)
    outside_real = outside.resolve()
    _write_text(
        outside / "finecode-layout.toml",
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{outside_real.as_posix()}"\n',
    )
    _write_text(
        source / ".git" / "finecode" / "managed-workspace.toml",
        'format_version = 1\nlayout_file = "../finecode-layout.toml"\n',
    )
    assert refuse_other_workspace(outside_real.parent, _prefix_a(parts)) is None


def test_refusal_precedes_existing_layout_family_for_other_workspace_paths(
    tmp_path: Path,
) -> None:
    """A broken sibling declaration still reports other-workspace first."""
    parts = _make_two_workspaces(tmp_path)
    flag = parts["b_source"] / ".git" / "finecode" / "managed-workspace.toml"
    flag.unlink()
    with pytest.raises(DeclarationRefused) as exc_info:
        refuse_other_workspace(parts["b_source"], _prefix_a(parts))
    assert exc_info.value.case == "other-workspace"
    assert "wsA" in exc_info.value.message and "wsB" in exc_info.value.message


def test_marker_present_refuses_naming_workspace_and_removal_id(
    tmp_path: Path,
) -> None:
    """A present removal marker refuses the WM start, naming both."""
    parts = _make_two_workspaces(tmp_path)
    marker = parts["a_wrapper"] / "removal-in-progress.json"
    _write_text(
        marker,
        '{"format_version": 1, "removal_id": "rm-1"}',
    )
    with pytest.raises(DeclarationRefused) as exc_info:
        refuse_wm_start_if_removing(_prefix_a(parts))
    assert exc_info.value.case == "removal-in-progress"
    assert "wsA" in exc_info.value.message
    assert "rm-1" in exc_info.value.message


def test_unparseable_or_unknown_format_marker_refuses(tmp_path: Path) -> None:
    """An unreadable marker fails closed: the WM start refuses."""
    parts = _make_two_workspaces(tmp_path)
    marker = parts["a_wrapper"] / "removal-in-progress.json"
    for body in (
        "not json",
        '{"format_version": 2, "removal_id": "rm-2"}',
        '{"removal_id": "rm-3"}',
    ):
        _write_text(marker, body)
        with pytest.raises(DeclarationRefused) as exc_info:
            refuse_wm_start_if_removing(_prefix_a(parts))
        assert exc_info.value.case == "removal-in-progress"
    marker.unlink()
    marker.mkdir()
    with pytest.raises(DeclarationRefused):
        refuse_wm_start_if_removing(_prefix_a(parts))


def test_marker_absent_or_unmanaged_interpreter_returns(tmp_path: Path) -> None:
    """No marker, or no managed workspace, lets the WM start proceed."""
    parts = _make_two_workspaces(tmp_path)
    assert refuse_wm_start_if_removing(_prefix_a(parts)) is None
    marker = parts["a_wrapper"] / "removal-in-progress.json"
    _write_text(marker, '{"format_version": 1, "removal_id": "rm-1"}')
    assert refuse_wm_start_if_removing(Path("/usr")) is None


def test_check_creates_nothing(tmp_path: Path) -> None:
    """The marker check reads only: the tree is unchanged afterwards."""
    parts = _make_two_workspaces(tmp_path)
    before = sorted(p.as_posix() for p in parts["a_wrapper"].rglob("*"))
    assert refuse_wm_start_if_removing(_prefix_a(parts)) is None
    after = sorted(p.as_posix() for p in parts["a_wrapper"].rglob("*"))
    assert after == before


def test_new_cases_are_in_refusal_case_literal_and_docs_table() -> None:
    """Both new refusal cases are declared and documented."""
    cases = typing.get_args(env_layout.RefusalCase)
    assert "other-workspace" in cases
    assert "removal-in-progress" in cases
    table = (
        Path(env_layout.__file__).parents[3]
        / "docs"
        / "guides"
        / "developing-finecode.md"
    ).read_text(encoding="utf-8")
    assert "`other-workspace`" in table
    assert "`removal-in-progress`" in table
