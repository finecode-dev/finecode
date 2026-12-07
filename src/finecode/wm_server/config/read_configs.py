# docs: docs/configuration.md
import copy
import dataclasses
import os
import re
import tomllib
from importlib import metadata
from pathlib import Path
from typing import Any, Literal

import cattrs
from loguru import logger
from packaging.utils import canonicalize_name

from finecode._converter import converter as _converter
from finecode.wm_server import context, domain
from finecode.wm_server.config import config_models, interpreter_matrix


def read_project_finecode_config(project_dir: Path) -> dict | None:
    """Read finecode.toml at the project root.

    Returns the parsed mapping, or None if the file does not exist.
    Raises ConfigurationError if the file is malformed.
    """
    finecode_toml_path = project_dir / "finecode.toml"
    if not finecode_toml_path.exists():
        return None
    try:
        with open(finecode_toml_path, "rb") as f:
            return tomllib.load(f)
    except Exception as e:
        raise config_models.ConfigurationError(
            f"Failed to parse {finecode_toml_path}: {e}"
        )


def read_project_user_config(project_dir: Path) -> dict | None:
    """Read finecode-user.toml at the project root.

    Returns the parsed mapping, or None if the file does not exist.

    Raises:
        ConfigurationError: File is malformed or contains a [workspace] or
            [tool] table.
    """
    user_config_path = project_dir / "finecode-user.toml"
    if not user_config_path.exists():
        return None
    try:
        with open(user_config_path, "rb") as f:
            raw = dict(tomllib.load(f))
    except Exception as e:
        raise config_models.ConfigurationError(
            f"Failed to parse {user_config_path}: {e}"
        )
    if "workspace" in raw:
        raise config_models.ConfigurationError(
            f"The [workspace] table is not allowed in "
            f"{user_config_path}. "
            f"Workspace configuration must live in finecode-workspace.toml."
        )
    if "tool" in raw:
        raise config_models.ConfigurationError(
            f"The [tool] table is not allowed in {user_config_path}. "
            f"finecode-user.toml uses the same fields as finecode.toml but "
            f"without the [tool.finecode] wrapper — write tables directly, "
            f"e.g. [action.x] instead of [tool.finecode.action.x]."
        )
    return raw


async def read_projects_in_dir(
    dir_path: Path, ws_context: context.WorkspaceContext
) -> list[domain.Project]:
    # Find all projects in directory
    # `dir_path` expected to be absolute path
    #
    # Directories that are never FineCode projects and are often large.
    # Skipping them avoids traversing thousands of files in virtualenvs,
    # caches, and third-party package trees.
    _SKIP_DIRS = {
        ".venv",
        ".venvs",
        ".git",
        "node_modules",
        "__pycache__",
        ".tox",
        "dist",
        "build",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".uv-cache",
    }

    logger.trace(f"Read directories in {dir_path}")
    new_projects: list[domain.Project] = []
    def_files: list[Path] = []
    for root, dirs, files in os.walk(dir_path):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        if "pyproject.toml" in files:
            def_files.append(Path(root) / "pyproject.toml")

    for def_file in def_files:
        # ignore definition files in `__testdata__` directory, projects in test data
        # can be started only in tests, not from outside
        # TODO: make configurable?
        # path to definition file relative to workspace directory in which this
        # definition was found
        def_file_rel_dir_path = def_file.relative_to(dir_path)
        if "__testdata__" in def_file_rel_dir_path.parts:
            logger.debug(
                f"Skip '{def_file}' because it is in test data and it is not a test session"
            )
            continue
        if def_file.parent.name == "finecode_config_dump":
            logger.debug(
                f"Skip '{def_file}' because it is config dump, not real project config"
            )
            continue

        status = domain.ProjectStatus.CONFIG_VALID

        try:
            with open(def_file, "rb") as pyproject_file:
                project_def = tomllib.load(pyproject_file)
        except Exception as e:
            raise config_models.ConfigurationError(
                f"Failed to parse '{def_file}': {e}"
            ) from e

        finecode_toml_exists = (def_file.parent / "finecode.toml").exists()
        has_pyproject_finecode = project_def.get("tool", {}).get("finecode") is not None
        if finecode_toml_exists and has_pyproject_finecode:
            raise config_models.ConfigurationError(
                f"Project FineCode configuration is defined in two places for project\n"
                f"{def_file.parent}:\n"
                f"  - {def_file.parent / 'finecode.toml'}\n"
                f"  - {def_file} ([tool.finecode.*])\n"
                f"Pick one location and remove the other. The two files cannot be\n"
                f"combined — one wins entirely."
            )

        dependency_groups = project_def.get("dependency-groups", {})
        dev_workspace_group = dependency_groups.get("dev_workspace", [])
        finecode_in_dev_workspace = any(
            dep for dep in dev_workspace_group if get_dependency_name(dep) == "finecode"
        )
        if not finecode_in_dev_workspace:
            status = domain.ProjectStatus.NO_FINECODE

        is_new_project = def_file.parent not in ws_context.ws_projects
        if is_new_project:
            new_project = domain.Project(
                name=project_def.get("project", {}).get("name"),
                dir_path=def_file.parent,
                def_path=def_file,
                status=status,
            )
            ws_context.ws_projects[def_file.parent] = new_project
            new_projects.append(new_project)
        else:
            # Preserve existing collected/resolved state — only update status in case
            # the finecode dependency was added or removed since the last scan.
            ws_context.ws_projects[def_file.parent].status = status
    return new_projects


def get_dependency_name(dependency_str: str) -> str:
    # simplified way for now: find the first character which is not allowed in package
    # name
    for idx, ch in enumerate(dependency_str):
        if not ch.isalnum() and ch not in "-_":
            return dependency_str[:idx]

    # dependency can consist also just of package name without version
    return dependency_str


def _read_er_logging_config(raw: dict[str, Any]) -> config_models.ErLoggingConfig:
    logging_raw = raw.get("logging", {})
    default_level = logging_raw.get("default_level", "INFO")
    log_groups = dict(logging_raw.get("log_groups", {}))
    return config_models.ErLoggingConfig(
        default_level=default_level, log_groups=log_groups
    )


def _resolve_er_logging_config(
    project_config: dict[str, Any], env_name: str
) -> config_models.ErLoggingConfig:
    """Merge project-level fallback with per-env override from [tool.finecode.er]."""
    er_section = project_config.get("tool", {}).get("finecode", {}).get("er", {})

    fallback = _read_er_logging_config(er_section)

    env_raw = er_section.get("envs", {}).get(env_name, {})
    if not env_raw:
        return _apply_er_env_var_overrides(fallback, env_name)

    env_logging_raw = env_raw.get("logging", {})
    merged_level = env_logging_raw.get("default_level", fallback.default_level)
    merged_groups = {
        **fallback.log_groups,
        **dict(env_logging_raw.get("log_groups", {})),
    }
    merged = config_models.ErLoggingConfig(
        default_level=merged_level, log_groups=merged_groups
    )
    return _apply_er_env_var_overrides(merged, env_name)


def _apply_er_env_var_overrides(
    config: config_models.ErLoggingConfig, env_name: str
) -> config_models.ErLoggingConfig:

    def _env_key(name: str) -> str:
        return name.upper().replace("-", "_").replace(".", "_")

    env_key = _env_key(env_name)

    level = (
        os.environ.get(f"FINECODE_ER_ENV_{env_key}_LOG_LEVEL")
        or os.environ.get("FINECODE_ER_LOG_LEVEL")
        or config.default_level
    )

    groups = dict(config.log_groups)
    for var, value in os.environ.items():
        prefix = f"FINECODE_ER_ENV_{env_key}_LOG_GROUP_"
        if var.startswith(prefix):
            group_key = var[len(prefix) :].lower().replace("_", ".")
            groups[group_key] = value
    for var, value in os.environ.items():
        prefix = "FINECODE_ER_LOG_GROUP_"
        if var.startswith(prefix) and not var.startswith("FINECODE_ER_ENV_"):
            group_key = var[len(prefix) :].lower().replace("_", ".")
            groups.setdefault(group_key, value)

    return config_models.ErLoggingConfig(default_level=level, log_groups=groups)


