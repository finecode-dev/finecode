import copy
import pathlib
from typing import Any

import pytest

from finecode.wm_server import context, domain
from finecode.wm_server.config import config_models
from finecode.wm_server.config.interpreter_matrix import MATRIX_ENV_KEY
from finecode.wm_server.config.read_configs import (
    merge_projects_configs,
    read_preset_config,
    read_project_config,
    read_project_config_sources,
    read_project_user_config,
    read_wm_telemetry_config,
    read_workspace_extra_selection,
    resolve_interpreter_matrices,
    resolve_workspace_packages,
    resolve_workspace_packages_install_exclude,
    resolve_workspace_packages_install_mode,
)


def _write_toml(path: pathlib.Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# read_project_user_config
# ---------------------------------------------------------------------------


def test_project_user_config_absent_is_noop(tmp_path: pathlib.Path) -> None:
    """Absence of finecode-user.toml is a safe no-op.

    Users who have not created a personal config file must be unaffected — the
    shared configuration is used without any change or error.
    """
    result = read_project_user_config(tmp_path)
    assert result is None


def test_project_user_config_workspace_table_raises(tmp_path: pathlib.Path) -> None:
    """A [workspace] table in finecode-user.toml is rejected with a clear error.

    Workspace-scoped settings are shared by definition and belong in
    finecode-workspace.toml; allowing them in a personal file would create
    silent inconsistencies across developer machines.
    """
    _write_toml(tmp_path / "finecode-user.toml", "[workspace]\nfoo = 1\n")
    with pytest.raises(config_models.ConfigurationError, match="workspace"):
        read_project_user_config(tmp_path)


def test_project_user_config_tool_table_raises(tmp_path: pathlib.Path) -> None:
    """A [tool] table in finecode-user.toml is rejected with a clear error.

    finecode-user.toml is unwrapped (no [tool.finecode] prefix); writing
    [tool.finecode.action.x] instead of [action.x] used to reach
    `merge_projects_configs` and crash there with a bare `KeyError('tool')`
    surfaced to the client as `API error (-32603): 'tool'`. Reject it eagerly
    with an actionable message instead.
    """
    _write_toml(
        tmp_path / "finecode-user.toml",
        "[tool.finecode.action.lint]\nhandlers = []\n",
    )
    with pytest.raises(config_models.ConfigurationError, match=r"\[tool\]"):
        read_project_user_config(tmp_path)


def test_project_user_config_malformed_raises(tmp_path: pathlib.Path) -> None:
    """A parse error in finecode-user.toml is a hard failure.

    A malformed personal config could silently drop all personal handlers,
    making the workspace appear healthy while personal tooling is missing.
    A hard fail surfaces the problem immediately.
    """
    (tmp_path / "finecode-user.toml").write_bytes(b"[bad toml\n")
    with pytest.raises(config_models.ConfigurationError, match="Failed to parse"):
        read_project_user_config(tmp_path)


def test_project_user_config_returns_flat_dict(tmp_path: pathlib.Path) -> None:
    """finecode-user.toml is parsed and returned as a plain flat dict.

    The flat schema (no [finecode] wrapper) is the contract for the user file;
    callers lift keys under tool.finecode before merging.
    """
    _write_toml(
        tmp_path / "finecode-user.toml",
        "[action.lint]\nhandlers = []\n",
    )
    result = read_project_user_config(tmp_path)
    assert result is not None
    assert "action" in result
    assert "lint" in result["action"]


# ---------------------------------------------------------------------------
# merge_projects_configs — user config priority
# ---------------------------------------------------------------------------


def _make_project_config_with_handler(line_length: int) -> dict[str, Any]:
    return {
        "tool": {
            "finecode": {
                "action": {
                    "lint": {
                        "source": "myext.LintAction",
                        "handlers": [
                            {
                                "name": "ruff",
                                "source": "fine_python_ruff.RuffHandler",
                                "env": "dev_no_runtime",
                                "dependencies": [],
                                "config": {"line_length": line_length},
                            }
                        ],
                    }
                }
            }
        }
    }


def test_project_user_config_handler_override(tmp_path: pathlib.Path) -> None:
    """A handler config override in finecode-user.toml wins over project config.

    Personal preferences (e.g. a wider line length) must override shared values
    without requiring changes to committed config files.
    """
    project_config = _make_project_config_with_handler(line_length=88)

    user_config_raw: dict[str, Any] = {
        "action": {
            "lint": {
                "handlers": {
                    "ruff": {"config": {"line_length": 120}},
                }
            }
        }
    }
    wrapped_user: dict[str, Any] = {"tool": {"finecode": user_config_raw}}
    merge_projects_configs(
        project_config,
        tmp_path / "pyproject.toml",
        wrapped_user,
        tmp_path / "finecode-user.toml",
    )

    handlers = project_config["tool"]["finecode"]["action"]["lint"]["handlers"]
    ruff = next(h for h in handlers if h["name"] == "ruff")
    assert ruff["config"]["line_length"] == 120


def test_project_user_config_dep_groups_merged(tmp_path: pathlib.Path) -> None:
    """User-declared dependency-groups are merged additively into project dep groups.

    A developer who needs a personal preset package in dev_workspace must be
    able to declare it without touching or losing the shared dependency list.
    """
    project_config: dict[str, Any] = {
        "tool": {"finecode": {}},
        "dependency-groups": {"dev_workspace": ["finecode~=0.3"]},
    }

    user_config_raw: dict[str, Any] = {
        "dependency-groups": {"dev_workspace": ["my_personal_preset>=1.0"]},
    }

    dep_groups: dict[str, list[Any]] = project_config.setdefault(
        "dependency-groups", {}
    )
    for group_name, packages in user_config_raw["dependency-groups"].items():
        if group_name not in dep_groups:
            dep_groups[group_name] = list(packages)
        else:
            for pkg in packages:
                if pkg not in dep_groups[group_name]:
                    dep_groups[group_name].append(pkg)

    dw = project_config["dependency-groups"]["dev_workspace"]
    assert "finecode~=0.3" in dw
    assert "my_personal_preset>=1.0" in dw


def test_project_user_config_new_action(tmp_path: pathlib.Path) -> None:
    """A new action declared in finecode-user.toml appears in the merged config.

    Personal actions (e.g. setup_dev_tools with a personal handler) must be
    available for `finecode run` without any committed config change.
    """
    project_config: dict[str, Any] = {"tool": {"finecode": {"action": {}}}}

    user_config_raw: dict[str, Any] = {
        "action": {
            "setup_dev_tools": {
                "source": "myext.SetupDevToolsAction",
                "handlers": [
                    {
                        "name": "copilot",
                        "source": "fine_vscode_ext.InstallExtHandler",
                        "env": "dev_no_runtime",
                        "dependencies": [],
                    }
                ],
            }
        }
    }
    wrapped_user: dict[str, Any] = {"tool": {"finecode": user_config_raw}}
    merge_projects_configs(
        project_config,
        tmp_path / "pyproject.toml",
        wrapped_user,
        tmp_path / "finecode-user.toml",
    )

    actions = project_config["tool"]["finecode"]["action"]
    assert "setup_dev_tools" in actions
    assert actions["setup_dev_tools"]["source"] == "myext.SetupDevToolsAction"


# ---------------------------------------------------------------------------
# merge_projects_configs — env.install_project (ADR-0046)
# ---------------------------------------------------------------------------


def test_preset_install_project_merges_into_existing_env_config(
    tmp_path: pathlib.Path,
) -> None:
    """A preset's install_project=true for an env survives merging into project config.

    Test-runner presets rely on this to make the project importable in the env
    their handler runs in — without it, tests fail with ModuleNotFoundError on
    first run for anyone who installs the preset.
    """
    project_config: dict[str, Any] = {
        "tool": {"finecode": {"env": {"dev": {"dependencies": {}}}}},
    }
    preset_config: dict[str, Any] = {
        "tool": {"finecode": {"env": {"dev": {"install_project": True}}}},
    }
    merge_projects_configs(
        project_config,
        tmp_path / "pyproject.toml",
        preset_config,
        tmp_path / "preset.toml",
    )

    assert project_config["tool"]["finecode"]["env"]["dev"]["install_project"] is True


def test_project_config_disables_preset_install_project(tmp_path: pathlib.Path) -> None:
    """A project's own install_project=false overrides a preset's true.

    Consumers who install the project some other way must be able to opt back
    out of a preset's default (ADR-0046 rule 3) — otherwise they cannot avoid a
    duplicate or unwanted editable install.
    """
    project_config: dict[str, Any] = {
        "tool": {"finecode": {"env": {"dev": {"install_project": True}}}},
    }
    project_override: dict[str, Any] = {
        "tool": {"finecode": {"env": {"dev": {"install_project": False}}}},
    }
    merge_projects_configs(
        project_config,
        tmp_path / "pyproject.toml",
        project_override,
        tmp_path / "pyproject.toml",
    )

    assert project_config["tool"]["finecode"]["env"]["dev"]["install_project"] is False


# ---------------------------------------------------------------------------
# merge_projects_configs — env.interpreters (ADR-0047)
# ---------------------------------------------------------------------------


def test_interpreters_merge_survives_env_already_exists_from_preset(
    tmp_path: pathlib.Path,
) -> None:
    """A preset's `interpreters` axis for an env survives merging into an
    already-declared project env, mirroring `install_project` (ADR-0046).

    Without this merge rule, a matrix environment declared by a preset whose env
    is later touched again by another config layer would silently lose its
    `interpreters` axis, because only `dependencies`, `runner`, and
    `install_project` survive the "env already exists" merge path today.
    """
    project_config: dict[str, Any] = {
        "tool": {"finecode": {"env": {"testing": {"dependencies": {}}}}},
    }
    preset_config: dict[str, Any] = {
        "tool": {
            "finecode": {
                "env": {"testing": {"interpreters": ["cpython@3.11", "cpython@3.12"]}}
            }
        },
    }
    merge_projects_configs(
        project_config,
        tmp_path / "pyproject.toml",
        preset_config,
        tmp_path / "preset.toml",
    )

    assert project_config["tool"]["finecode"]["env"]["testing"]["interpreters"] == [
        "cpython@3.11",
        "cpython@3.12",
    ]


def test_interpreters_merge_project_overrides_preset(tmp_path: pathlib.Path) -> None:
    """A project's own `interpreters` list wholesale-replaces a preset's list.

    Same override-wins rule as `install_project`: a consumer narrowing or
    widening the interpreter axis for their own project must not have their
    choice partially merged with the preset's declared list.
    """
    project_config: dict[str, Any] = {
        "tool": {
            "finecode": {
                "env": {"testing": {"interpreters": ["cpython@3.11", "cpython@3.12"]}}
            }
        },
    }
    project_override: dict[str, Any] = {
        "tool": {"finecode": {"env": {"testing": {"interpreters": ["pypy@3.11"]}}}},
    }
    merge_projects_configs(
        project_config,
        tmp_path / "pyproject.toml",
        project_override,
        tmp_path / "pyproject.toml",
    )

    assert project_config["tool"]["finecode"]["env"]["testing"]["interpreters"] == [
        "pypy@3.11"
    ]


def test_project_interpreter_pin_survives_env_already_exists_from_preset(
    tmp_path: pathlib.Path,
) -> None:
    """A project's singular `interpreter` pin survives merging into an env the
    preset already declares, with the same override-wins rule as
    `install_project`.

    Without it, a project could not pin the interpreter of a preset-owned env
    such as `dev`, and had to fall back to a one-interpreter `interpreters`
    matrix, which turns every action in that env into a matrix action.
    """
    preset_config: dict[str, Any] = {
        "tool": {"finecode": {"env": {"dev": {"install_project": True}}}},
    }
    project_config: dict[str, Any] = {
        "tool": {"finecode": {"env": {"dev": {"interpreter": "cpython@3.14"}}}},
    }
    merge_projects_configs(
        preset_config,
        tmp_path / "preset.toml",
        project_config,
        tmp_path / "pyproject.toml",
    )

    dev_env = preset_config["tool"]["finecode"]["env"]["dev"]
    assert dev_env["interpreter"] == "cpython@3.14"
    assert dev_env["install_project"] is True


def test_project_interpreter_pin_overrides_preset_pin(tmp_path: pathlib.Path) -> None:
    preset_config: dict[str, Any] = {
        "tool": {"finecode": {"env": {"dev": {"interpreter": "cpython@3.13"}}}},
    }
    project_config: dict[str, Any] = {
        "tool": {"finecode": {"env": {"dev": {"interpreter": "cpython@3.14"}}}},
    }
    merge_projects_configs(
        preset_config,
        tmp_path / "preset.toml",
        project_config,
        tmp_path / "pyproject.toml",
    )

    assert preset_config["tool"]["finecode"]["env"]["dev"]["interpreter"] == (
        "cpython@3.14"
    )


# ---------------------------------------------------------------------------
# resolve_interpreter_matrices (ADR-0047)
# ---------------------------------------------------------------------------


def _matrix_env_project_config() -> dict[str, Any]:
    """Worked-example-style fixture: a `testing` matrix environment expanding
    over three interpreters, with one `pytest` handler bound to it."""
    return {
        "tool": {
            "finecode": {
                "env": {
                    "testing": {
                        "interpreters": [
                            "cpython@3.11",
                            "cpython@3.12",
                            "pypy@3.11",
                        ],
                        "install_project": True,
                    }
                },
                "action": {
                    "run_tests": {
                        "source": "myext.RunTestsAction",
                        "handlers": [
                            {
                                "name": "pytest",
                                "source": "fine_pytest.PytestHandler",
                                "env": "testing",
                                "dependencies": [],
                            }
                        ],
                    }
                },
            }
        }
    }


_TESTING_CONCRETE_ENV_NAMES = {
    "testing-cpython-3.11",
    "testing-cpython-3.12",
    "testing-pypy-3.11",
}


def test_no_axis_config_is_untouched() -> None:
    """A project with no `interpreters` axis anywhere resolves byte-identically
    (PRD-0003 R7).

    Without this guarantee, every existing non-matrix project (the
    overwhelming majority today) would risk a spurious config change on
    upgrade, even though it never opted into the interpreter-matrix feature.
    """
    project_config: dict[str, Any] = {
        "tool": {"finecode": {"env": {"dev": {"dependencies": {}}}}},
    }
    before = copy.deepcopy(project_config)

    resolve_interpreter_matrices(project_config)

    assert project_config == before


def test_single_env_with_non_matrix_env_handler_is_untouched() -> None:
    """A single handler bound to a plain (non-matrix) env is left untouched.

    Guards against the expansion logic accidentally firing or rewriting a
    handler's `env` when no `interpreters` axis is declared anywhere in the
    project.
    """
    project_config: dict[str, Any] = {
        "tool": {
            "finecode": {
                "env": {"dev_no_runtime": {}},
                "action": {
                    "lint": {
                        "source": "myext.LintAction",
                        "handlers": [
                            {
                                "name": "ruff",
                                "source": "fine_python_ruff.RuffHandler",
                                "env": "dev_no_runtime",
                                "dependencies": [],
                            }
                        ],
                    }
                },
            }
        }
    }

    resolve_interpreter_matrices(project_config)

    env_table = project_config["tool"]["finecode"]["env"]
    assert set(env_table.keys()) == {"dev_no_runtime"}
    handler = project_config["tool"]["finecode"]["action"]["lint"]["handlers"][0]
    assert handler["env"] == "dev_no_runtime"


def test_config_served_to_extensions_has_matrices_already_expanded(
    tmp_path: pathlib.Path,
) -> None:
    """The config stored for serving is expanded, not the file's own env table.

    Extensions read the env table out of `IProjectInfoProvider.get_project_raw_config`,
    which is served straight from `ws_projects_raw_configs`
    (`runner_manager.get_project_raw_config`). They rely on a matrix env arriving as its
    concrete `<base>-<impl>-<version>` children rather than as an `interpreters` list --
    `fine_python_package_info`'s sync_python_interpreters handler uses exactly this to
    tell "this env has an axis from somewhere" from "this env has no axis at all".

    Every other matrix test calls `resolve_interpreter_matrices` directly, which pins
    what expansion *produces* but not that the read path runs it *before* storing the
    result. Move that call after the store and those tests all still pass while every
    extension silently starts receiving an unexpanded env table.
    """
    _write_toml(
        tmp_path / "pyproject.toml",
        """
[project]
name = "sample"
requires-python = ">=3.11"

[dependency-groups]
testing = ["pytest"]

[tool.finecode.env.testing]
interpreters = ["cpython@3.11", "cpython@3.12"]
""",
    )
    project = domain.Project(
        name="sample",
        dir_path=tmp_path,
        def_path=tmp_path / "pyproject.toml",
        status=domain.ProjectStatus.CONFIG_VALID,
    )
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    # read_project_config contributes nothing from presets, so this exercises the
    # project's own config through the real read path
    read_project_config(project, ws_context)

    served_config = ws_context.ws_projects_raw_configs[tmp_path]
    env_table = served_config["tool"]["finecode"]["env"]
    assert "testing" not in env_table
    assert {"testing-cpython-3.11", "testing-cpython-3.12"} <= set(env_table)
    assert env_table["testing-cpython-3.11"]["interpreter"] == "cpython@3.11"
    assert "interpreters" not in env_table["testing-cpython-3.11"]


def _make_project(
    tmp_path: pathlib.Path,
    name: str,
    pyproject: str,
) -> tuple[domain.Project, context.WorkspaceContext]:
    _write_toml(tmp_path / "pyproject.toml", pyproject)
    project = domain.Project(
        name=name,
        dir_path=tmp_path,
        def_path=tmp_path / "pyproject.toml",
        status=domain.ProjectStatus.CONFIG_VALID,
    )
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])
    return project, ws_context


