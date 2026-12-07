"""Managed addresses and the in-source refusal (P3.6, AC 2, AC 3, P-2).

In a valid managed fixture environments resolve outside the source root,
and a stray in-source `.venvs` refuses loudly: starting a runner raises
`in-source-environments` instead of deleting or recreating anything.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from finecode_common.env_layout import DeclarationRefused, env_address

from finecode.wm_server import context, domain
from finecode.wm_server import testing as wm_testing
from finecode.wm_server.runner import runner_manager
from tests.managed_fixtures import make_managed_tree, write_minimal_pyproject


def _find_in_source(root: Path) -> list[Path]:
    return [p for p in root.rglob(".venvs") if ".uv-cache" not in p.parts]


def test_managed_env_lives_outside_source(tmp_path: Path) -> None:
    """Managed envs resolve under the envs root; the source holds no .venvs."""
    tree = make_managed_tree(tmp_path)
    project = tree.source / "proj"
    project.mkdir(parents=True)
    _ = write_minimal_pyproject(project)

    address = env_address(project, "dev_workspace")

    assert address == tree.envs_root / "proj" / ".venvs" / "dev_workspace"
    assert _find_in_source(tree.source) == []


async def test_in_source_venvs_refuses_runner_start(tmp_path: Path) -> None:
    """An in-source .venvs refuses the runner start and removes nothing (P-2)."""
    tree = make_managed_tree(tmp_path)
    _ = write_minimal_pyproject(tree.source)
    in_source = tree.source / ".venvs"
    in_source.mkdir()
    sentinel = in_source / "sentinel.txt"
    _ = sentinel.write_text("do not delete", encoding="utf-8")

    runner = wm_testing.make_initializing_runner(
        working_dir_path=tree.source, env_name="dev_workspace"
    )
    runner.client = runner_manager._make_runner_client(runner)
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tree.source])
    ws_context.ws_projects[tree.source] = domain.Project(
        name="t",
        dir_path=tree.source,
        def_path=tree.source / "pyproject.toml",
        status=domain.ProjectStatus.CONFIG_VALID,
    )

    with pytest.raises(DeclarationRefused) as exc_info:
        await runner_manager._start_extension_runner_process(runner, ws_context)

    assert exc_info.value.case == "in-source-environments"
    assert str(in_source) in exc_info.value.message
    # P-2: no rmtree ran and no env dir was created.
    assert sentinel.read_text(encoding="utf-8") == "do not delete"
    assert not (tree.envs_root / ".venvs" / "dev_workspace").exists()
