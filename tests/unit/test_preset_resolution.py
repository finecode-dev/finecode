import pathlib
from typing import Any

import pytest

from finecode.wm_server import context, domain
from finecode.wm_server.config import config_models
from finecode.wm_server.runner import preset_resolution
from finecode.wm_server.runner.runner_client import BaseRunnerRequestException


class _FakeClient:
    async def send_request(
        self,
        method: str,
        params: object,
        timeout: float | None = None,
        await_reply_after_cancel: object = None,
    ) -> dict:
        _ = await_reply_after_cancel
        raise BaseRunnerRequestException("cannot find package 'fine_lint_fix'")


class _FakeRunner:
    def __init__(self) -> None:
        self.client = _FakeClient()


def _gated_preset() -> preset_resolution.PresetToProcess:
    return preset_resolution.PresetToProcess(
        source="fine_lint_fix",
        project_def_path=pathlib.Path("/ws/project/pyproject.toml"),
        gated_by_extra="lint_fix",
        gated_by_package="finecode_dev_common_preset",
    )


async def test_gated_missing_clone_error_names_selection_file() -> None:
    """A selected extra whose repository is absent produces an error that names
    the selection file and the extra, not a bare resolution failure."""
    ws_context = context.WorkspaceContext(ws_dirs_paths=[])

    with pytest.raises(config_models.PresetPackageNotInstalledError) as exc:
        await preset_resolution.get_preset_project_path(
            _gated_preset(),
            pathlib.Path("/ws/project/pyproject.toml"),
            _FakeRunner(),
            ws_context,
        )

    message = str(exc.value)
    assert "finecode-workspace-user.toml" in message
    assert "lint_fix" in message
    assert "Clone it" in message


async def test_gated_clone_present_but_not_installed(tmp_path: pathlib.Path) -> None:
    """When the clone is a discovered workspace project, the remediation is to
    re-run prepare-envs rather than to clone the repository."""
    ws_context = context.WorkspaceContext(ws_dirs_paths=[])
    project = domain.Project(
        name="fine_lint_fix",
        dir_path=tmp_path,
        def_path=tmp_path / "pyproject.toml",
        status=domain.ProjectStatus.CONFIG_VALID,
    )
    ws_context.ws_projects[tmp_path] = project

    with pytest.raises(config_models.PresetPackageNotInstalledError) as exc:
        await preset_resolution.get_preset_project_path(
            _gated_preset(),
            pathlib.Path("/ws/project/pyproject.toml"),
            _FakeRunner(),
            ws_context,
        )

    assert "prepare-envs" in str(exc.value)


async def test_non_gated_preset_keeps_legacy_message() -> None:
    """An ordinary tracked preset keeps the existing remediation text."""
    ws_context = context.WorkspaceContext(ws_dirs_paths=[])
    preset = preset_resolution.PresetToProcess(
        source="fine_lint_fix",
        project_def_path=pathlib.Path("/ws/project/pyproject.toml"),
        declared_by="finecode_dev_common_preset",
    )

    with pytest.raises(config_models.PresetPackageNotInstalledError) as exc:
        await preset_resolution.get_preset_project_path(
            preset,
            pathlib.Path("/ws/project/pyproject.toml"),
            _FakeRunner(),
            ws_context,
        )

    assert (
        "Add 'fine_lint_fix' to the pip dependencies of 'finecode_dev_common_preset'"
        in str(exc.value)
    )


def _write_preset(root: pathlib.Path, name: str, extends: list[str]) -> None:
    preset_dir = root / name
    preset_dir.mkdir()
    presets = ", ".join(f'{{ source = "{source}" }}' for source in extends)
    _ = (preset_dir / "preset.toml").write_text(
        f"[tool.finecode]\npresets = [{presets}]\n"
        f'[tool.finecode.action.{name}_action]\nsource = "{name}.Action"\n'
    )


async def test_preset_declared_by_several_parents_is_processed_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preset reached through several parents is resolved, read and merged once
    per project, whatever order the worklist yields its entries in."""
    parents = [f"parent_{index}" for index in range(30)]
    for parent in parents:
        _write_preset(tmp_path, parent, extends=["shared"])
    _write_preset(tmp_path, "shared", extends=[])

    resolved: list[str] = []

    async def fake_resolve_package_path(
        runner: object, package_name: str
    ) -> dict[str, str]:
        _ = runner
        resolved.append(package_name)
        return {"packagePath": str(tmp_path / package_name)}

    read: list[str] = []
    real_read_preset_config = preset_resolution.read_configs.read_preset_config

    def counting_read_preset_config(
        config_path: pathlib.Path,
        preset_id: str,
        selected_extras: tuple[str, ...] = (),
    ) -> tuple[dict[str, Any], config_models.PresetDefinition]:
        read.append(preset_id)
        return real_read_preset_config(config_path, preset_id, selected_extras)

    monkeypatch.setattr(
        preset_resolution.runner_client,
        "resolve_package_path",
        fake_resolve_package_path,
    )
    monkeypatch.setattr(
        preset_resolution.read_configs,
        "read_preset_config",
        counting_read_preset_config,
    )

    config = await preset_resolution.collect_config_from_py_presets(
        presets_sources=parents,
        def_path=tmp_path / "project" / "pyproject.toml",
        runner=_FakeRunner(),
        ws_context=context.WorkspaceContext(ws_dirs_paths=[]),
        selected_extras_by_package={},
    )

    assert read.count("shared") == 1
    assert resolved.count("shared") == 1
    assert sorted(read) == sorted([*parents, "shared"])
    assert config is not None
    assert "shared_action" in config["tool"]["finecode"]["action"]