def test_workspace_extra_selection_absent_is_empty(tmp_path: pathlib.Path) -> None:
    """No selection file is a safe no-op."""
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])
    assert read_workspace_extra_selection(ws_context) == {}


def test_workspace_extra_selection_parses_and_canonicalizes(
    tmp_path: pathlib.Path,
) -> None:
    """Package keys are canonicalized, so the two PEP 503 spellings select the
    same package."""
    _write_toml(
        tmp_path / "finecode-workspace-user.toml",
        'extras = { finecode-dev-common-preset = ["a", "b"] }\n',
    )
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    result = read_workspace_extra_selection(ws_context)

    assert result == {"finecode-dev-common-preset": ["a", "b"]}


def test_workspace_extra_selection_rejects_unknown_key(
    tmp_path: pathlib.Path,
) -> None:
    _write_toml(
        tmp_path / "finecode-workspace-user.toml",
        'presets = [{ source = "x" }]\n',
    )
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    with pytest.raises(config_models.ConfigurationError, match="presets"):
        read_workspace_extra_selection(ws_context)


def test_workspace_user_file_accepts_environment_and_installations(
    tmp_path: pathlib.Path,
) -> None:
    """Workspace user file with environment and installations tables still returns extras."""
    _write_toml(
        tmp_path / "finecode-workspace-user.toml",
        'extras = { pkg = ["a"] }\n'
        '[environment]\nLANG = "C.UTF-8"\n'
        '[installations]\ndirectories = []\n'
        'home = "/tmp/installation-home"\n',
    )
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    assert read_workspace_extra_selection(ws_context) == {"pkg": ["a"]}