def read_wm_logging_config(workspace_root: Path) -> config_models.ErLoggingConfig:
    """Read WM logging config from [workspace.wm.logging] in finecode-workspace.toml.

    Env vars FINECODE_WM_LOG_GROUP_<GROUP>=LEVEL override file values (uppercase
    group name with dots replaced by underscores, e.g. FINECODE_WM_LOG_GROUP_FINECODE_JSONRPC=DEBUG).
    """

    log_groups: dict[str, str] = {}

    ws_config_path = workspace_root / "finecode-workspace.toml"
    if ws_config_path.exists():
        try:
            with open(ws_config_path, "rb") as f:
                ws_config = tomllib.load(f)
            logging_raw = (
                ws_config.get("workspace", {}).get("wm", {}).get("logging", {})
            )
            log_groups = dict(logging_raw.get("log_groups", {}))
        except Exception:
            pass

    for var, value in os.environ.items():
        if var.startswith("FINECODE_WM_LOG_GROUP_"):
            group_key = var[len("FINECODE_WM_LOG_GROUP_") :].lower().replace("_", ".")
            log_groups[group_key] = value

    return config_models.ErLoggingConfig(log_groups=log_groups)


def read_wm_telemetry_config(workspace_root: Path) -> config_models.WmTelemetryConfig:
    """Read WM telemetry config from [workspace.wm.telemetry] in finecode-workspace.toml.

    FINECODE_OTLP_ENDPOINT env var overrides the file value (highest priority).
    """

    otlp_endpoint: str | None = None

    ws_config_path = workspace_root / "finecode-workspace.toml"
    if ws_config_path.exists():
        try:
            with open(ws_config_path, "rb") as f:
                ws_config = tomllib.load(f)
            telemetry_raw = (
                ws_config.get("workspace", {}).get("wm", {}).get("telemetry", {})
            )
            otlp_endpoint = telemetry_raw.get("otlp_endpoint", None)
        except Exception:
            pass

    otlp_endpoint = os.environ.get("FINECODE_OTLP_ENDPOINT") or otlp_endpoint

    return config_models.WmTelemetryConfig(otlp_endpoint=otlp_endpoint)


def read_wm_wal_config(workspace_root: Path) -> config_models.WmWalConfig:
    """Read WM WAL config from [workspace.wm.wal] in finecode-workspace.toml."""
    enabled = False

    ws_config_path = workspace_root / "finecode-workspace.toml"
    if ws_config_path.exists():
        try:
            with open(ws_config_path, "rb") as f:
                ws_config = tomllib.load(f)
            wal_raw = ws_config.get("workspace", {}).get("wm", {}).get("wal", {})
            enabled = bool(wal_raw.get("enabled", False))
        except Exception:
            pass

    return config_models.WmWalConfig(enabled=enabled)


def read_env_configs(project_config: dict[str, Any]) -> dict[str, domain.EnvConfig]:
    env_configs: dict[str, domain.EnvConfig] = {}

    er_section = project_config.get("tool", {}).get("finecode", {}).get("er", {})
    for env_name, env_raw in er_section.get("envs", {}).items():
        if not isinstance(env_raw, dict):
            continue
        debug = env_raw.get("debug", False)
        logging_config = _resolve_er_logging_config(project_config, env_name)
        runner_config = domain.RunnerConfig(debug=debug, logging=logging_config)
        env_configs[env_name] = domain.EnvConfig(runner_config=runner_config)

    # add default configs for dependency-group envs not explicitly listed under er
    deps_groups = project_config.get("dependency-groups", {})
    for group_name in deps_groups:
        if group_name not in env_configs:
            logging_config = _resolve_er_logging_config(project_config, group_name)
            runner_config = domain.RunnerConfig(debug=False, logging=logging_config)
            env_configs[group_name] = domain.EnvConfig(runner_config=runner_config)

    return env_configs


@dataclasses.dataclass
class ProjectConfigSources:
    """Everything read from disk for a project, before any py-preset contribution is
    merged in. ``preset_sources`` is what a caller needs to resolve py-presets via a
    runner (see ``runner.preset_resolution``) *before* calling ``finish_project_config``.
    Splitting the read this way is what lets the RPC-dependent half live in the runner
    layer without config needing to know about runners at all.
    """

    project_def: dict[str, Any]
    user_config_raw: dict[str, Any] | None
    user_config_path: Path
    preset_sources: list[str]


def read_project_config_sources(
    project: domain.Project, resolve_presets: bool = True
) -> ProjectConfigSources | None:
    """Read pyproject.toml/finecode.toml/finecode-user.toml from disk and compute the
    preset sources this project declares. Pure — no runner involved. Returns ``None``
    for def_path types other than ``pyproject.toml`` (not supported yet).

    Raises:
        ConfigurationError: finecode.toml declares a [workspace] table, a preset
            entry does not match FinecodePresetDefinition, or a config file
            cannot be read or is not valid TOML.
    """
    if project.def_path.name != "pyproject.toml":
        logger.info(
            f"Project definition of type {project.def_path.name} is not supported yet"
        )
        return None

    try:
        with open(project.def_path, "rb") as pyproject_file:
            project_def = tomllib.load(pyproject_file)
    except tomllib.TOMLDecodeError as e:
        raise config_models.ConfigurationError(
            f"Failed to parse {project.def_path}: {e}"
        ) from e
    except OSError as e:
        raise config_models.ConfigurationError(
            f"Failed to read {project.def_path}: {e}"
        ) from e
    # TODO: validate that finecode is installed?

    finecode_toml_raw = read_project_finecode_config(project.def_path.parent)
    if finecode_toml_raw is not None:
        finecode_section = dict(finecode_toml_raw.get("finecode", {}))
        if "workspace" in finecode_section or "workspace" in finecode_toml_raw:
            raise config_models.ConfigurationError(
                f"The [workspace] table is not allowed in "
                f"{project.def_path.parent / 'finecode.toml'}. "
                f"Workspace configuration must live in finecode-workspace.toml."
            )
        if "tool" not in project_def:
            project_def["tool"] = {}
        project_def["tool"]["finecode"] = finecode_section

    user_config_raw = read_project_user_config(project.def_path.parent)
    user_config_path = project.def_path.parent / "finecode-user.toml"

    # fine_envs is always loaded as a mandatory preset; user presets are loaded
    # only when resolve_presets=True. Both require a dev_workspace runner to
    # actually resolve (see finish_project_config's py_presets_config parameter).
    finecode_raw_config = project_def.get("tool", {}).get("finecode", None)
    preset_sources: list[str] = ["fine_envs"]
    if finecode_raw_config and resolve_presets:
        try:
            user_presets = [
                _converter.structure(raw_preset, config_models.FinecodePresetDefinition)
                for raw_preset in finecode_raw_config.get("presets", [])
            ]
        except cattrs.ClassValidationError as exception:
            raise config_models.ConfigurationError(str(exception))
        preset_sources += [preset.source for preset in user_presets]

    if user_config_raw and resolve_presets:
        try:
            user_file_preset_defs = [
                _converter.structure(raw, config_models.FinecodePresetDefinition)
                for raw in user_config_raw.get("presets", [])
            ]
        except cattrs.ClassValidationError as exception:
            raise config_models.ConfigurationError(str(exception))
        preset_sources += [p.source for p in user_file_preset_defs]

    return ProjectConfigSources(
        project_def=project_def,
        user_config_raw=user_config_raw,
        user_config_path=user_config_path,
        preset_sources=preset_sources,
    )


