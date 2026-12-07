"""Defined workspace environment settings reader (stdlib + env_layout only)."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

from finecode_common import env_layout

TEMP_DIR_PREFIX = "fc-"

SYSTEM_PATH_DIRS = (
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/sbin",
    "/usr/bin",
    "/sbin",
    "/bin",
)


class WorkspaceEnvironmentRefused(env_layout.DeclarationRefused):
    """A workspace environment setting is missing or invalid."""

    def __init__(self, variable: str, reason: str) -> None:
        super().__init__("workspace-environment", f"{variable}: {reason}")
        self.variable = variable
        self.reason = reason


class InstallationsTableDoc(TypedDict):
    directories: list[str]
    home: str


@dataclass(frozen=True)
class InstallationsRecord:
    directories: tuple[Path, ...]
    home: Path
    record_path: Path


@dataclass(frozen=True)
class WorkspaceSettings:
    environment: Mapping[str, str]
    installations: InstallationsRecord | None
    path: Path


_LOWER_PROXY = frozenset(["http_proxy", "https_proxy", "no_proxy", "all_proxy"])
_UPPER_PROXY = frozenset(["HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY"])
_EXACT_STRINGS = frozenset(
    [
        "LANG",
        "TZ",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "GIT_SSL_CAINFO",
        "FINECODE_OTLP_ENDPOINT",
        "FINECODE_WAL_ENABLED",
        "FINECODE_MAX_CONCURRENT_PROCESSES",
        "FINECODE_ER_LOG_LEVEL",
    ]
)
_WAL_TRUE = frozenset(["1", "true", "yes", "on"])
_WAL_FALSE = frozenset(["0", "false", "no", "off"])
_LEVELS = frozenset(["TRACE", "DEBUG", "INFO", "WARNING", "ERROR"])


def is_configurable_variable(name: str) -> bool:
    if name in _EXACT_STRINGS or name in _UPPER_PROXY or name in _LOWER_PROXY:
        return True
    if len(name) > 3 and name.startswith("LC_"):
        rest = name[3:]
        if rest and all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" for c in rest):
            return True
    if name.startswith("FINECODE_ER_ENV_") and name.endswith("_LOG_LEVEL"):
        return True
    return "_LOG_GROUP_" in name and name.startswith("FINECODE_")


def _real(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def _is_within(child: Path, parent: Path) -> bool:
    try:
        _ = child.relative_to(parent)
    except ValueError:
        return False
    return True


def _refuse_file(path: Path, exc: Exception) -> WorkspaceEnvironmentRefused:
    return WorkspaceEnvironmentRefused(
        "finecode-workspace-user.toml", f"cannot parse {path}: {exc}"
    )


def _validate_environment_value(key: str, value: Any) -> str:
    if key == "FINECODE_WAL_ENABLED":
        if isinstance(value, bool):
            return "1" if value else "0"
        if isinstance(value, int):
            if value in (0, 1):
                return str(value)
            raise WorkspaceEnvironmentRefused(
                key, f"invalid FINECODE_WAL_ENABLED value for {key}"
            )
        if isinstance(value, str) and value.lower() in (_WAL_TRUE | _WAL_FALSE):
            return value
        raise WorkspaceEnvironmentRefused(
            key, f"invalid FINECODE_WAL_ENABLED value for {key}"
        )
    if key == "FINECODE_MAX_CONCURRENT_PROCESSES":
        if isinstance(value, bool):
            raise WorkspaceEnvironmentRefused(
                key, f"invalid FINECODE_MAX_CONCURRENT_PROCESSES value for {key}"
            )
        if isinstance(value, int):
            if value >= 1:
                return str(value)
            raise WorkspaceEnvironmentRefused(
                key, f"invalid FINECODE_MAX_CONCURRENT_PROCESSES value for {key}"
            )
        if isinstance(value, str):
            text = value.strip()
            if text.isdigit() and int(text) >= 1:
                return text
            raise WorkspaceEnvironmentRefused(
                key, f"invalid FINECODE_MAX_CONCURRENT_PROCESSES value for {key}"
            )
        raise WorkspaceEnvironmentRefused(
            key, f"invalid FINECODE_MAX_CONCURRENT_PROCESSES value for {key}"
        )
    if key == "FINECODE_OTLP_ENDPOINT":
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
        raise WorkspaceEnvironmentRefused(
            key, f"invalid FINECODE_OTLP_ENDPOINT value for {key}"
        )
    if key == "FINECODE_ER_LOG_LEVEL" or (
        key.startswith("FINECODE_ER_ENV_") and key.endswith("_LOG_LEVEL")
    ):
        if isinstance(value, str) and value.upper() in _LEVELS:
            return value
        raise WorkspaceEnvironmentRefused(key, f"invalid log level value for {key}")
    if "_LOG_GROUP_" in key and key.startswith("FINECODE_"):
        if isinstance(value, str) and value.upper() in _LEVELS:
            return value
        raise WorkspaceEnvironmentRefused(key, f"invalid log level value for {key}")
    if not isinstance(value, str):
        raise WorkspaceEnvironmentRefused(key, f"not configurable: {key}")
    return value


def read_workspace_settings(
    source_root: Path, layout_root: Path
) -> WorkspaceSettings:
    source_root = Path(source_root)
    layout_root = Path(layout_root)
    path = source_root / "finecode-workspace-user.toml"
    try:
        exists = path.is_file()
    except OSError:
        exists = False
    if not exists:
        return WorkspaceSettings(environment={}, installations=None, path=path)
    tomllib = env_layout._load_tomllib(str(path))
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        return WorkspaceSettings(environment={}, installations=None, path=path)
    except (OSError, ValueError) as exc:
        raise _refuse_file(path, exc) from exc
    if not isinstance(data, dict):
        raise _refuse_file(path, ValueError("TOML top level must be a table"))
    env_raw = data.get("environment", {})
    inst_raw = data.get("installations", None)
    if "environment" in data and not isinstance(env_raw, dict):
        raise WorkspaceEnvironmentRefused(
            "environment", f"invalid environment table in {path}"
        )
    environment: dict[str, str] = {}
    if isinstance(env_raw, dict):
        for key, value in env_raw.items():
            if not is_configurable_variable(key):
                raise WorkspaceEnvironmentRefused(key, f"not configurable: {key}")
            environment[key] = _validate_environment_value(key, value)
    installations: InstallationsRecord | None = None
    if inst_raw is not None:
        if not isinstance(inst_raw, dict):
            raise WorkspaceEnvironmentRefused(
                "installations.directories",
                f"invalid installations table in {path}",
            )
        keys = set(inst_raw.keys())
        if keys != {"directories", "home"}:
            if "directories" not in inst_raw:
                raise WorkspaceEnvironmentRefused(
                    "installations.directories",
                    f"installations table in {path} must hold exactly "
                    "keys ['directories', 'home']",
                )
            if "home" not in inst_raw:
                raise WorkspaceEnvironmentRefused(
                    "installations.home",
                    f"installations table in {path} must hold exactly "
                    "keys ['directories', 'home']",
                )
            raise WorkspaceEnvironmentRefused(
                "installations.directories",
                f"installations table in {path} must hold exactly "
                "keys ['directories', 'home']",
            )
        raw_dirs = inst_raw["directories"]
        raw_home = inst_raw["home"]
        if not isinstance(raw_dirs, list) or not all(
            isinstance(item, str) for item in raw_dirs
        ):
            raise WorkspaceEnvironmentRefused(
                "installations.directories",
                f"installations.directories in {path} must be a list of strings",
            )
        if not isinstance(raw_home, str):
            raise WorkspaceEnvironmentRefused(
                "installations.home",
                f"installations.home in {path} must be a string",
            )
        try:
            layout_real = layout_root.resolve()
        except OSError:
            layout_real = layout_root.absolute()
        resolved_dirs: list[Path] = []
        for item in raw_dirs:
            candidate = Path(item)
            if not candidate.is_absolute():
                raise WorkspaceEnvironmentRefused(
                    "installations.directories",
                    f"not absolute: {item}",
                )
            real = _real(candidate)
            if real == layout_real or _is_within(real, layout_real):
                raise WorkspaceEnvironmentRefused(
                    "installations.directories",
                    f"under layout root: {item}",
                )
            resolved_dirs.append(real)
        home_candidate = Path(raw_home)
        if not home_candidate.is_absolute():
            raise WorkspaceEnvironmentRefused(
                "installations.home",
                f"not absolute: {raw_home}",
            )
        home_real = _real(home_candidate)
        if home_real == layout_real or _is_within(home_real, layout_real):
            raise WorkspaceEnvironmentRefused(
                "installations.home",
                f"under layout root: {raw_home}",
            )
        installations = InstallationsRecord(
            directories=tuple(resolved_dirs),
            home=home_real,
            record_path=path,
        )
    return WorkspaceSettings(
        environment=environment, installations=installations, path=path
    )


def temp_dir_name(wrapper: Path) -> str:
    real = _real(Path(wrapper))
    digest = hashlib.sha256(str(real).encode("utf-8")).hexdigest()[:16]
    return f"{TEMP_DIR_PREFIX}{digest}"


def ensure_workspace_temp_dir(
    wrapper: Path, layout_root: Path, *, temp_root: Path = Path("/tmp")
) -> Path:
    temp_root = Path(temp_root)
    path = temp_root / temp_dir_name(wrapper)
    if len(os.fsencode(str(path))) > 40:
        raise WorkspaceEnvironmentRefused(
            "TMPDIR", f"temporary directory path too long: {path}"
        )
    try:
        layout_real = Path(layout_root).resolve()
    except OSError:
        layout_real = Path(layout_root).absolute()
    real = _real(path)
    if real == layout_real or _is_within(real, layout_real):
        raise WorkspaceEnvironmentRefused(
            "TMPDIR", f"temporary directory under layout root: {path}"
        )
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        path.mkdir(mode=0o700, parents=False, exist_ok=False)
        os.chmod(path, 0o700)
        return path
    except OSError as exc:
        raise WorkspaceEnvironmentRefused(
            "TMPDIR", f"cannot stat temporary directory {path}: {exc}"
        ) from exc
    if stat.S_ISLNK(st.st_mode):
        raise WorkspaceEnvironmentRefused(
            "TMPDIR", f"temporary directory is a symlink: {path}"
        )
    if not stat.S_ISDIR(st.st_mode):
        raise WorkspaceEnvironmentRefused(
            "TMPDIR", f"temporary directory is not a directory: {path}"
        )
    try:
        owner = os.geteuid()
    except AttributeError:
        owner = st.st_uid
    if st.st_uid != owner:
        raise WorkspaceEnvironmentRefused(
            "TMPDIR", f"temporary directory not owned by current user: {path}"
        )
    if st.st_mode & 0o077:
        raise WorkspaceEnvironmentRefused(
            "TMPDIR", f"temporary directory has group/other permissions: {path}"
        )
    return path


def build_workspace_environment(
    wrapper: Path, *, temp_root: Path = Path("/tmp")
) -> dict[str, str]:
    ref = env_layout._ref_from_wrapper(Path(wrapper))
    if ref is None:
        raise WorkspaceEnvironmentRefused(
            "wrapper", f"no readable layout for wrapper {wrapper}"
        )
    if ref.layout_root is None:
        raise WorkspaceEnvironmentRefused(
            "UV_CACHE_DIR",
            f"no layout root derivable for wrapper {ref.wrapper}",
        )
    wrapper_real = ref.wrapper
    home = wrapper_real / "home"
    try:
        missing = not os.path.lexists(home)
    except OSError:
        missing = True
    if missing:
        raise WorkspaceEnvironmentRefused(
            "HOME", f"workspace home missing: {home}"
        )
    try:
        is_dir = home.is_dir()
    except OSError as exc:
        raise WorkspaceEnvironmentRefused(
            "HOME", f"workspace home unreadable: {home}"
        ) from exc
    if not is_dir:
        raise WorkspaceEnvironmentRefused(
            "HOME", f"workspace home is not a directory: {home}"
        )
    real_home = _real(home)
    if real_home != wrapper_real and not _is_within(real_home, wrapper_real):
        raise WorkspaceEnvironmentRefused(
            "HOME", f"workspace home escapes wrapper: {home}"
        )
    try:
        writable = os.access(home, os.W_OK)
    except OSError:
        writable = False
    if not writable:
        raise WorkspaceEnvironmentRefused(
            "HOME", f"workspace home not writable: {home}"
        )
    settings = read_workspace_settings(ref.source_root, ref.layout_root)
    if settings.installations is None:
        raise WorkspaceEnvironmentRefused(
            "PATH", f"no installations record in {settings.path}"
        )
    temp_dir = ensure_workspace_temp_dir(
        ref.wrapper, ref.layout_root, temp_root=temp_root
    )
    seen: set[str] = set()
    ordered: list[str] = []

    def _add(value: str) -> None:
        if value not in seen:
            seen.add(value)
            ordered.append(value)

    for directory in settings.installations.directories:
        _add(str(directory))
    _add(str(ref.envs_root / ".venvs" / "dev_workspace" / "bin"))
    for system_dir in SYSTEM_PATH_DIRS:
        _add(system_dir)
    env: dict[str, str] = {
        "HOME": str(home),
        "PATH": ":".join(ordered),
        "TMPDIR": str(temp_dir),
        "UV_CACHE_DIR": str(ref.layout_root / ".shared" / "uv-cache"),
        "UV_PYTHON_INSTALL_DIR": str(ref.layout_root / ".shared" / "uv-python"),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": "ssh -o BatchMode=yes",
        "LANG": "C.UTF-8",
    }
    env.update(settings.environment)
    return env