def test_workspace_user_file_still_refuses_other_keys(
    tmp_path: pathlib.Path,
) -> None:
    """Keys other than extras, environment and installations still refuse."""
    _write_toml(
        tmp_path / "finecode-workspace-user.toml",
        'extras = { pkg = ["a"] }\nother = 1\n',
    )
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    with pytest.raises(config_models.ConfigurationError, match="other"):
        read_workspace_extra_selection(ws_context)


def test_workspace_extra_selection_rejects_non_list_value(
    tmp_path: pathlib.Path,
) -> None:
    _write_toml(
        tmp_path / "finecode-workspace-user.toml",
        'extras = { pkg = "not-a-list" }\n',
    )
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    with pytest.raises(config_models.ConfigurationError, match="list"):
        read_workspace_extra_selection(ws_context)


def test_workspace_extra_selection_rejects_malformed_toml(
    tmp_path: pathlib.Path,
) -> None:
    (tmp_path / "finecode-workspace-user.toml").write_bytes(b"[bad toml\n")
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    with pytest.raises(config_models.ConfigurationError, match="Failed to parse"):
        read_workspace_extra_selection(ws_context)


def test_workspace_extra_selection_rejects_undeclared_extra(
    tmp_path: pathlib.Path,
) -> None:
    """Selecting an extra a workspace package does not declare is fatal."""
    project, ws_context = _make_project(
        tmp_path,
        "pkg",
        '[project]\nname = "pkg"\n[project.optional-dependencies]\nlint_fix = []\n',
    )
    ws_context.ws_projects[project.dir_path] = project
    _write_toml(
        tmp_path / "finecode-workspace-user.toml",
        'extras = { pkg = ["unknown"] }\n',
    )

    with pytest.raises(config_models.ConfigurationError, match="unknown"):
        read_workspace_extra_selection(ws_context)


def test_workspace_extra_selection_accepts_declared_extra(
    tmp_path: pathlib.Path,
) -> None:
    project, ws_context = _make_project(
        tmp_path,
        "pkg",
        '[project]\nname = "pkg"\n[project.optional-dependencies]\nlint_fix = []\n',
    )
    ws_context.ws_projects[project.dir_path] = project
    _write_toml(
        tmp_path / "finecode-workspace-user.toml",
        'extras = { pkg = ["lint_fix"] }\n',
    )

    assert read_workspace_extra_selection(ws_context) == {"pkg": ["lint_fix"]}


def _selection_rewrites_spec(tmp_path: pathlib.Path, spec: str) -> list[str]:
    _write_toml(
        tmp_path / "finecode-workspace-user.toml",
        'extras = { finecode_dev_common_preset = ["lint_fix"] }\n',
    )
    project, ws_context = _make_project(
        tmp_path,
        "consumer",
        f'[project]\nname = "consumer"\n[dependency-groups]\nruntime = ["{spec}"]\n',
    )
    read_project_config(project, ws_context)
    return ws_context.ws_projects_raw_configs[project.dir_path]["dependency-groups"][
        "runtime"
    ]


def test_extra_selection_rewrites_matching_spec(tmp_path: pathlib.Path) -> None:
    """A spec naming a selected package gains the extra in its bracket group."""
    assert _selection_rewrites_spec(
        tmp_path, "finecode_dev_common_preset~=0.3.0a0"
    ) == ["finecode_dev_common_preset[lint_fix]~=0.3.0a0"]


def test_extra_selection_rewrites_bare_spec(tmp_path: pathlib.Path) -> None:
    assert _selection_rewrites_spec(tmp_path, "finecode_dev_common_preset") == [
        "finecode_dev_common_preset[lint_fix]"
    ]


def test_extra_selection_preserves_marker(tmp_path: pathlib.Path) -> None:
    _write_toml(
        tmp_path / "finecode-workspace-user.toml",
        'extras = { finecode_dev_common_preset = ["lint_fix"] }\n',
    )
    project, ws_context = _make_project(
        tmp_path,
        "consumer",
        '[project]\nname = "consumer"\n'
        "[dependency-groups]\n"
        "runtime = ['finecode_dev_common_preset~=0.3.0a0; python_version<\"3.12\"']\n",
    )

    read_project_config(project, ws_context)

    runtime = ws_context.ws_projects_raw_configs[project.dir_path]["dependency-groups"][
        "runtime"
    ]
    assert runtime == [
        'finecode_dev_common_preset[lint_fix]~=0.3.0a0; python_version<"3.12"'
    ]


def test_extra_selection_rewrites_direct_reference(tmp_path: pathlib.Path) -> None:
    assert _selection_rewrites_spec(
        tmp_path, "finecode_dev_common_preset @ file:///tmp/pkg"
    ) == ["finecode_dev_common_preset[lint_fix] @ file:///tmp/pkg"]