def finish_project_config(
    project: domain.Project,
    ws_context: context.WorkspaceContext,
    sources: ProjectConfigSources,
    py_presets_config: dict[str, Any] | None,
) -> None:
    """Merge *sources* (and, if given, the config contributed by resolving its
    py-presets through a runner) into the project's final config, and store it.
    Pure — the runner round trip (if any) already happened before this is called.

    Raises:
        ConfigurationError: an action, handler, or service entry in the merged
            config does not match its expected shape.
    """
    project_def = sources.project_def
    user_config_raw = sources.user_config_raw
    user_config_path = sources.user_config_path

    project_config: dict[str, Any] = {}

    if py_presets_config is not None:
        merge_projects_configs(
            project_config, project.def_path, py_presets_config, project.def_path
        )

    merge_projects_configs(
        project_config, project.def_path, project_def, project.def_path
    )
    # `merge_projects_configs` merges only finecode config. Copy all other keys as
    # is
    for key, value in project_def.items():
        if key != "tool":
            project_config[key] = value
    tool_raw_config = project_def.get("tool", None)
    if tool_raw_config is not None:
        if "tool" not in project_config:
            project_config["tool"] = {}
        project_tool_config = project_config["tool"]
        for key, value in tool_raw_config.items():
            if key != "finecode":
                project_tool_config[key] = value

    if user_config_raw is not None:
        # Exclude 'presets' (already resolved in preset_sources above) and
        # 'dependency-groups' (handled separately below).
        # Presets are excluded to avoid overwriting the project's presets list in
        # the merged config — the else-branch in merge_projects_configs assigns
        # unknown keys directly, which would lose the project's preset entries.
        user_finecode_section = {
            k: v
            for k, v in user_config_raw.items()
            if k not in ("dependency-groups", "presets")
        }
        wrapped_user: dict[str, Any] = {"tool": {"finecode": user_finecode_section}}
        # config2 (user) overwrites config1 (project) for conflicting items — user wins
        merge_projects_configs(
            project_config, project.def_path, wrapped_user, user_config_path
        )

        if "dependency-groups" in user_config_raw:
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

    # add runtime dependency group if it's not explicitly declared
    add_runtime_dependency_group_if_new(project_config)

    finecode_section = project_config.get("tool", {}).get("finecode", {})
    actions = _structure_actions(finecode_section.get("action", {}))
    services = _structure_services(finecode_section.get("service", []))

    deps_groups: dict[str, list[Any]] = project_config.setdefault(
        "dependency-groups", {}
    )
    merge_handlers_dependencies_into_groups(actions, deps_groups)
    merge_services_dependencies_into_groups(services, deps_groups)
    _apply_extra_selection_to_dependency_groups(
        deps_groups, read_workspace_extra_selection(ws_context)
    )
    _deduplicate_deps_groups(deps_groups)
    # ADR-0047: expand any interpreter-matrix matrix environment into concrete
    # per-interpreter envs before the extension runner dependency is injected,
    # so every concrete env's own dependency group receives it too.
    resolve_interpreter_matrices(project_config)
    # add extension runner after merging handlers dependencies into groups
    # because env may be missing in dependency-groups and be used in handlers
    add_extension_runner_to_dependencies(project_config)

    ws_context.ws_projects_raw_configs[project.dir_path] = project_config


def read_project_config(
    project: domain.Project, ws_context: context.WorkspaceContext
) -> None:
    """Read and store a project's config, contributing nothing from its py-presets —
    not even the mandatory ``fine_envs`` one, since every preset source needs a
    dev_workspace runner to locate on disk. Callers that have (or can start) that
    runner should use ``runner.preset_resolution.read_project_config_with_py_presets``
    instead; it wraps this same sources/finish split around the runner round trip.

    Takes no ``resolve_presets`` flag on purpose: with no runner to resolve against,
    the declared preset sources are inert either way, so a flag here would suggest a
    choice that does not exist. Synchronous for the same reason: the RPC round trip
    was the only thing that ever needed awaiting.

    Raises:
        ConfigurationError: the project's config files are malformed — see
            ``read_project_config_sources``.
    """
    sources = read_project_config_sources(project, resolve_presets=False)
    if sources is None:
        return
    finish_project_config(project, ws_context, sources, py_presets_config=None)


def read_preset_config(
    config_path: Path, preset_id: str, selected_extras: tuple[str, ...] = ()
) -> tuple[dict[str, Any], config_models.PresetDefinition]:
    # preset_id is used only for logs to make them more useful
    logger.trace(f"Read preset config: {preset_id}")
    if not config_path.exists():
        # if package is installed in editable mode, we will get path to root directory
        # of the package, not to source directory. In such case check both flat and
        # src layouts of the package
        config_dir_path = config_path.parent
        flat_path_to_src = config_dir_path / preset_id
        if flat_path_to_src.exists():
            config_path = flat_path_to_src / "preset.toml"
        else:
            src_path_to_src = config_dir_path / "src" / preset_id
            if src_path_to_src.exists():
                config_path = src_path_to_src / "preset.toml"
            else:
                raise config_models.ConfigurationError(
                    f"preset.toml not found in project '{preset_id}'"
                )

    try:
        with open(config_path, "rb") as preset_toml_file:
            preset_toml = tomllib.load(preset_toml_file)
    except tomllib.TOMLDecodeError as e:
        raise config_models.ConfigurationError(
            f"Failed to parse {config_path}: {e}"
        ) from e
    except OSError as e:
        raise config_models.ConfigurationError(
            f"Failed to read {config_path}: {e}"
        ) from e

    try:
        presets = preset_toml["tool"]["finecode"]["presets"]
    except KeyError:
        presets = []
    try:
        extra_gates = preset_toml["tool"]["finecode"]["extra"]
    except KeyError:
        extra_gates = {}

    _validate_extra_gates(config_path, preset_id, extra_gates)

    gated_presets: list[dict[str, Any]] = []
    for extra_name in selected_extras:
        gate = extra_gates.get(extra_name)
        if gate is not None:
            gated_presets.extend(gate.get("presets", []))

    try:
        preset_config = config_models.PresetDefinition(
            extends=[
                _converter.structure(raw_preset, config_models.FinecodePresetDefinition)
                for raw_preset in presets + gated_presets
            ]
        )
    except cattrs.ClassValidationError as exception:
        raise config_models.ConfigurationError(
            f"Invalid preset extension in {preset_id}: {exception}"
        )

    preset_user_config_path = config_path.parent / "finecode-user.toml"
    if preset_user_config_path.exists():
        try:
            with open(preset_user_config_path, "rb") as f:
                preset_user_raw = dict(tomllib.load(f))
        except Exception as e:  # noqa: BLE001
            raise config_models.ConfigurationError(
                f"Failed to parse {preset_user_config_path}: {e}"
            )
        if "workspace" in preset_user_raw:
            raise config_models.ConfigurationError(
                f"The [workspace] table is not allowed in {preset_user_config_path}."
            )
        if "tool" in preset_user_raw:
            raise config_models.ConfigurationError(
                f"The [tool] table is not allowed in {preset_user_config_path}. "
                f"finecode-user.toml uses the same fields as preset.toml but "
                f"without the [tool.finecode] wrapper — write tables directly, "
                f"e.g. [action.x] instead of [tool.finecode.action.x]."
            )
        if "dependency-groups" in preset_user_raw:
            logger.warning(
                f"[dependency-groups] in {preset_user_config_path} is not supported "
                "at preset level; declare it in your project-root finecode-user.toml instead."
            )
        # 'presets' is excluded here and appended to preset_config.extends below instead
        # of going through the generic merge: merge_projects_configs overwrites
        # list-valued keys wholesale (they aren't one of its special-cased keys), which
        # would silently drop the preset's own `presets` entries.
        finecode_section = {
            k: v
            for k, v in preset_user_raw.items()
            if k not in ("dependency-groups", "presets")
        }
        wrapped_user: dict[str, Any] = {"tool": {"finecode": finecode_section}}
        # config2 (user) overwrites config1 (preset) for conflicting items — user wins
        merge_projects_configs(
            preset_toml, config_path, wrapped_user, preset_user_config_path
        )
        if "presets" in preset_user_raw:
            try:
                user_extends = [
                    _converter.structure(p, config_models.FinecodePresetDefinition)
                    for p in preset_user_raw["presets"]
                ]
            except cattrs.ClassValidationError as exception:
                raise config_models.ConfigurationError(
                    f"Invalid preset extension declared in {preset_user_config_path}: {exception}"
                )
            preset_config = config_models.PresetDefinition(
                extends=preset_config.extends + user_extends
            )

    logger.trace(f"Reading preset config finished: {preset_id}")
    return (preset_toml, preset_config)


