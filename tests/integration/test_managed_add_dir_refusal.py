"""WM entry refuses broken and foreign managed declarations (P3.5).

`workspace/addDir` answers with an error whose message carries the refusal
case, and the directory is never tracked. Each S3 breakage gets its own
case; S4 names both paths.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.integration.conftest import (
    InProcClient,  # noqa: F401 (re-export for the wm_client fixture)
)
from tests.managed_fixtures import (
    make_envs_out_of_bounds,
    make_flag_only,
    make_layout_only,
    make_malformed_layout,
    make_managed_tree,
    make_mismatch,
    make_seen_at_other_path,
)


async def _add_dir_case(wm_client: InProcClient, dir_path: Path) -> str:
    with pytest.raises(RuntimeError) as exc_info:
        await wm_client.request("workspace/addDir", {"dirPath": str(dir_path)})
    assert wm_client.ws_context.ws_dirs_paths == []
    return str(exc_info.value)


async def test_add_dir_refuses_flag_without_layout(
    wm_client: InProcClient, tmp_path: Path
) -> None:
    """A managed flag with no layout file refuses as flag-without-layout."""
    message = await _add_dir_case(wm_client, make_flag_only(tmp_path))
    assert "flag-without-layout" in message


async def test_add_dir_refuses_layout_without_flag(
    wm_client: InProcClient, tmp_path: Path
) -> None:
    """A layout file with no managed flag refuses as layout-without-flag."""
    _, source = make_layout_only(tmp_path)
    message = await _add_dir_case(wm_client, source)
    assert "layout-without-flag" in message


async def test_add_dir_refuses_mismatch(
    wm_client: InProcClient, tmp_path: Path
) -> None:
    """A flag pointing at another layout file refuses as declaration-mismatch."""
    message = await _add_dir_case(wm_client, make_mismatch(tmp_path))
    assert "declaration-mismatch" in message


async def test_add_dir_refuses_malformed_layout(
    wm_client: InProcClient, tmp_path: Path
) -> None:
    """An unknown layout key refuses as layout-malformed (closed format)."""
    message = await _add_dir_case(wm_client, make_malformed_layout(tmp_path))
    assert "layout-malformed" in message


async def test_add_dir_refuses_envs_out_of_bounds(
    wm_client: InProcClient, tmp_path: Path
) -> None:
    """An envs root inside the source root refuses as envs-root-out-of-bounds."""
    message = await _add_dir_case(wm_client, make_envs_out_of_bounds(tmp_path))
    assert "envs-root-out-of-bounds" in message


async def test_add_dir_refuses_git_not_directory(
    wm_client: InProcClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source root without a .git directory refuses as git-not-directory."""
    tree = make_managed_tree(tmp_path)
    real_is_dir = Path.is_dir

    def _fake_is_dir(self: Path) -> bool:
        if self == tree.source / ".git":
            return False
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", _fake_is_dir)
    message = await _add_dir_case(wm_client, tree.source)
    assert "git-not-directory" in message
    assert str(tree.source / ".git") in message


async def test_add_dir_refuses_seen_at_other_path(
    wm_client: InProcClient, tmp_path: Path
) -> None:
    """A valid declaration seen at another path refuses naming both paths."""
    source = make_seen_at_other_path(tmp_path)
    message = await _add_dir_case(wm_client, source)
    assert "seen-at-other-path" in message
    assert "/elsewhere/wrapper" in message


async def test_add_dir_accepts_valid_managed_declaration(
    wm_client: InProcClient, tmp_path: Path
) -> None:
    """A valid S1 declaration adds the directory like any other workspace."""
    from tests.managed_fixtures import write_minimal_pyproject

    tree = make_managed_tree(tmp_path)
    write_minimal_pyproject(tree.source)
    result = await wm_client.request(
        "workspace/addDir", {"dirPath": str(tree.source), "startRunners": False}
    )
    assert tree.source in wm_client.ws_context.ws_dirs_paths
    assert isinstance(result, dict)