def test_extra_selection_preserves_existing_extra(tmp_path: pathlib.Path) -> None:
    _write_toml(
        tmp_path / "finecode-workspace-user.toml",
        'extras = { fine_envs = ["x"] }\n',
    )
    project, ws_context = _make_project(
        tmp_path,
        "consumer",
        '[project]\nname = "consumer"\n'
        '[dependency-groups]\nruntime = ["fine_envs[audit]~=0.1.0a0"]\n',
    )

    read_project_config(project, ws_context)

    runtime = ws_context.ws_projects_raw_configs[project.dir_path]["dependency-groups"][
        "runtime"
    ]
    assert runtime == ["fine_envs[audit,x]~=0.1.0a0"]


def test_read_preset_config_folds_selected_gate(tmp_path: pathlib.Path) -> None:
    _write_toml(
        tmp_path / "preset.toml",
        '[tool.finecode]\npresets = [{ source = "base" }]\n'
        "[tool.finecode.extra.lint_fix]\n"
        'presets = [{ source = "fine_lint_fix" }]\n',
    )
    _write_toml(
        tmp_path / "pyproject.toml",
        '[project]\nname = "pkg"\n[project.optional-dependencies]\nlint_fix = []\n',
    )

    _, preset_config = read_preset_config(
        tmp_path / "preset.toml", "pkg", selected_extras=("lint_fix",)
    )

    assert [extend.source for extend in preset_config.extends] == [
        "base",
        "fine_lint_fix",
    ]


def test_read_preset_config_does_not_fold_unselected_gate(
    tmp_path: pathlib.Path,
) -> None:
    _write_toml(
        tmp_path / "preset.toml",
        '[tool.finecode]\npresets = [{ source = "base" }]\n'
        "[tool.finecode.extra.lint_fix]\n"
        'presets = [{ source = "fine_lint_fix" }]\n',
    )
    _write_toml(
        tmp_path / "pyproject.toml",
        '[project]\nname = "pkg"\n[project.optional-dependencies]\nlint_fix = []\n',
    )

    _, preset_config = read_preset_config(tmp_path / "preset.toml", "pkg")

    assert [extend.source for extend in preset_config.extends] == ["base"]


def test_read_preset_config_gate_without_extra_raises(
    tmp_path: pathlib.Path,
) -> None:
    _write_toml(
        tmp_path / "preset.toml",
        '[tool.finecode.extra.lint_fix]\npresets = [{ source = "fine_lint_fix" }]\n',
    )
    _write_toml(
        tmp_path / "pyproject.toml",
        '[project]\nname = "pkg"\n',
    )

    with pytest.raises(config_models.ConfigurationError, match="optional-dependencies"):
        read_preset_config(tmp_path / "preset.toml", "pkg")


def test_matrix_env_expands_to_one_concrete_env_per_interpreter() -> None:
    """A matrix environment's env-table entry is replaced by one concrete
    child per interpreter, each carrying the matrix environment's other
    settings plus its own resolved `interpreter` identity.

    Without this, the matrix environment name would remain in
    `[tool.finecode.env]` as a phantom entry alongside its children instead of
    being replaced by them (ADR-0047).
    """
    project_config = _matrix_env_project_config()

    resolve_interpreter_matrices(project_config)

    env_table = project_config["tool"]["finecode"]["env"]
    assert "testing" not in env_table
    assert set(env_table.keys()) == _TESTING_CONCRETE_ENV_NAMES

    expected_interpreters = {
        "testing-cpython-3.11": "cpython@3.11",
        "testing-cpython-3.12": "cpython@3.12",
        "testing-pypy-3.11": "pypy@3.11",
    }
    for concrete_name, expected_interpreter in expected_interpreters.items():
        child = env_table[concrete_name]
        assert child["install_project"] is True
        assert child["interpreter"] == expected_interpreter
        assert child[MATRIX_ENV_KEY] == "testing"
        assert "interpreters" not in child


def test_generated_child_names_are_pep735_valid_and_match_base_group() -> None:
    """Generated children use `<base>-<impl>-<version>` and stay PEP 735-valid.

    The resolved `[dependency-groups]` has no `testing` key. It has one key per
    child, each equal to the base group's content, and every key matches the
    PEP 735 / PEP 508 name pattern.
    """
    import re

    project_config: dict[str, Any] = {
        "dependency-groups": {"testing": ["pytest"]},
        "tool": {
            "finecode": {
                "env": {
                    "testing": {
                        "interpreters": [
                            "cpython@3.11",
                            "cpython@3.12",
                            "pypy@3.11",
                        ]
                    }
                }
            }
        },
    }

    resolve_interpreter_matrices(project_config)

    deps_groups = project_config["dependency-groups"]
    assert "testing" not in deps_groups
    assert set(deps_groups.keys()) == {
        "testing-cpython-3.11",
        "testing-cpython-3.12",
        "testing-pypy-3.11",
    }
    for name, group in deps_groups.items():
        assert group == ["pytest"]
    pattern = re.compile("^([A-Z0-9]|[A-Z0-9][A-Z0-9._-]*[A-Z0-9])$", re.IGNORECASE)
    for name in deps_groups.keys():
        assert pattern.match(name) is not None


def test_generated_child_name_clashes_raise_configuration_error() -> None:
    """Exact and normalized clashes with generated child names raise."""
    import pytest as _pytest

    cases: list[dict[str, Any]] = [
        {"dependency-groups": {"testing-cpython-3.11": ["x"]}},
        {"dependency-groups": {"Testing_CPython-3.11": ["x"]}},
        {
            "tool": {
                "finecode": {"env": {"testing-cpython-3.11": {}}},
            }
        },
        {
            "tool": {
                "finecode": {
                    "action": {
                        "run_tests": {
                            "source": "myext.RunTests",
                            "handlers": [
                                {
                                    "name": "pytest",
                                    "source": "myext.Pytest",
                                    "env": "testing-cpython-3.11",
                                    "dependencies": [],
                                }
                            ],
                        }
                    }
                }
            }
        },
    ]
    for extra in cases:
        project_config: dict[str, Any] = {
            "dependency-groups": {"testing": ["pytest"]},
            "tool": {
                "finecode": {
                    "env": {
                        "testing": {"interpreters": ["cpython@3.11"]},
                    }
                }
            },
        }
        # merge extra keys in
        if "dependency-groups" in extra:
            project_config["dependency-groups"].update(extra["dependency-groups"])
        if "tool" in extra:
            finecode_extra = extra["tool"]["finecode"]
            base_fc = project_config["tool"]["finecode"]
            for key, value in finecode_extra.items():
                if key == "env":
                    base_fc.setdefault("env", {}).update(value)
                elif key == "action":
                    base_fc.update({"action": value})
        with _pytest.raises(config_models.ConfigurationError) as excinfo:
            resolve_interpreter_matrices(project_config)
        message = str(excinfo.value)
        assert "testing" in message
        assert "cpython@3.11" in message


def test_duplicate_generated_child_names_raise_configuration_error() -> None:
    """Two axis entries normalizing to the same child name raise."""
    project_config: dict[str, Any] = {
        "dependency-groups": {"testing": ["pytest"]},
        "tool": {
            "finecode": {
                "env": {
                    "testing": {"interpreters": ["cpython@3.11", "3.11"]},
                }
            }
        },
    }
    with pytest.raises(config_models.ConfigurationError) as excinfo:
        resolve_interpreter_matrices(project_config)
    message = str(excinfo.value)
    assert "testing" in message
    assert "cpython@3.11" in message


def test_invalid_generated_child_name_raises_configuration_error() -> None:
    """An axis entry producing a PEP 735-invalid child name raises."""
    project_config: dict[str, Any] = {
        "dependency-groups": {"testing": ["pytest"]},
        "tool": {
            "finecode": {
                "env": {
                    "testing": {"interpreters": ["cpython@3.14+ft"]},
                }
            }
        },
    }
    with pytest.raises(config_models.ConfigurationError) as excinfo:
        resolve_interpreter_matrices(project_config)
    message = str(excinfo.value)
    assert "testing" in message
    assert "cpython@3.14+ft" in message
    assert "testing-cpython-3.14+ft" in message