def _find_package_pyproject(config_path: Path) -> Path | None:
    parents = (
        config_path.parent,
        config_path.parent.parent,
        config_path.parent.parent.parent,
    )
    for parent in parents:
        candidate = parent / "pyproject.toml"
        if candidate.exists():
            return candidate
    return None


def _validate_extra_gates(
    config_path: Path,
    preset_id: str,
    extra_gates: dict[str, Any],
) -> None:
    """Check that each ``[tool.finecode.extra.*]`` gate is mirrored by an
    entry in the same package's ``[project.optional-dependencies]``, and vice
    versa.

    The two tracked files must stay in sync: a gate without an extra would
    select nothing, and an extra without a gate is dead config (unless the
    package never uses the gate mechanism at all — no ``extra`` table means
    nothing is checked). Validation runs against the preset's own
    ``preset.toml`` / ``pyproject.toml``, never the merged config, because two
    presets each declaring ``extra`` would otherwise clobber one another.
    """
    if not isinstance(extra_gates, dict):
        raise config_models.ConfigurationError(
            f"[tool.finecode.extra] in {preset_id} must be a TOML table."
        )
    if not extra_gates:
        return

    for extra_name, gate in extra_gates.items():
        if not isinstance(gate, dict) or not isinstance(gate.get("presets"), list):
            raise config_models.ConfigurationError(
                f"Extra gate '{extra_name}' in {preset_id} must be a table with a "
                f"'presets' list."
            )

    pyproject_path = _find_package_pyproject(config_path)
    if pyproject_path is None:
        return
    try:
        with open(pyproject_path, "rb") as f:
            pyproject_toml = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise config_models.ConfigurationError(
            f"Failed to parse {pyproject_path}: {e}"
        ) from e
    except OSError as e:
        raise config_models.ConfigurationError(
            f"Failed to read {pyproject_path}: {e}"
        ) from e
    declared_extras = pyproject_toml.get("project", {}).get("optional-dependencies", {})

    for extra_name in extra_gates:
        if extra_name not in declared_extras:
            raise config_models.ConfigurationError(
                f"Extra gate '{extra_name}' in {preset_id} has no matching "
                f"[project.optional-dependencies] entry in {pyproject_path}."
            )
    for extra_name in declared_extras:
        if extra_name not in extra_gates:
            raise config_models.ConfigurationError(
                f"[project.optional-dependencies] entry '{extra_name}' in "
                f"{pyproject_path} has no matching extra gate in {preset_id}."
            )


def _merge_override_specs(existing: list[str], new: list[str]) -> list[str]:
    """Merge two PEP 508 override spec lists; later list wins per canonical package name."""

    def _canonical(spec: str) -> str:
        m = re.match(r"^([A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?)", spec.strip())
        name = m.group(1) if m else spec.strip()
        return re.sub(r"[-_.]+", "-", name).lower()

    merged: dict[str, str] = {_canonical(s): s for s in existing}
    for s in new:
        merged[_canonical(s)] = s
    return list(merged.values())


def _merge_object_array_by_key(
    existing_array: list[dict[str, Any]],
    new_array: list[dict[str, Any]],
    key_field: str,
) -> None:
    """
    Merges object arrays by a specified key field.

    For each object in new_array:
    - If an object with the same key_field value exists in existing_array, deep merge them
    - If no object with that key_field value exists, append the new object

    Args:
        existing_array: The array to merge into
        new_array: The array to merge from
        key_field: The field name to use as the merge key (e.g., 'name', 'source')
    """
    # Create a lookup map for existing objects by the key field
    existing_by_key = {}
    for i, obj in enumerate(existing_array):
        if isinstance(obj, dict) and key_field in obj:
            existing_by_key[obj[key_field]] = i

    # Process each new object
    for new_obj in new_array:
        if not isinstance(new_obj, dict) or key_field not in new_obj:
            # If the object doesn't have the key field, just append it
            existing_array.append(new_obj)
            continue

        obj_key = new_obj[key_field]
        if obj_key in existing_by_key:
            # Merge with existing object
            existing_index = existing_by_key[obj_key]
            existing_obj = existing_array[existing_index]
            _deep_merge_dicts(existing_obj, new_obj)
        else:
            # Add new object
            existing_array.append(new_obj)


def _deep_merge_dicts(target: dict[str, Any], source: dict[str, Any]) -> None:
    """
    Deep merge source dict into target dict.
    Arrays are replaced entirely (not merged), following TOML semantics.
    """
    for key, value in source.items():
        if key in target and isinstance(target[key], dict) and isinstance(value, dict):
            _deep_merge_dicts(target[key], value)
        else:
            target[key] = value


