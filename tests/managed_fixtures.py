"""Shared builders for managed-layout fixtures (issue #1000).

Every builder works under ``tmp_path`` with real ``.git`` directories.
``make_managed_tree`` builds the valid S1 declaration; the ``make_*``
variants build one S3 breakage or the S4 foreign-mount each, for the
refusal tables in P3.5/P3.6.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path


@dataclasses.dataclass
class ManagedTree:
    wrapper: Path
    source: Path
    envs_root: Path
    layout_file: Path
    flag_file: Path


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text, encoding="utf-8")


def write_layout(
    wrapper: Path,
    *,
    source_root: str = "source",
    envs_root: str = "envs",
    mounted_at: str | None = None,
) -> Path:
    wrapper.mkdir(parents=True, exist_ok=True)
    if mounted_at is None:
        mounted_at = wrapper.resolve().as_posix()
    layout_file = wrapper / "finecode-layout.toml"
    _write_text(
        layout_file,
        "format_version = 1\n"
        f'source_root = "{source_root}"\n'
        f'envs_root = "{envs_root}"\n'
        f'mounted_at = "{mounted_at}"\n',
    )
    return layout_file


def write_flag(source: Path, *, layout_file: str = "../finecode-layout.toml") -> Path:
    flag_file = source / ".git" / "finecode" / "managed-workspace.toml"
    _write_text(
        flag_file,
        f'format_version = 1\nlayout_file = "{layout_file}"\n',
    )
    return flag_file


def make_managed_tree(tmp_path: Path, *, name: str = "ws") -> ManagedTree:
    """Valid S1 declaration: ``tmp/L/finecode/<name>/{source,envs}``."""
    wrapper = tmp_path / "L" / "finecode" / name
    source = wrapper / "source"
    envs_root = wrapper / "envs"
    (source / ".git").mkdir(parents=True)
    layout_file = write_layout(wrapper)
    flag_file = write_flag(source)
    return ManagedTree(
        wrapper=wrapper,
        source=source,
        envs_root=envs_root,
        layout_file=layout_file,
        flag_file=flag_file,
    )


def write_minimal_pyproject(
    project_dir: Path, *, with_dev_workspace_group: bool = False
) -> Path:
    project_dir.mkdir(parents=True, exist_ok=True)
    group = (
        '\n[dependency-groups]\ndev_workspace = ["finecode"]\n'
        if with_dev_workspace_group
        else ""
    )
    pyproject = project_dir / "pyproject.toml"
    _write_text(
        pyproject,
        "[project]\n"
        'name = "test-project"\n'
        'version = "0.1.0"\n'
        "\n"
        "[tool.finecode]\n" + group,
    )
    return pyproject


def make_flag_only(tmp_path: Path) -> Path:
    """S3: managed flag with no layout file anywhere above."""
    source = tmp_path / "source"
    _ = write_flag(source)
    return source


def make_layout_only(tmp_path: Path) -> tuple[Path, Path]:
    """S3: layout file with no managed flag. Returns (wrapper, source)."""
    wrapper = tmp_path / "w"
    source = wrapper / "source"
    source.mkdir(parents=True)
    _ = write_layout(wrapper)
    return wrapper, source


def make_mismatch(tmp_path: Path) -> Path:
    """S3: flag points at a layout file that is not the one found."""
    tree = make_managed_tree(tmp_path)
    _ = write_flag(tree.source, layout_file="other.toml")
    return tree.source


def make_malformed_layout(tmp_path: Path) -> Path:
    """S3: layout file with an unknown key (closed format refuses)."""
    tree = make_managed_tree(tmp_path)
    _write_text(
        tree.layout_file,
        tree.layout_file.read_text(encoding="utf-8") + "extra_key = 1\n",
    )
    return tree.source


def make_envs_out_of_bounds(tmp_path: Path) -> Path:
    """S3: envs_root inside the source root."""
    wrapper = tmp_path / "L" / "finecode" / "ws"
    source = wrapper / "source"
    (source / ".git").mkdir(parents=True)
    _ = write_layout(wrapper, envs_root="source/envs")
    _ = write_flag(source)
    return source


def make_seen_at_other_path(tmp_path: Path) -> Path:
    """S4: declaration valid but the wrapper is mounted elsewhere."""
    tree = make_managed_tree(tmp_path)
    _ = write_layout(tree.wrapper, mounted_at="/elsewhere/wrapper")
    return tree.source