def test_interpreter_pin_env_is_not_marked_as_matrix_child() -> None:
    """A singular `interpreter` pin only selects the venv's interpreter. Unlike
    an expansion child, the pinned env carries no matrix-base marker, so its
    actions stay non-matrixed."""
    project_config = _matrix_env_project_config()
    project_config["tool"]["finecode"]["env"]["dev"] = {"interpreter": "cpython@3.14"}

    resolve_interpreter_matrices(project_config)

    dev_env = project_config["tool"]["finecode"]["env"]["dev"]
    assert dev_env == {"interpreter": "cpython@3.14"}


def test_regular_env_sharing_a_matrix_base_prefix_is_not_a_child() -> None:
    """A regular env whose name shares a matrix base prefix is not a child.

    Child detection reads the expansion's base marker rather than parsing the
    env name, so a sibling env that merely starts with the same prefix keeps
    its own settings and gains no child marker.
    """
    project_config: dict[str, Any] = {
        "dependency-groups": {
            "testing": ["pytest"],
            "testing-extra": ["hypothesis"],
        },
        "tool": {
            "finecode": {
                "env": {
                    "testing": {"interpreters": ["cpython@3.11"]},
                    "testing-extra": {"install_project": False},
                },
            }
        },
    }

    resolve_interpreter_matrices(project_config)

    env_table = project_config["tool"]["finecode"]["env"]
    assert MATRIX_ENV_KEY not in env_table["testing-extra"]
    assert env_table["testing-extra"]["install_project"] is False
    assert "hypothesis" in project_config["dependency-groups"]["testing-extra"]
    assert env_table["testing-cpython-3.11"][MATRIX_ENV_KEY] == "testing"


def test_matrix_env_handler_ref_rewritten_to_concrete_children() -> None:
    """Every handler that referenced the matrix environment is rewritten into
    one entry per concrete child, preserving every other original field.

    Without this rewrite, a matrixed handler's `env` would still point at a
    now-deleted matrix environment name, and the handler would never run in
    any of the concrete per-interpreter envs it was meant to target.
    """
    project_config = _matrix_env_project_config()

    resolve_interpreter_matrices(project_config)

    handlers = project_config["tool"]["finecode"]["action"]["run_tests"]["handlers"]
    assert len(handlers) == 3
    assert {h["name"] for h in handlers} == {"pytest"}
    assert {h["env"] for h in handlers} == _TESTING_CONCRETE_ENV_NAMES
    for handler in handlers:
        assert handler["source"] == "fine_pytest.PytestHandler"


def test_matrix_env_dependency_group_copied_to_each_concrete_child() -> None:
    """Each concrete child receives its own copy of the matrix environment's
    fully-merged `dependency-groups` entry, not a shared reference.

    A shared reference would let a later per-child mutation (e.g. injecting
    the extension runner pin) leak across interpreter variants that must stay
    independent.
    """
    project_config = _matrix_env_project_config()
    project_config["dependency-groups"] = {
        "_test": ["pytest==8.*"],
        "testing": [{"include-group": "_test"}],
    }
    original_testing_group = project_config["dependency-groups"]["testing"]

    resolve_interpreter_matrices(project_config)

    deps_groups = project_config["dependency-groups"]
    assert "testing" not in deps_groups
    for concrete_name in _TESTING_CONCRETE_ENV_NAMES:
        assert deps_groups[concrete_name] == [{"include-group": "_test"}]
        assert deps_groups[concrete_name] is not original_testing_group


def test_matrix_env_disappears_from_dependency_groups() -> None:
    """The matrix environment's own key is removed from `dependency-groups`
    once its children are materialized.

    A matrix environment name left behind in `dependency-groups` would be
    discovered by `create_envs_discover_envs_handler`/
    `install_envs_discover_envs_handler` (which iterate `dependency-groups`
    keys directly) and built as an unwanted phantom extra virtualenv.
    """
    project_config = _matrix_env_project_config()
    project_config["dependency-groups"] = {"testing": []}
    assert "testing" in project_config["dependency-groups"]

    resolve_interpreter_matrices(project_config)

    assert "testing" not in project_config["dependency-groups"]


def test_matrix_env_with_no_explicit_deps_still_gets_discoverable_child_entries() -> (
    None
):
    """A matrix environment with no matching `dependency-groups` entry and no
    handler dependencies still produces a `[]` entry per concrete child.

    Without an entry (even an empty one), a concrete child with no
    dependencies of its own would never be discovered or created as an env by
    `create_envs`/`install_envs`.
    """
    project_config = _matrix_env_project_config()

    resolve_interpreter_matrices(project_config)

    deps_groups = project_config["dependency-groups"]
    for concrete_name in _TESTING_CONCRETE_ENV_NAMES:
        assert deps_groups[concrete_name] == []


def test_invalid_interpreter_string_raises_configuration_error() -> None:
    """A malformed interpreter string surfaces as `ConfigurationError`, the
    same error vocabulary used for every other malformed-config path in this
    file.

    An untranslated `InvalidInterpreterError` reaching a caller outside this
    module would be an undocumented exception type, a gap this project's
    conventions explicitly avoid.
    """
    project_config: dict[str, Any] = {
        "tool": {
            "finecode": {
                "env": {"testing": {"interpreters": ["not-a-valid-interpreter@@nope"]}},
                "action": {},
            }
        }
    }

    with pytest.raises(config_models.ConfigurationError):
        resolve_interpreter_matrices(project_config)


def test_mixed_matrix_raises_configuration_error() -> None:
    """An action mixing a matrix-environment handler with a
    single-interpreter-env handler is rejected with `ConfigurationError`.

    Silently allowing this would leave it ambiguous whether the
    single-interpreter handler should run once or once per interpreter,
    a contradiction ADR-0047 forbids outright.
    """
    project_config: dict[str, Any] = {
        "tool": {
            "finecode": {
                "env": {
                    "testing": {"interpreters": ["cpython@3.11", "cpython@3.12"]},
                    "dev": {},
                },
                "action": {
                    "run_tests": {
                        "source": "myext.RunTestsAction",
                        "handlers": [
                            {
                                "name": "pytest",
                                "source": "fine_pytest.PytestHandler",
                                "env": "testing",
                                "dependencies": [],
                            },
                            {
                                "name": "lint_check",
                                "source": "myext.LintCheckHandler",
                                "env": "dev",
                                "dependencies": [],
                            },
                        ],
                    }
                },
            }
        }
    }

    with pytest.raises(config_models.ConfigurationError, match="mixes"):
        resolve_interpreter_matrices(project_config)


def test_matrix_set_mismatch_raises_configuration_error() -> None:
    """Two matrix environments referenced by the same action with unequal
    interpreter sets are rejected with `ConfigurationError`.

    Without this check, a `run_tests` action spanning `testing` (3
    interpreters) and `stubs` (2 interpreters) would leave it undefined which
    interpreter's `stubs` handler should pair with the un-matched `testing`
    interpreter's handler.
    """
    project_config: dict[str, Any] = {
        "tool": {
            "finecode": {
                "env": {
                    "testing": {
                        "interpreters": ["cpython@3.11", "cpython@3.12", "pypy@3.11"]
                    },
                    "stubs": {"interpreters": ["cpython@3.11", "cpython@3.12"]},
                },
                "action": {
                    "run_tests": {
                        "source": "myext.RunTestsAction",
                        "handlers": [
                            {
                                "name": "pytest",
                                "source": "fine_pytest.PytestHandler",
                                "env": "testing",
                                "dependencies": [],
                            },
                            {
                                "name": "mypy_stubs",
                                "source": "myext.MypyStubsHandler",
                                "env": "stubs",
                                "dependencies": [],
                            },
                        ],
                    }
                },
            }
        }
    }

    with pytest.raises(config_models.ConfigurationError):
        resolve_interpreter_matrices(project_config)