def merge_projects_configs(
    config1: dict[str, Any],
    config1_filepath: Path,
    config2: dict[str, Any],
    config2_filepath: Path,
    is_from_preset: bool = False,
) -> None:
    # merge config2 in config1 without overwriting
    if "tool" not in config1:
        config1["tool"] = {}
    if "finecode" not in config1["tool"]:
        config1["tool"]["finecode"] = {}

    tool_finecode_config1 = config1["tool"]["finecode"]
    tool_finecode_config2 = config2.get("tool", {}).get("finecode", {})

    for key, value in tool_finecode_config2.items():
        if key == "action":
            # first process actions explicitly to merge correct configs
            if not isinstance(value, dict):
                raise config_models.ConfigurationError(
                    f"[tool.finecode.action] must be a TOML table, got {type(value).__name__}"
                )
            if key not in tool_finecode_config1:
                tool_finecode_config1[key] = {}
            for action_name, action_info in value.items():
                if action_name not in tool_finecode_config1[key]:
                    # new action — normalize dict-keyed handlers before storing
                    if isinstance(action_info.get("handlers"), dict):
                        action_info = dict(action_info)
                        action_info["handlers"] = [
                            {"name": name, **fields}
                            for name, fields in action_info["handlers"].items()
                        ]
                    tool_finecode_config1[key][action_name] = action_info
                else:
                    # action with the same name, merge
                    #
                    # Propagate source if the existing entry doesn't have one yet.
                    # Presets are processed in non-deterministic order, so a preset
                    # that adds handlers to an action declared by another preset may
                    # be merged before the declaring preset supplies the source.
                    if (
                        "source" in action_info
                        and "source" not in tool_finecode_config1[key][action_name]
                    ):
                        tool_finecode_config1[key][action_name]["source"] = action_info[
                            "source"
                        ]

                    if "config" in action_info:
                        if "config" not in tool_finecode_config1[key][action_name]:
                            tool_finecode_config1[key][action_name]["config"] = {}

                        action_config = tool_finecode_config1[key][action_name][
                            "config"
                        ]
                        action_config.update(action_info["config"])

                    # Handle handlers array merge by name
                    if "handlers" in action_info:
                        handlers_mode = action_info.get("handlers_mode", "merge")
                        if handlers_mode == "replace":
                            tool_finecode_config1[key][action_name]["handlers"] = (
                                action_info["handlers"]
                            )
                        else:
                            if (
                                "handlers"
                                not in tool_finecode_config1[key][action_name]
                            ):
                                tool_finecode_config1[key][action_name]["handlers"] = []

                            existing_handlers = tool_finecode_config1[key][action_name][
                                "handlers"
                            ]
                            new_handlers = action_info["handlers"]

                            # Dict-keyed shorthand:
                            # [tool.finecode.action.X.handlers.handler_name]
                            # <any handler field> = value
                            # Normalize to [{"name": handler_name, <fields>}]
                            if isinstance(new_handlers, dict):
                                new_handlers = [
                                    {"name": name, **fields}
                                    for name, fields in new_handlers.items()
                                ]

                            # Merge handlers by name
                            _merge_object_array_by_key(
                                existing_handlers, new_handlers, "name"
                            )
        elif key == "service":
            if key not in tool_finecode_config1:
                tool_finecode_config1[key] = []
            existing = tool_finecode_config1[key]
            if isinstance(value, list):
                _merge_object_array_by_key(existing, value, "interface")
            else:
                tool_finecode_config1[key] = value
        elif key == "action_handler":
            # Handle action_handler array merge by source
            if key not in tool_finecode_config1:
                tool_finecode_config1[key] = []

            existing_action_handlers = tool_finecode_config1[key]
            # Ensure value is a list
            if isinstance(value, list):
                new_action_handlers = value
                # Merge action_handlers by source
                _merge_object_array_by_key(
                    existing_action_handlers, new_action_handlers, "source"
                )
            else:
                # If it's not a list, just set it directly (shouldn't happen with TOML arrays but be safe)
                tool_finecode_config1[key] = value
        elif key == "env":
            if "env" not in tool_finecode_config1:
                tool_finecode_config1["env"] = {}

            all_envs_config1 = tool_finecode_config1["env"]

            for env_name, env_config2 in value.items():
                if env_name not in all_envs_config1:
                    all_envs_config1[env_name] = env_config2
                else:
                    # merge env configs
                    env_config1 = all_envs_config1[env_name]
                    if "dependencies" in env_config2:
                        if "dependencies" not in env_config1:
                            env_config1["dependencies"] = env_config2["dependencies"]
                        else:
                            # merge dependencies
                            env_config1_deps = env_config1["dependencies"]
                            for dependency_name, dependency in env_config2[
                                "dependencies"
                            ].items():
                                if dependency_name not in env_config1_deps:
                                    env_config1_deps[dependency_name] = dependency
                                else:
                                    if "path" in dependency:
                                        env_config1_deps[dependency_name]["path"] = (
                                            dependency["path"]
                                        )
                                    if "editable" in dependency:
                                        env_config1_deps[dependency_name][
                                            "editable"
                                        ] = dependency["editable"]

                    if "runner" in env_config2:
                        if "runner" not in env_config1:
                            env_config1["runner"] = {}
                        env_config1_runner = env_config1["runner"]
                        env_config2_runner = env_config2["runner"]

                        if "debug" in env_config2_runner:
                            env_config1_runner["debug"] = env_config2_runner["debug"]

                    # ADR-0046: install_project is a per-env scalar; config2 always
                    # wins on conflict so a project's own pyproject.toml (or its
                    # finecode-user.toml) can override a preset's opt-in.
                    if "install_project" in env_config2:
                        env_config1["install_project"] = env_config2["install_project"]

                    # ADR-0047: interpreters is a per-env scalar (a list of interpreter
                    # strings); config2 replaces config1's list wholesale on conflict — same
                    # override-wins rule as install_project, and consistent with TOML's
                    # "arrays are replaced, not merged" convention used elsewhere in this
                    # function.
                    if "interpreters" in env_config2:
                        env_config1["interpreters"] = env_config2["interpreters"]

                    # A singular `interpreter` pin is a per-env scalar too, with the
                    # same override-wins rule. It only selects the venv interpreter;
                    # it does not make the env a matrix environment.
                    if "interpreter" in env_config2:
                        env_config1["interpreter"] = env_config2["interpreter"]

                for updated_dep_name, updated_dep_config in env_config2.get(
                    "dependencies", {}
                ).items():
                    if "path" in updated_dep_config:
                        # if path is provided in the config2 dependency,
                        # it overwrites path in config1 and relative path
                        # must be adjusted
                        new_path = updated_dep_config["path"]
                        if new_path.startswith("."):
                            abs_path = (config2_filepath.parent / new_path).resolve()
                            if is_from_preset and not abs_path.exists():
                                logger.debug(
                                    f"Skipping preset-contributed dep '{updated_dep_name}': "
                                    f"path '{abs_path}' does not exist"
                                )
                                continue
                            new_rel_path = abs_path.relative_to(
                                config1_filepath.parent, walk_up=True
                            )
                            new_path = new_rel_path.as_posix()
                            # .relative_to() doesn't add './' for items in the current
                            # directory, but FineCode needs it to distinguish relative
                            # path from absolute one
                            if not new_path.startswith("."):
                                new_path = "./" + new_path
                            all_envs_config1[env_name]["dependencies"][
                                updated_dep_name
                            ]["path"] = new_path
        elif key == "extension":
            if "extension" not in tool_finecode_config1:
                tool_finecode_config1["extension"] = {}
            ext_config1 = tool_finecode_config1["extension"]
            for ext_name, ext_data in value.items():
                if ext_name not in ext_config1:
                    ext_config1[ext_name] = dict(ext_data)
                else:
                    existing_overrides = ext_config1[ext_name].get(
                        "dependencies_override", []
                    )
                    new_overrides = ext_data.get("dependencies_override", [])
                    ext_config1[ext_name]["dependencies_override"] = (
                        _merge_override_specs(existing_overrides, new_overrides)
                    )
        elif key in config1:
            tool_finecode_config1[key].update(value)
        else:
            tool_finecode_config1[key] = value


def add_action_to_config_if_new(
    raw_config: dict[str, Any], action: domain.Action
) -> None:
    # adds action to raw config if it is not defined yet. Existing action will be not
    # overwritten
    tool_config = add_or_get_dict_key_value(raw_config, "tool", {})
    finecode_config = add_or_get_dict_key_value(tool_config, "finecode", {})
    action_config = add_or_get_dict_key_value(finecode_config, "action", {})
    if action.name not in action_config:
        action_raw_dict = {
            "source": action.source,
            "handlers": [handler_to_dict(handler) for handler in action.handlers],
        }
        action_config[action.name] = action_raw_dict

    # example of action definition:
    # [tool.finecode.action.text_document_inlay_hint]
    # source = "fine_inlay_hints.TextDocumentInlayHintAction"
    # handlers = [
    #     { name = 'module_exports_inlay_hint', source = 'fine_python_module_exports.extension.get_document_inlay_hints', env = "dev_no_runtime", dependencies = [
    #         "fine_python_module_exports @ git+https://github.com/finecode-dev/finecode.git#subdirectory=extensions/fine_python_module_exports",
    #     ] },
    # ]


def add_or_get_dict_key_value(
    dict_obj: dict[str, Any], key: str, default_value: Any
) -> Any:
    if key not in dict_obj:
        value = default_value
        dict_obj[key] = value
    else:
        value = dict_obj[key]

    return value


def handler_to_dict(handler: domain.ActionHandler) -> dict[str, str | list[str]]:
    return {
        "name": handler.name,
        "source": handler.source,
        "env": handler.env,
        "dependencies": handler.dependencies,
    }


