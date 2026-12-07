"""Wrapper-internal paths are never served as projects (R7.2, D12.G2, D12.G6).

`<ws>/home`, `<ws>/cache/...` and `<ws>/envs` live under the layout file but
hold no managed flag, so every entry that resolves a project directory must
refuse them with `layout-without-flag` instead of serving the workspace's
own internals as if they were a project.
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import subprocess
import sys

import pytest
from finecode_extension_api.interfaces.imanagedenvlayout import (
    LayoutDeclarationRefusedError,
)
from finecode_extension_runner.impls.managed_env_layout import ManagedEnvLayout

from finecode.wm_server import context
from finecode.wm_server._api_handlers import _workspace
from finecode_common import env_layout
from tests.managed_fixtures import ManagedTree, make_managed_tree

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="managed layouts are Linux-only"
)

_FC_ENV = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "fc-env"


def _internal_paths(tree: ManagedTree) -> list[pathlib.Path]:
    cache_entry = tree.wrapper / "cache" / "x"
    cache_entry.mkdir(parents=True, exist_ok=True)
    (tree.wrapper / "envs").mkdir(parents=True, exist_ok=True)
    return [tree.wrapper / "home", cache_entry, tree.wrapper / "envs"]


def test_wrapper_internal_paths_refused_layout_without_flag(
    tmp_path: pathlib.Path,
) -> None:
    """The layout reader refuses wrapper internals at every entry's check.

    Without this, a client could add the workspace home as a project
    directory and the WM would serve its own internals back to itself.
    """
    tree = make_managed_tree(tmp_path)
    for path in _internal_paths(tree):
        with pytest.raises(env_layout.DeclarationRefused) as exc_info:
            _ = env_layout.find_layout(path)
        assert exc_info.value.case == "layout-without-flag"


def test_cli_refuses_wrapper_internal_paths(tmp_path: pathlib.Path) -> None:
    """CLI commands started inside wrapper internals exit 1 naming the case.

    The gate runs before any subcommand body, so a stray invocation from
    the workspace home can neither read nor write managed state.
    """
    tree = make_managed_tree(tmp_path)
    for path in _internal_paths(tree):
        completed = subprocess.run(
            [sys.executable, "-m", "finecode", "version"],
            cwd=path,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert completed.returncode == 1, (
            f"{path}: {completed.stdout}{completed.stderr}"
        )
        assert "layout-without-flag" in completed.stderr


def test_cli_cwd_inside_home_exits_1(tmp_path: pathlib.Path) -> None:
    """A CLI command whose working directory is the workspace home exits 1.

    The home directory is assistant runtime state, not a servable checkout;
    running a command from inside it must stop at the gate with no side
    effects on the workspace.
    """
    tree = make_managed_tree(tmp_path)
    home = tree.wrapper / "home"
    before = set(tree.wrapper.rglob("*"))
    completed = subprocess.run(
        [sys.executable, "-m", "finecode", "version"],
        cwd=home,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert completed.returncode == 1
    assert "layout-without-flag" in completed.stderr
    assert set(tree.wrapper.rglob("*")) == before


def test_fc_env_layout_refuses_internal_paths(tmp_path: pathlib.Path) -> None:
    """`fc-env layout` reports the refusal instead of resolving internals."""
    tree = make_managed_tree(tmp_path)
    for path in _internal_paths(tree):
        completed = subprocess.run(
            [str(_FC_ENV), "layout", "wrapper"],
            cwd=path,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert completed.returncode == 1, f"{path}: {completed.stdout}"
        assert "layout-without-flag" in completed.stderr


def test_managed_env_layout_service_refuses_internal_paths(
    tmp_path: pathlib.Path,
) -> None:
    """The ER layout service surfaces the refusal instead of answering."""
    tree = make_managed_tree(tmp_path)
    service = ManagedEnvLayout()
    for path in _internal_paths(tree):
        with pytest.raises(LayoutDeclarationRefusedError) as exc_info:
            _ = service.is_managed(path)
        assert exc_info.value.case == "layout-without-flag"


def test_workspace_add_dir_refuses_internal_paths(tmp_path: pathlib.Path) -> None:
    """`workspace/addDir` never tracks a wrapper-internal directory.

    The check runs before the directory is tracked, so no runner ever
    starts from the workspace's own home, cache or envs.
    """
    tree = make_managed_tree(tmp_path)
    for path in _internal_paths(tree):
        ws_context = context.WorkspaceContext([])
        with pytest.raises(ValueError) as exc_info:
            _ = asyncio.run(
                _workspace._handle_add_dir(
                    {"dirPath": str(path), "startRunners": False}, ws_context
                )
            )
        assert "layout-without-flag" in str(exc_info.value)
        assert ws_context.ws_dirs_paths == []


def test_lsp_folder_classification_keeps_internal_paths_out(
    tmp_path: pathlib.Path,
) -> None:
    """Internal paths are not misclassified as another workspace's folders.

    The folder classifier must not route them to a sibling workspace, and
    the directory gate the WM applies to every folder (including LSP ones)
    refuses them, so they can never be served as a project.
    """
    tree = make_managed_tree(tmp_path)
    for path in _internal_paths(tree):
        assert env_layout.refuse_other_workspace(path, pathlib.Path(sys.prefix)) is None
        with pytest.raises(env_layout.DeclarationRefused) as exc_info:
            _ = env_layout.find_layout(path)
        assert exc_info.value.case == "layout-without-flag"


def test_tmp_project_served_unmanaged() -> None:
    """A project created in TMPDIR reads as unmanaged and keeps the WM env.

    The temporary root is outside every layout, so scratch projects there
    start runners exactly as before (no wrapper flag, inherited env).
    """
    tmp_root = pathlib.Path(os.environ["TMPDIR"])
    probe = tmp_root / "probe-project"
    probe.mkdir(parents=True, exist_ok=True)
    assert env_layout.find_layout(probe) is None
    assert env_layout.find_layout(tmp_root) is None