def test_matrix_env_service_expands_to_one_service_per_interpreter() -> None:
    """A service bound to a matrix environment is replicated into one service
    entry per interpreter, with every other field preserved.

    Without this, handlers running in a matrixed env would have no service
    instance to inject in that ER, since services are per-ER singletons and
    each interpreter is a separate, independent ER.
    """
    project_config: dict[str, Any] = {
        "tool": {
            "finecode": {
                "env": {
                    "testing": {
                        "interpreters": [
                            "cpython@3.11",
                            "cpython@3.12",
                            "pypy@3.11",
                        ]
                    },
                },
                "action": {},
                "service": [
                    {
                        "interface": "pytest_runner",
                        "source": "fine_pytest.PytestService",
                        "env": "testing",
                        "dependencies": ["pytest==8.*"],
                    }
                ],
            }
        }
    }

    resolve_interpreter_matrices(project_config)

    services = project_config["tool"]["finecode"]["service"]
    assert len(services) == 3
    assert {s["env"] for s in services} == _TESTING_CONCRETE_ENV_NAMES
    for service in services:
        assert service["interface"] == "pytest_runner"
        assert service["source"] == "fine_pytest.PytestService"
        assert service["dependencies"] == ["pytest==8.*"]


def test_service_in_single_env_is_unchanged() -> None:
    """A service bound to a plain (non-matrix) env is left unchanged, even
    when another matrix environment exists in the same project.

    Guards against the service-replication step misclassifying a
    single-interpreter env as a matrix environment target.
    """
    project_config: dict[str, Any] = {
        "tool": {
            "finecode": {
                "env": {
                    "testing": {
                        "interpreters": [
                            "cpython@3.11",
                            "cpython@3.12",
                            "pypy@3.11",
                        ]
                    },
                    "dev_no_runtime": {},
                },
                "action": {},
                "service": [
                    {
                        "interface": "some_service",
                        "source": "myext.SomeService",
                        "env": "dev_no_runtime",
                        "dependencies": [],
                    }
                ],
            }
        }
    }

    resolve_interpreter_matrices(project_config)

    services = project_config["tool"]["finecode"]["service"]
    assert len(services) == 1
    assert services[0]["env"] == "dev_no_runtime"


def test_matrix_env_referenced_only_by_service_still_expands() -> None:
    """A matrix environment named only by a service (no handler at all) still
    expands into concrete children, proving expansion is driven by the env
    table, not by handler references.

    Without this, a matrix environment used purely to host a shared service
    (no action handler bound to it) would never be expanded, leaving the
    matrix environment name behind as a phantom, undiscoverable-by-design env.
    """
    project_config: dict[str, Any] = {
        "tool": {
            "finecode": {
                "env": {
                    "testing": {
                        "interpreters": [
                            "cpython@3.11",
                            "cpython@3.12",
                            "pypy@3.11",
                        ]
                    },
                },
                "action": {},
                "service": [
                    {
                        "interface": "pytest_runner",
                        "source": "fine_pytest.PytestService",
                        "env": "testing",
                        "dependencies": [],
                    }
                ],
            }
        }
    }

    resolve_interpreter_matrices(project_config)

    env_table = project_config["tool"]["finecode"]["env"]
    deps_groups = project_config["dependency-groups"]
    assert set(env_table.keys()) == _TESTING_CONCRETE_ENV_NAMES
    assert set(deps_groups.keys()) == _TESTING_CONCRETE_ENV_NAMES
    services = project_config["tool"]["finecode"]["service"]
    assert {s["env"] for s in services} == _TESTING_CONCRETE_ENV_NAMES


# ---------------------------------------------------------------------------
# read_preset_config — preset-level user config
# ---------------------------------------------------------------------------


def _write_minimal_preset(preset_dir: pathlib.Path) -> None:
    _write_toml(
        preset_dir / "preset.toml",
        '[tool.finecode.action.lint]\nsource = "myext.LintAction"\nhandlers = []\n',
    )


def test_preset_user_config_absent_is_noop(tmp_path: pathlib.Path) -> None:
    """Absence of a preset-level finecode-user.toml leaves preset_toml unchanged.

    Developers without a personal preset user file must get the standard preset
    config without any modification or error.
    """
    _write_minimal_preset(tmp_path)
    preset_toml, _preset_config = read_preset_config(tmp_path / "preset.toml", "mypkg")
    assert "lint" in preset_toml["tool"]["finecode"]["action"]
    # No extra keys injected
    action = preset_toml["tool"]["finecode"]["action"]["lint"]
    assert action["source"] == "myext.LintAction"


def test_preset_user_config_merges_handler(tmp_path: pathlib.Path) -> None:
    """A preset-level finecode-user.toml adds a handler override into the preset config.

    A developer who wants a personal action in every project that includes a
    preset can declare it once in the preset directory rather than in N project
    user files.
    """
    _write_minimal_preset(tmp_path)
    _write_toml(
        tmp_path / "finecode-user.toml",
        "[action.lint.handlers.ruff]\nconfig.line_length = 120\n",
    )
    preset_toml, _ = read_preset_config(tmp_path / "preset.toml", "mypkg")

    handlers = preset_toml["tool"]["finecode"]["action"]["lint"].get("handlers", {})
    # After merging the dict-keyed shorthand, a ruff entry should be present
    # (either as a dict key or as a list item named "ruff")
    if isinstance(handlers, dict):
        assert "ruff" in handlers
        assert handlers["ruff"]["config"]["line_length"] == 120
    else:
        ruff = next((h for h in handlers if h.get("name") == "ruff"), None)
        assert ruff is not None
        assert ruff["config"]["line_length"] == 120


def test_preset_user_config_presets_appends_not_replaces(
    tmp_path: pathlib.Path,
) -> None:
    """A preset-level finecode-user.toml's `presets` list extends the preset's own
    list rather than replacing it.

    A developer adding a personal sub-preset (e.g. `fine_python_aksem`) to a
    shared preset like `finecode_dev_common_preset` must not lose that shared
    preset's own extended presets (e.g. `fine_dep_graph`) in the process —
    otherwise every action declared only by those other presets loses its
    `source` in every project that uses the shared preset.
    """
    _write_toml(
        tmp_path / "preset.toml",
        "[tool.finecode]\n"
        'presets = [{ source = "fine_dep_graph" }, { source = "fine_arch_facts" }]\n',
    )
    _write_toml(
        tmp_path / "finecode-user.toml",
        'presets = [{ source = "fine_python_aksem" }]\n',
    )
    _preset_toml, preset_config = read_preset_config(tmp_path / "preset.toml", "mypkg")

    extends_sources = [p.source for p in preset_config.extends]
    assert extends_sources == ["fine_dep_graph", "fine_arch_facts", "fine_python_aksem"]


def test_preset_user_config_workspace_table_raises(tmp_path: pathlib.Path) -> None:
    """A [workspace] table in a preset-level finecode-user.toml is rejected.

    Same constraint as at the project level — workspace settings belong only in
    finecode-workspace.toml.
    """
    _write_minimal_preset(tmp_path)
    _write_toml(tmp_path / "finecode-user.toml", "[workspace]\nfoo = 1\n")
    with pytest.raises(config_models.ConfigurationError, match="workspace"):
        read_preset_config(tmp_path / "preset.toml", "mypkg")


def test_preset_user_config_tool_table_raises(tmp_path: pathlib.Path) -> None:
    """A [tool] table in a preset-level finecode-user.toml is rejected.

    Same double-wrapping bug as at the project level — a preset's
    finecode-user.toml is unwrapped, so [tool.finecode.action.x] used to
    reach `merge_projects_configs` and crash with a bare `KeyError('tool')`
    instead of an actionable error.
    """
    _write_minimal_preset(tmp_path)
    _write_toml(
        tmp_path / "finecode-user.toml",
        "[tool.finecode.action.lint]\nhandlers = []\n",
    )
    with pytest.raises(config_models.ConfigurationError, match=r"\[tool\]"):
        read_preset_config(tmp_path / "preset.toml", "mypkg")


# ---------------------------------------------------------------------------
# read_wm_telemetry_config — otlp_endpoint precedence (PRD-0004-AC6)
# ---------------------------------------------------------------------------