def add_runtime_dependency_group_if_new(project_config: dict[str, Any]) -> None:
    runtime_dependencies = project_config.get("project", {}).get("dependencies", [])

    # add root package to runtime env if it is not there yet. It is done here and not
    # in package installer, because runtime deps group can be included in other groups
    # and root package should be installed in them as well
    root_package_name = project_config.get("project", {}).get("name", None)
    if root_package_name is None:
        raise config_models.ConfigurationError("project.name not found in config")
    root_package_in_runtime_deps = any(
        dep
        for dep in runtime_dependencies
        if get_dependency_name(dep) == root_package_name
    )
    if not root_package_in_runtime_deps:
        runtime_dependencies.insert(0, root_package_name)

        # make editable. Example:
        # [tool.finecode.env.runtime.dependencies]
        # package_name = { path = "./", editable = true }
        if "tool" not in project_config:
            project_config["tool"] = {}
        tool_config = project_config["tool"]
        if "finecode" not in tool_config:
            tool_config["finecode"] = {}
        finecode_config = tool_config["finecode"]
        if "env" not in finecode_config:
            finecode_config["env"] = {}
        finecode_env_config = finecode_config["env"]
        if "runtime" not in finecode_env_config:
            finecode_env_config["runtime"] = {}
        runtime_env_config = finecode_env_config["runtime"]
        if "dependencies" not in runtime_env_config:
            runtime_env_config["dependencies"] = {}
        runtime_env_deps = runtime_env_config["dependencies"]
        if root_package_name not in runtime_env_deps:
            runtime_env_deps[root_package_name] = {"path": "./", "editable": True}

    deps_groups = add_or_get_dict_key_value(project_config, "dependency-groups", {})
    if "runtime" not in deps_groups:
        deps_groups["runtime"] = runtime_dependencies


def _structure_actions(
    actions_raw: dict[str, Any],
) -> dict[str, config_models.ActionDefinition]:
    actions: dict[str, config_models.ActionDefinition] = {}
    for action_name, action_def_raw in actions_raw.items():
        try:
            actions[action_name] = _converter.structure(
                action_def_raw, config_models.ActionDefinition
            )
        except cattrs.ClassValidationError as exception:
            errors = "\n  ".join(cattrs.transform_error(exception))
            raise config_models.ConfigurationError(
                f"Invalid configuration for action '{action_name}':\n  {errors}"
            ) from exception
    return actions


def _structure_services(
    services_raw: list[Any],
) -> list[config_models.ServiceDefinition]:
    services: list[config_models.ServiceDefinition] = []
    for i, service_def_raw in enumerate(services_raw):
        try:
            services.append(
                _converter.structure(service_def_raw, config_models.ServiceDefinition)
            )
        except cattrs.ClassValidationError as exception:
            errors = "\n  ".join(cattrs.transform_error(exception))
            raise config_models.ConfigurationError(
                f"Invalid configuration for service at index {i}:\n  {errors}"
            ) from exception
    return services


def merge_handlers_dependencies_into_groups(
    actions: dict[str, config_models.ActionDefinition],
    deps_groups: dict[str, list[Any]],
) -> None:
    for action in actions.values():
        for handler in action.handlers:
            if not handler.env:
                continue
            if handler.env not in deps_groups:
                deps_groups[handler.env] = []
            deps_groups[handler.env] += handler.dependencies


def merge_services_dependencies_into_groups(
    services: list[config_models.ServiceDefinition],
    deps_groups: dict[str, list[Any]],
) -> None:
    for service in services:
        # A config-only entry declares neither an implementation nor an env, so
        # there is nothing to install for it (ADR-0070).
        if service.env is None:
            continue
        if service.env not in deps_groups:
            deps_groups[service.env] = []
        deps_groups[service.env] += service.dependencies


def _deduplicate_deps_groups(deps_groups: dict[str, list[Any]]) -> None:
    # dependency list can contain not only strings, but also dicts like
    # `{ 'include-group': 'runtime' }` which are not hashable, so use list-based dedup
    for group_name in deps_groups:  # noqa: PLC0206
        unique_deps: list[Any] = []
        for dep in deps_groups[group_name]:
            if dep not in unique_deps:
                unique_deps.append(dep)
        deps_groups[group_name] = unique_deps


def _rewrite_spec_with_extras(spec: str, selected_extras: list[str]) -> str:
    name = get_dependency_name(spec)
    rest = spec[len(name) :]
    existing: list[str] = []
    version_or_marker = rest
    if rest.startswith("["):
        closing = rest.index("]")
        existing = sorted(
            {extra.strip() for extra in rest[1:closing].split(",") if extra.strip()}
        )
        version_or_marker = rest[closing + 1 :]
    merged = sorted(set(existing) | set(selected_extras))
    return f"{name}[{','.join(merged)}]{version_or_marker}"


def _apply_extra_selection_to_dependency_groups(
    deps_groups: dict[str, list[Any]],
    selection: dict[str, list[str]],
) -> None:
    if not selection:
        return
    for group_name, packages in deps_groups.items():
        rewritten: list[Any] = []
        for spec in packages:
            if isinstance(spec, str):
                name = get_dependency_name(spec)
                selected = selection.get(canonicalize_name(name))
                if selected:
                    spec = _rewrite_spec_with_extras(spec, selected)
            rewritten.append(spec)
        deps_groups[group_name] = rewritten


def resolve_interpreter_matrices(project_config: dict[str, Any]) -> None:
    """Expand interpreter-matrix matrix environments into concrete per-interpreter envs.

    Per ADR-0047, an env declaring `interpreters` on
    `[tool.finecode.env.<name>]` is a *matrix environment*. This expands each matrix environment
    in place into one concrete env per interpreter
    (`<name>-<impl>-<version>`), rewrites every handler `env` reference
    from the matrix environment to its concrete children, replicates every service
    bound to the matrix environment into one service per concrete child, and gives
    each concrete child a copy of the matrix environment's dependency-groups entry
    and env-table settings (minus `interpreters`, plus a singular
    `interpreter` identity and a `MATRIX_ENV_KEY` entry naming the matrix
    environment). A project with no `interpreters` axis
    anywhere is left unchanged (PRD-0003 R7). Generated child names are
    checked for PEP 735 validity and collisions.

    Raises:
        ConfigurationError: An interpreter string is malformed, an
            action mixes matrix environment and single-interpreter handlers, or a
            matrixed action's matrix environments declare unequal interpreter
            sets. [wraps InvalidInterpreterError / MixedMatrixError /
            MatrixSetMismatchError / ConcreteEnvNameError from interpreter_matrix]
    """
    finecode_section = project_config.get("tool", {}).get("finecode", {})
    env_table: dict[str, Any] = finecode_section.get("env", {})
    actions_raw: dict[str, Any] = finecode_section.get("action", {})

    if not any(
        isinstance(env_raw, dict) and "interpreters" in env_raw
        for env_raw in env_table.values()
    ):
        return

    actions = _structure_actions(actions_raw)
    handler_refs = [
        interpreter_matrix.HandlerRef(
            action=action_name, name=handler.name, env=handler.env
        )
        for action_name, action in actions.items()
        for handler in action.handlers
        if handler.env
    ]

    # Deterministic order: env table order first, then any env named
    # only by a handler (not declared in the env table at all).
    env_names: list[str] = list(env_table.keys())
    for ref in handler_refs:
        if ref.env not in env_names:
            env_names.append(ref.env)

    try:
        env_specs = [
            interpreter_matrix.EnvSpec(
                name=env_name,
                interpreters=(
                    [
                        interpreter_matrix.parse_interpreter(value)
                        for value in env_table[env_name]["interpreters"]
                    ]
                    if env_name in env_table and "interpreters" in env_table[env_name]
                    else None
                ),
            )
            for env_name in env_names
        ]
        interpreter_matrix.validate(env_specs, handler_refs)
        expansion = interpreter_matrix.expand(env_specs, handler_refs)
        declared_names = list(env_names) + list(
            project_config.get("dependency-groups", {}).keys()
        )
        interpreter_matrix.check_concrete_env_names(expansion, declared_names)
    except (
        interpreter_matrix.InvalidInterpreterError,
        interpreter_matrix.MixedMatrixError,
        interpreter_matrix.MatrixSetMismatchError,
        interpreter_matrix.ConcreteEnvNameError,
    ) as exception:
        raise config_models.ConfigurationError(
            f"Invalid interpreter matrix configuration: {exception}"
        ) from exception

    deps_groups: dict[str, list[Any]] = project_config.setdefault(
        "dependency-groups", {}
    )

    # Materialize each concrete child's env-table entry and dependency
    # group from its matrix environment, before the matrix environment entries are dropped.
    for concrete_env in expansion.concrete_envs:
        if concrete_env.interpreter is None:
            continue
        assert concrete_env.matrix_env is not None
        matrix_env_name = concrete_env.matrix_env
        child_raw = copy.deepcopy(env_table[matrix_env_name])
        child_raw.pop("interpreters", None)
        child_raw["interpreter"] = concrete_env.interpreter.canonical
        child_raw[interpreter_matrix.MATRIX_ENV_KEY] = matrix_env_name
        env_table[concrete_env.name] = child_raw
        deps_groups[concrete_env.name] = copy.deepcopy(
            deps_groups.get(matrix_env_name, [])
        )

    # The matrix environment is gone after expansion — env discovery,
    # prepare-envs, and handler dispatch downstream must see only
    # concrete envs (ADR-0047).
    for matrix_env_name in expansion.matrix_environments:
        env_table.pop(matrix_env_name, None)
        deps_groups.pop(matrix_env_name, None)

    # Rewrite handler env references using the expansion's rewritten
    # refs. Grouping by (action, handler name) relies on handler names
    # being unique within one action's handler list (existing
    # convention; see domain.ActionHandler docstring). By this point in
    # read_project_config every action's "handlers" is already a plain
    # list of dicts — merge_projects_configs normalizes the dict-keyed
    # [tool.finecode.action.X.handlers.<name>] authoring shorthand into
    # list form for every action it merges (including the project's own
    # pyproject.toml, which always passes through it), so no dict-keyed
    # form can reach this point.
    target_envs_by_handler: dict[tuple[str, str], list[str]] = {}
    for ref in expansion.handlers:
        target_envs_by_handler.setdefault((ref.action, ref.name), []).append(ref.env)

    for action_name, action_raw in actions_raw.items():
        if "handlers" not in action_raw:
            continue
        new_handlers_raw: list[dict[str, Any]] = []
        for handler_raw in action_raw["handlers"]:
            target_envs = target_envs_by_handler.get(
                (action_name, handler_raw.get("name")),
                [handler_raw.get("env", "")],
            )
            for target_env in target_envs:
                child_handler_raw = copy.deepcopy(handler_raw)
                child_handler_raw["env"] = target_env
                new_handlers_raw.append(child_handler_raw)
        action_raw["handlers"] = new_handlers_raw

    # Services are per-ER singletons that matrixed handlers in the same
    # env inject; a service bound to a matrix environment must exist in every
    # concrete child (ADR-0047 does not define a service-level
    # no-mixing/set-equality rule — that pair of validations is scoped
    # to actions — but expansion itself is a property of the env, so it
    # applies here the same as for handlers). [[tool.finecode.service]]
    # is always a plain list of dicts (see merge_projects_configs's
    # "service" branch, which merges by "interface" but never accepts a
    # dict-keyed shorthand), so no normalization concern applies here.
    if "service" in finecode_section:
        new_services_raw: list[dict[str, Any]] = []
        for service_raw in finecode_section["service"]:
            matrix_env_name = service_raw.get("env")
            if matrix_env_name in expansion.matrix_environments:
                for interpreter in expansion.matrix_environments[matrix_env_name]:
                    concrete_name = interpreter_matrix.concrete_env_name(
                        matrix_env_name, interpreter
                    )
                    child_service_raw = copy.deepcopy(service_raw)
                    child_service_raw["env"] = concrete_name
                    new_services_raw.append(child_service_raw)
            else:
                new_services_raw.append(service_raw)
        finecode_section["service"] = new_services_raw


def resolve_workspace_packages(
    ws_context: context.WorkspaceContext,
) -> dict[str, Path]:
    """Resolve workspace packages from finecode-workspace.toml.

    Returns the union of:
      - Every discovered project's [project].name → project directory,
        unless [workspace.workspace_packages].all_projects is False. The
        default is True, so a workspace with no finecode-workspace.toml (or no
        ``[workspace.workspace_packages]`` table) treats every project as a
        workspace package.
      - Each [workspace.workspace_packages].extra entry, validated.

    Raises:
        ConfigurationError: an ``extra`` entry is missing, malformed, or two
            different paths resolve to the same package name, or a config
            file cannot be read or is not valid TOML.
    """
    if not ws_context.ws_dirs_paths:
        return {}

    ws_root = ws_context.ws_dirs_paths[0]
    ws_config_path = ws_root / "finecode-workspace.toml"
    if ws_config_path.exists():
        try:
            with open(ws_config_path, "rb") as f:
                ws_config = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise config_models.ConfigurationError(
                f"Failed to parse {ws_config_path}: {e}"
            ) from e
        except OSError as e:
            raise config_models.ConfigurationError(
                f"Failed to read {ws_config_path}: {e}"
            ) from e
    else:
        ws_config = {}

    workspace_table = ws_config.get("workspace", {})
    packages_table = workspace_table.get("workspace_packages", {})
    all_projects: bool = packages_table.get("all_projects", True)
    explicit_paths: list[str] = packages_table.get("extra", [])

    result: dict[str, Path] = {}

    if all_projects:
        for project in ws_context.ws_projects.values():
            if project.name is None:
                continue
            result[project.name] = project.dir_path

    for raw_entry in explicit_paths:
        entry_path = Path(raw_entry)
        if not entry_path.is_absolute():
            entry_path = (ws_root / entry_path).resolve()
        if not entry_path.exists():
            raise config_models.ConfigurationError(
                f"[workspace.workspace_packages].extra entry '{raw_entry}' does not exist: {entry_path}"
            )
        pyproject_path = entry_path / "pyproject.toml"
        if not pyproject_path.exists():
            raise config_models.ConfigurationError(
                f"[workspace.workspace_packages].extra entry '{raw_entry}' has no pyproject.toml: {entry_path}"
            )
        try:
            with open(pyproject_path, "rb") as f:
                entry_toml = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise config_models.ConfigurationError(
                f"Failed to parse {pyproject_path}: {e}"
            ) from e
        except OSError as e:
            raise config_models.ConfigurationError(
                f"Failed to read {pyproject_path}: {e}"
            ) from e
        pkg_name = entry_toml.get("project", {}).get("name")
        if pkg_name is None:
            raise config_models.ConfigurationError(
                f"[workspace.workspace_packages].extra entry '{raw_entry}' has no [project].name: {entry_path}"
            )
        if pkg_name in result:
            if result[pkg_name] != entry_path:
                raise config_models.ConfigurationError(
                    f"[workspace.workspace_packages].extra: package '{pkg_name}' resolves to two different paths: "
                    f"'{result[pkg_name]}' and '{entry_path}'"
                )
            # same name + same path → silent de-dup
        else:
            result[pkg_name] = entry_path

    return result