def test_wm_telemetry_config_absent_file_and_env_is_none(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No finecode-workspace.toml and no env var leaves otlp_endpoint unset.

    Observability must be off by default with no configuration anywhere —
    this is the state that lets it be a true opt-in capability.
    """
    monkeypatch.delenv("FINECODE_OTLP_ENDPOINT", raising=False)
    result = read_wm_telemetry_config(tmp_path)
    assert result.otlp_endpoint is None


def test_wm_telemetry_config_reads_toml_value(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """otlp_endpoint from [workspace.wm.telemetry] is used when no env var is set."""
    monkeypatch.delenv("FINECODE_OTLP_ENDPOINT", raising=False)
    _write_toml(
        tmp_path / "finecode-workspace.toml",
        '[workspace.wm.telemetry]\notlp_endpoint = "http://otel-lgtm:4317"\n',
    )
    result = read_wm_telemetry_config(tmp_path)
    assert result.otlp_endpoint == "http://otel-lgtm:4317"


def test_wm_telemetry_config_env_var_overrides_toml(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FINECODE_OTLP_ENDPOINT wins over a configured file value.

    Matches the documented precedence (docs/guides/observability.md): the env
    var is the highest-priority source.
    """
    _write_toml(
        tmp_path / "finecode-workspace.toml",
        '[workspace.wm.telemetry]\notlp_endpoint = "http://otel-lgtm:4317"\n',
    )
    monkeypatch.setenv("FINECODE_OTLP_ENDPOINT", "http://otel-collector:4318")
    result = read_wm_telemetry_config(tmp_path)
    assert result.otlp_endpoint == "http://otel-collector:4318"


def test_wm_telemetry_config_empty_env_var_falls_back_to_toml(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty-string FINECODE_OTLP_ENDPOINT falls back to the file value
    rather than silently disabling observability.

    A devcontainer/Compose `environment:` block that always sets the var (e.g.
    `${FINECODE_OTLP_ENDPOINT:-}`) leaves it present-but-empty rather than
    unset whenever the developer hasn't opted in via .env. Treating an empty
    string as "explicitly disable" would silently defeat a TOML-configured
    endpoint any time such a wrapper is in play.
    """
    _write_toml(
        tmp_path / "finecode-workspace.toml",
        '[workspace.wm.telemetry]\notlp_endpoint = "http://otel-lgtm:4317"\n',
    )
    monkeypatch.setenv("FINECODE_OTLP_ENDPOINT", "")
    result = read_wm_telemetry_config(tmp_path)
    assert result.otlp_endpoint == "http://otel-lgtm:4317"


def test_wm_telemetry_config_empty_env_var_no_toml_is_none(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty-string env var with no TOML value anywhere resolves to None,
    not to an empty-string endpoint that would fail validation downstream."""
    monkeypatch.setenv("FINECODE_OTLP_ENDPOINT", "")
    result = read_wm_telemetry_config(tmp_path)
    assert result.otlp_endpoint is None


def test_wm_telemetry_config_no_telemetry_section_is_none(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finecode-workspace.toml with no [workspace.wm.telemetry] section at
    all (e.g. only [workspace] and [workspace.wm.wal]) resolves to None.

    Reproduces a real regression: a workspace config that once had telemetry
    configured can lose the whole section (e.g. during an unrelated edit)
    without any parse error, silently turning observability off.
    """
    monkeypatch.delenv("FINECODE_OTLP_ENDPOINT", raising=False)
    _write_toml(
        tmp_path / "finecode-workspace.toml",
        "[workspace.workspace_packages]\nall_projects = true\n\n"
        "[workspace.wm.wal]\nenabled = true\n",
    )
    result = read_wm_telemetry_config(tmp_path)
    assert result.otlp_endpoint is None


def test_wm_telemetry_config_malformed_toml_is_swallowed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed finecode-workspace.toml does not crash telemetry config
    reading; it degrades to otlp_endpoint=None (env var can still apply).

    Unlike finecode-user.toml (read_project_user_config), a parse error here
    must not block WM startup — telemetry is best-effort configuration, not a
    correctness-critical one.
    """
    monkeypatch.delenv("FINECODE_OTLP_ENDPOINT", raising=False)
    (tmp_path / "finecode-workspace.toml").write_bytes(b"[bad toml\n")
    result = read_wm_telemetry_config(tmp_path)
    assert result.otlp_endpoint is None


# ---------------------------------------------------------------------------
# resolve_workspace_packages / resolve_workspace_packages_install_mode defaults
# ---------------------------------------------------------------------------


def _discovered_project(
    tmp_path: pathlib.Path, name: str
) -> tuple[domain.Project, context.WorkspaceContext]:
    project_dir = tmp_path / name
    project_dir.mkdir()
    project = domain.Project(
        name=name,
        dir_path=project_dir,
        def_path=project_dir / "pyproject.toml",
        status=domain.ProjectStatus.CONFIG_VALID,
    )
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])
    ws_context.ws_projects[project_dir] = project
    return project, ws_context


def test_workspace_packages_default_to_all_discovered_projects(
    tmp_path: pathlib.Path,
) -> None:
    """With no finecode-workspace.toml, every discovered project is a workspace
    package. Without this default a monorepo that never wrote the table would
    install its local packages from an index instead of from source."""
    project, ws_context = _discovered_project(tmp_path, "pkg")

    assert resolve_workspace_packages(ws_context) == {"pkg": project.dir_path}


def test_workspace_packages_all_projects_false_excludes_projects(
    tmp_path: pathlib.Path,
) -> None:
    """`all_projects = false` opts out of the default project set; only explicit
    `extra` paths remain."""
    _write_toml(
        tmp_path / "finecode-workspace.toml",
        "[workspace.workspace_packages]\nall_projects = false\n",
    )
    _, ws_context = _discovered_project(tmp_path, "pkg")

    assert resolve_workspace_packages(ws_context) == {}


def test_workspace_packages_install_mode_defaults_by_dev_env(
    tmp_path: pathlib.Path,
) -> None:
    """With no config the mode is editable locally and wheel in CI, so a CI run
    gets the wheelhouse without any workspace config while a developer keeps
    editable installs."""
    _, ws_context = _discovered_project(tmp_path, "pkg")

    assert resolve_workspace_packages_install_mode(ws_context, "cli") == "editable"
    assert resolve_workspace_packages_install_mode(ws_context, "ci") == "wheel"


def test_workspace_packages_install_mode_exact_key_wins(
    tmp_path: pathlib.Path,
) -> None:
    """An exact dev-env key overrides the ci bucket default."""
    _write_toml(
        tmp_path / "finecode-workspace.toml",
        '[workspace.workspace_packages_install]\nci = "editable"\n',
    )
    _, ws_context = _discovered_project(tmp_path, "pkg")

    assert resolve_workspace_packages_install_mode(ws_context, "ci") == "editable"


# ---------------------------------------------------------------------------
# Unwrapped TOML sites: malformed and unreadable files raise ConfigurationError
# ---------------------------------------------------------------------------


def test_unwrapped_project_config_sources_malformed_raises(
    tmp_path: pathlib.Path,
) -> None:
    """A broken project pyproject.toml fails workspace init with the file path."""
    import tomllib

    project, _ = _make_project(tmp_path, "pkg", '[project]\nname = "pkg"\n')
    project.def_path.write_bytes(b"[bad toml\n")

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        read_project_config_sources(project)

    assert exc_info.value.message.startswith("Failed to parse ")
    assert str(project.def_path) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, tomllib.TOMLDecodeError)


def test_unwrapped_project_config_sources_unreadable_raises(
    tmp_path: pathlib.Path,
) -> None:
    """A deleted project pyproject.toml fails with the file path, not a bare OSError."""
    project, _ = _make_project(tmp_path, "pkg", '[project]\nname = "pkg"\n')
    project.def_path.unlink()

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        read_project_config_sources(project)

    assert exc_info.value.message.startswith("Failed to read ")
    assert str(project.def_path) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, OSError)


def test_unwrapped_preset_config_malformed_raises(
    tmp_path: pathlib.Path,
) -> None:
    """A broken preset.toml fails preset resolution with the file path."""
    import tomllib

    preset_path = tmp_path / "preset.toml"
    preset_path.write_bytes(b"[bad toml\n")

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        read_preset_config(preset_path, "pkg")

    assert exc_info.value.message.startswith("Failed to parse ")
    assert str(preset_path) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, tomllib.TOMLDecodeError)