def resolve_workspace_packages_install_mode(
    ws_context: context.WorkspaceContext, dev_env: str
) -> Literal["editable", "wheel"]:
    """Resolve how workspace packages are installed for the active dev-env.

    Precedence: an exact ``dev_env`` key in
    ``[workspace.workspace_packages_install]``, then the ``ci`` bucket when
    ``dev_env == "ci"`` (else the ``local`` bucket), then the bucket default:
    ``"wheel"`` for ``ci`` and ``"editable"`` otherwise. The defaults are
    active even with no ``finecode-workspace.toml``.

    Raises:
        ConfigurationError: a configured value is not ``"editable"`` or
            ``"wheel"``, or the config file cannot be read or is not valid
            TOML.
    """
    bucket = "ci" if dev_env == "ci" else "local"
    default: Literal["editable", "wheel"] = "wheel" if bucket == "ci" else "editable"

    if not ws_context.ws_dirs_paths:
        return default

    ws_root = ws_context.ws_dirs_paths[0]
    ws_config_path = ws_root / "finecode-workspace.toml"
    if not ws_config_path.exists():
        return default

    try:
        with open(ws_config_path, "rb") as f:
            ws_config = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise config_models.ConfigurationError(
            f"Failed to parse {ws_config_path}: {e}"
        ) from e
    except OSError as e:
        raise config_models.ConfigurationError(
            f"Failed to read {ws_config_path}: {e}"
        ) from e

    workspace_table = ws_config.get("workspace", {})
    install_table = workspace_table.get("workspace_packages_install", {})

    for key, value in install_table.items():
        if key == "exclude":
            continue
        if value not in ("editable", "wheel"):
            raise config_models.ConfigurationError(
                f"[workspace.workspace_packages_install].{key} must be 'editable' or 'wheel', got {value!r}"
            )

    for key in (dev_env, bucket):
        if key in install_table:
            return install_table[key]
    return default


def resolve_workspace_packages_install_exclude(
    ws_context: context.WorkspaceContext,
) -> list[str]:
    """Return the packages the wheelhouse build must skip.

    ``[workspace.workspace_packages_install].exclude`` keeps a package editable
    in every env and omits it from the wheelhouse. It is the explicit escape
    hatch for a package no builder can turn into a wheel.

    Raises:
        ConfigurationError: the config file cannot be read or is not valid
            TOML, or the exclude value is not a list of package names.
    """
    if not ws_context.ws_dirs_paths:
        return []

    ws_root = ws_context.ws_dirs_paths[0]
    ws_config_path = ws_root / "finecode-workspace.toml"
    if not ws_config_path.exists():
        return []

    try:
        with open(ws_config_path, "rb") as f:
            ws_config = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise config_models.ConfigurationError(
            f"Failed to parse {ws_config_path}: {e}"
        ) from e
    except OSError as e:
        raise config_models.ConfigurationError(
            f"Failed to read {ws_config_path}: {e}"
        ) from e

    install_table = ws_config.get("workspace", {}).get("workspace_packages_install", {})
    excluded = install_table.get("exclude", [])
    if not isinstance(excluded, list) or not all(
        isinstance(entry, str) for entry in excluded
    ):
        raise config_models.ConfigurationError(
            "[workspace.workspace_packages_install].exclude must be a list of package names"
        )
    return list(excluded)


def read_workspace_extra_selection(
    ws_context: context.WorkspaceContext,
) -> dict[str, list[str]]:
    """Read and validate the gitignored ``finecode-workspace-user.toml``.

    The file may contain an ``extras`` table mapping package names to the
    extras they select, plus ``environment`` and ``installations`` tables
    that apply only in a managed workspace. ``environment`` and
    ``installations`` are accepted without validation here; the workspace
    environment builder validates them.
    Keys are canonicalized (PEP 503), and each selected
    extra is checked against the package's declared
    ``[project.optional-dependencies]`` when the package is workspace-resident;
    selections for packages not in the workspace are left alone (they may be
    installed from an index). The result is memoised on the workspace context.

    Raises:
        ConfigurationError: the file is malformed, contains a key other than
            ``extras``, ``environment`` or ``installations``, has a non-list
            extras value, or selects an extra a workspace package does not
            declare.
    """
    if ws_context.ws_extra_selection:
        return ws_context.ws_extra_selection
    if not ws_context.ws_dirs_paths:
        return {}

    ws_root = ws_context.ws_dirs_paths[0]
    selection_path = ws_root / "finecode-workspace-user.toml"
    if not selection_path.exists():
        return {}

    try:
        with open(selection_path, "rb") as f:
            raw = dict(tomllib.load(f))
    except Exception as e:
        raise config_models.ConfigurationError(
            f"Failed to parse {selection_path}: {e}"
        ) from e

    for key in raw:
        if key not in ("extras", "environment", "installations"):
            raise config_models.ConfigurationError(
                f"Unknown key '{key}' in {selection_path}; only 'extras', 'environment' and 'installations' are allowed."
            )

    extras_raw = raw.get("extras", {})
    if not isinstance(extras_raw, dict):
        raise config_models.ConfigurationError(
            f"The 'extras' table in {selection_path} must be a TOML table."
        )

    selection: dict[str, list[str]] = {}
    for package, extras in extras_raw.items():
        if not isinstance(extras, list):
            raise config_models.ConfigurationError(
                f"extras for package '{package}' in {selection_path} must be a list."
            )
        selection[canonicalize_name(package)] = [str(extra) for extra in extras]

    _validate_selection_against_declared_extras(ws_context, selection_path, selection)

    ws_context.ws_extra_selection = selection
    return selection


def _validate_selection_against_declared_extras(
    ws_context: context.WorkspaceContext,
    selection_path: Path,
    selection: dict[str, list[str]],
) -> None:
    projects_by_name = {
        canonicalize_name(project.name): project
        for project in ws_context.ws_projects.values()
        if project.name is not None
    }
    for package, selected_extras in selection.items():
        project = projects_by_name.get(package)
        if project is None:
            continue
        try:
            with open(project.def_path, "rb") as f:
                project_toml = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise config_models.ConfigurationError(
                f"Failed to parse {project.def_path}: {e}"
            ) from e
        except OSError as e:
            raise config_models.ConfigurationError(
                f"Failed to read {project.def_path}: {e}"
            ) from e
        declared = project_toml.get("project", {}).get("optional-dependencies", {})
        unknown = [extra for extra in selected_extras if extra not in declared]
        if unknown:
            raise config_models.ConfigurationError(
                f"Unknown extra(s) {', '.join(unknown)} for package '{package}' in "
                f"{selection_path}. Declared extras: {sorted(declared)}"
            )


def add_extension_runner_to_dependencies(project_config: dict[str, Any]) -> None:
    try:
        deps_groups = project_config["dependency-groups"]
    except KeyError:
        return

    try:
        finecode_version = metadata.version("finecode")
    except metadata.PackageNotFoundError:
        # In editable/source-run setups package metadata for "finecode" may be
        # unavailable (e.g. uv + python -m finecode). Fall back to source version.
        try:
            from finecode._version import version as finecode_version
        except Exception:  # noqa: BLE001
            # TODO: raise an error?
            logger.warning(
                "Could not resolve finecode version from package metadata or source; "
                "skip automatic finecode_extension_runner pin injection"
            )
            return

    injected_groups: list[str] = []
    for group_name, group_packages in deps_groups.items():
        if group_name == "dev_workspace" or group_name == "runtime":
            # - skip `dev_workspace` because it contains finecode already
            # - skip `runtime` because FineCode doesn't start runner in runtime env, all
            # development-related processes happen in `dev` env.
            continue

        group_packages.append(f"finecode_extension_runner == {finecode_version}")
        injected_groups.append(group_name)
    if injected_groups:
        logger.trace(
            f"Injected finecode_extension_runner == {finecode_version} into groups: {injected_groups}"
        )