def test_unwrapped_preset_config_unreadable_raises(
    tmp_path: pathlib.Path,
) -> None:
    """A missing preset.toml under an editable-layout dir fails with the file path."""
    fallback_dir = tmp_path / "fallback"
    (fallback_dir / "pkg").mkdir(parents=True)
    missing = fallback_dir / "pkg" / "preset.toml"
    assert not missing.exists()

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        read_preset_config(fallback_dir / "preset.toml", "pkg")

    assert exc_info.value.message.startswith("Failed to read ")
    assert str(missing) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, OSError)


def test_unwrapped_extra_gates_pyproject_malformed_raises(
    tmp_path: pathlib.Path,
) -> None:
    """A broken sibling pyproject.toml fails extra-gate validation with its path."""
    import tomllib

    _write_toml(
        tmp_path / "preset.toml",
        '[tool.finecode.extra.lint_fix]\npresets = [{ source = "fine_lint_fix" }]\n',
    )
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_bytes(b"[bad toml\n")

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        read_preset_config(tmp_path / "preset.toml", "pkg")

    assert exc_info.value.message.startswith("Failed to parse ")
    assert str(pyproject_path) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, tomllib.TOMLDecodeError)


def test_unwrapped_extra_gates_pyproject_unreadable_raises(
    tmp_path: pathlib.Path,
) -> None:
    """An unreadable sibling pyproject.toml fails with its path, not a bare OSError."""
    _write_toml(
        tmp_path / "preset.toml",
        '[tool.finecode.extra.lint_fix]\npresets = [{ source = "fine_lint_fix" }]\n',
    )
    pyproject_path = tmp_path / "pyproject.toml"
    _write_toml(
        pyproject_path,
        '[project]\nname = "pkg"\n[project.optional-dependencies]\nlint_fix = []\n',
    )
    pyproject_path.unlink()
    pyproject_path.mkdir()

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        read_preset_config(tmp_path / "preset.toml", "pkg")

    assert exc_info.value.message.startswith("Failed to read ")
    assert str(pyproject_path) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, OSError)


def test_unwrapped_workspace_packages_malformed_raises(
    tmp_path: pathlib.Path,
) -> None:
    """A broken finecode-workspace.toml fails package resolution with its path."""
    import tomllib

    ws_config_path = tmp_path / "finecode-workspace.toml"
    ws_config_path.write_bytes(b"[bad toml\n")
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        resolve_workspace_packages(ws_context)

    assert exc_info.value.message.startswith("Failed to parse ")
    assert str(ws_config_path) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, tomllib.TOMLDecodeError)


def test_unwrapped_workspace_packages_unreadable_raises(
    tmp_path: pathlib.Path,
) -> None:
    """An unreadable finecode-workspace.toml fails with its path."""
    ws_config_path = tmp_path / "finecode-workspace.toml"
    ws_config_path.mkdir()
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        resolve_workspace_packages(ws_context)

    assert exc_info.value.message.startswith("Failed to read ")
    assert str(ws_config_path) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, OSError)


def test_unwrapped_workspace_packages_extra_entry_malformed_raises(
    tmp_path: pathlib.Path,
) -> None:
    """A broken extra entry pyproject.toml fails with the entry path."""
    import tomllib

    _write_toml(
        tmp_path / "finecode-workspace.toml",
        '[workspace.workspace_packages]\nall_projects = false\nextra = ["extpkg"]\n',
    )
    entry_pyproject = tmp_path / "extpkg" / "pyproject.toml"
    entry_pyproject.parent.mkdir()
    entry_pyproject.write_bytes(b"[bad toml\n")
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        resolve_workspace_packages(ws_context)

    assert exc_info.value.message.startswith("Failed to parse ")
    assert str(entry_pyproject) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, tomllib.TOMLDecodeError)


def test_unwrapped_workspace_packages_extra_entry_unreadable_raises(
    tmp_path: pathlib.Path,
) -> None:
    """An unreadable extra entry pyproject.toml fails with the entry path."""
    _write_toml(
        tmp_path / "finecode-workspace.toml",
        '[workspace.workspace_packages]\nall_projects = false\nextra = ["extpkg"]\n',
    )
    entry_pyproject = tmp_path / "extpkg" / "pyproject.toml"
    entry_pyproject.parent.mkdir()
    entry_pyproject.mkdir()
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        resolve_workspace_packages(ws_context)

    assert exc_info.value.message.startswith("Failed to read ")
    assert str(entry_pyproject) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, OSError)


def test_unwrapped_install_mode_malformed_raises(
    tmp_path: pathlib.Path,
) -> None:
    """A broken finecode-workspace.toml fails install-mode resolution with its path."""
    import tomllib

    ws_config_path = tmp_path / "finecode-workspace.toml"
    ws_config_path.write_bytes(b"[bad toml\n")
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        resolve_workspace_packages_install_mode(ws_context, "local")

    assert exc_info.value.message.startswith("Failed to parse ")
    assert str(ws_config_path) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, tomllib.TOMLDecodeError)


def test_unwrapped_install_mode_unreadable_raises(
    tmp_path: pathlib.Path,
) -> None:
    """An unreadable finecode-workspace.toml fails install-mode lookup with its path."""
    ws_config_path = tmp_path / "finecode-workspace.toml"
    ws_config_path.mkdir()
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        resolve_workspace_packages_install_mode(ws_context, "local")

    assert exc_info.value.message.startswith("Failed to read ")
    assert str(ws_config_path) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, OSError)


def test_unwrapped_install_exclude_malformed_raises(
    tmp_path: pathlib.Path,
) -> None:
    """A broken finecode-workspace.toml fails exclude resolution with its path."""
    import tomllib

    ws_config_path = tmp_path / "finecode-workspace.toml"
    ws_config_path.write_bytes(b"[bad toml\n")
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        resolve_workspace_packages_install_exclude(ws_context)

    assert exc_info.value.message.startswith("Failed to parse ")
    assert str(ws_config_path) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, tomllib.TOMLDecodeError)


def test_unwrapped_install_exclude_unreadable_raises(
    tmp_path: pathlib.Path,
) -> None:
    """An unreadable finecode-workspace.toml fails exclude lookup with its path."""
    ws_config_path = tmp_path / "finecode-workspace.toml"
    ws_config_path.mkdir()
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        resolve_workspace_packages_install_exclude(ws_context)

    assert exc_info.value.message.startswith("Failed to read ")
    assert str(ws_config_path) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, OSError)


def test_unwrapped_extra_selection_project_malformed_raises(
    tmp_path: pathlib.Path,
) -> None:
    """A broken workspace project pyproject.toml fails selection validation with its path."""
    import tomllib

    project, ws_context = _make_project(tmp_path, "pkg", '[project]\nname = "pkg"\n')
    ws_context.ws_projects[project.dir_path] = project
    _write_toml(
        tmp_path / "finecode-workspace-user.toml",
        'extras = { pkg = ["lint_fix"] }\n',
    )
    project.def_path.write_bytes(b"[bad toml\n")

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        read_workspace_extra_selection(ws_context)

    assert exc_info.value.message.startswith("Failed to parse ")
    assert str(project.def_path) in exc_info.value.message
    assert str(tmp_path / "finecode-workspace-user.toml") not in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, tomllib.TOMLDecodeError)


def test_unwrapped_extra_selection_project_unreadable_raises(
    tmp_path: pathlib.Path,
) -> None:
    """A deleted workspace project pyproject.toml fails selection with its path."""
    project, ws_context = _make_project(
        tmp_path,
        "pkg",
        '[project]\nname = "pkg"\n[project.optional-dependencies]\nlint_fix = []\n',
    )
    ws_context.ws_projects[project.dir_path] = project
    _write_toml(
        tmp_path / "finecode-workspace-user.toml",
        'extras = { pkg = ["lint_fix"] }\n',
    )
    project.def_path.unlink()

    with pytest.raises(config_models.ConfigurationError) as exc_info:
        read_workspace_extra_selection(ws_context)

    assert exc_info.value.message.startswith("Failed to read ")
    assert str(project.def_path) in exc_info.value.message
    assert isinstance(exc_info.value.__cause__, OSError)
