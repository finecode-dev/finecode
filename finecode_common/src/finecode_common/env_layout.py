"""Managed environment layout resolver.

Stdlib only. Importable on Python >= 3.8: no third-party imports, no
``tomllib`` import at module top level (it only exists on 3.11+), and no
syntax newer than 3.8 (``ast.parse(feature_version=(3, 8))`` must succeed).

The workspace declares itself managed with two files:

- layout file: ``<L>/finecode/<ws>/finecode-layout.toml``
- managed flag: ``<source>/.git/finecode/managed-workspace.toml``

Without either file nothing changes (unmanaged).
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, TypedDict

__all__ = [
    "AdoptionStepHint",
    "DeclarationRefused",
    "LayoutFileDoc",
    "ManagedFlagDoc",
    "ManagedLayout",
    "RefusalCase",
    "env_address",
    "find_layout",
    "refuse_in_source_interpreter",
]

RefusalCase = Literal[
    "flag-without-layout",
    "layout-without-flag",
    "declaration-mismatch",
    "git-not-directory",
    "envs-root-out-of-bounds",
    "layout-malformed",
    "seen-at-other-path",
    "in-source-environments",
    "in-source-interpreter",
    "python-too-old",
]

# Kept for import compatibility with the plan's declared records; adoption
# steps live in scripts/adopt_managed_layout.py.
AdoptionStepHint = str


class LayoutFileDoc(TypedDict):
    format_version: int
    source_root: str
    envs_root: str
    mounted_at: str


class ManagedFlagDoc(TypedDict):
    format_version: int
    layout_file: str


@dataclass(frozen=True)
class ManagedLayout:
    source_root: Path
    layout_file: Path
    envs_root: Path
    mounted_at: Path


class DeclarationRefused(Exception):
    """A managed-workspace declaration is broken or refuses this process.

    Never a ``ValueError``/``OSError`` subclass: the WM translates
    ``ValueError`` into NO_VENV/auto-repair, which must not run on refusal.
    """

    def __init__(self, case: RefusalCase, message: str) -> None:
        super().__init__(message)
        self.case = case
        self.message = message


_LAYOUT_ALLOWED_KEYS = frozenset(
    ["format_version", "source_root", "envs_root", "mounted_at"]
)
_FLAG_ALLOWED_KEYS = frozenset(["format_version", "layout_file"])


def _load_tomllib(involved: str) -> ModuleType:
    """Return the ``tomllib`` module, or refuse as ``python-too-old``.

    ``tomllib`` ships with Python 3.11+. Its absence is how an older
    interpreter is detected: a version comparison would be statically
    unreachable on current interpreters, while the import attempt below
    stays reachable everywhere and refuses exactly where parsing is
    impossible.
    """
    try:
        import tomllib  # noqa: PLC0415 - tomllib exists only on 3.11+; a top-level import would break the python-too-old refusal on older interpreters
    except ImportError:
        running = f"{sys.version_info[0]}.{sys.version_info[1]}"
        raise DeclarationRefused(
            "python-too-old",
            f"managed workspace declaration at {involved} requires "
            f"Python >= 3.11; running {running}",
        ) from None
    return tomllib


def _read_toml_mapping(path: Path) -> dict[str, Any]:
    tomllib = _load_tomllib(str(path))
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        raise DeclarationRefused(
            "layout-malformed", f"declaration file is missing: {path}"
        ) from None
    except OSError as exc:
        raise DeclarationRefused(
            "layout-malformed",
            f"cannot read declaration file {path}: {exc}",
        ) from exc
    except ValueError as exc:
        raise DeclarationRefused(
            "layout-malformed",
            f"cannot parse declaration file {path}: {exc}",
        ) from exc
    if not isinstance(data, dict):
        raise DeclarationRefused(
            "layout-malformed",
            f"declaration file {path} must hold a TOML table",
        )
    return data


def _load_layout_doc(path: Path) -> LayoutFileDoc:
    data = _read_toml_mapping(path)
    keys = set(data.keys())
    if keys != _LAYOUT_ALLOWED_KEYS or data.get("format_version") != 1:
        raise DeclarationRefused(
            "layout-malformed",
            f"layout file {path} must hold exactly keys "
            f"{sorted(_LAYOUT_ALLOWED_KEYS)} with format_version = 1; "
            f"found keys {sorted(keys)}",
        )
    raw_source = data.get("source_root")
    raw_envs = data.get("envs_root")
    raw_mounted = data.get("mounted_at")
    if not isinstance(raw_source, str) or not raw_source:
        raise DeclarationRefused(
            "layout-malformed",
            f"layout file {path}: 'source_root' must be a non-empty string",
        )
    if not isinstance(raw_envs, str) or not raw_envs:
        raise DeclarationRefused(
            "layout-malformed",
            f"layout file {path}: 'envs_root' must be a non-empty string",
        )
    if not isinstance(raw_mounted, str) or not raw_mounted:
        raise DeclarationRefused(
            "layout-malformed",
            f"layout file {path}: 'mounted_at' must be a non-empty string",
        )
    return LayoutFileDoc(
        format_version=1,
        source_root=raw_source,
        envs_root=raw_envs,
        mounted_at=raw_mounted,
    )


def _load_flag_doc(path: Path) -> ManagedFlagDoc:
    data = _read_toml_mapping(path)
    keys = set(data.keys())
    if keys != _FLAG_ALLOWED_KEYS or data.get("format_version") != 1:
        raise DeclarationRefused(
            "layout-malformed",
            f"managed flag {path} must hold exactly keys "
            f"{sorted(_FLAG_ALLOWED_KEYS)} with format_version = 1; "
            f"found keys {sorted(keys)}",
        )
    raw_layout = data.get("layout_file")
    if not isinstance(raw_layout, str) or not raw_layout:
        raise DeclarationRefused(
            "layout-malformed",
            f"managed flag {path}: 'layout_file' must be a non-empty string",
        )
    return ManagedFlagDoc(format_version=1, layout_file=raw_layout)


def _is_within(child: Path, parent: Path) -> bool:
    try:
        _ = child.relative_to(parent)
    except ValueError:
        return False
    return True


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _real(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def find_layout(start: Path) -> ManagedLayout | None:
    """Resolve the managed layout declaring ``start``, or ``None`` unmanaged."""
    start_path = Path(start)
    try:
        start_real = start_path.resolve()
    except OSError:
        start_real = start_path.absolute()
    ancestors: list[Path] = [start_real]
    ancestors.extend(start_real.parents)

    flag_anchor: Path | None = None
    flag_file: Path | None = None
    for ancestor in ancestors:
        candidate = ancestor / ".git" / "finecode" / "managed-workspace.toml"
        if _safe_is_file(candidate):
            flag_anchor = ancestor
            flag_file = candidate
            break

    layout_candidates: list[Path] = []
    for ancestor in ancestors:
        candidate = ancestor / "finecode-layout.toml"
        if _safe_is_file(candidate):
            layout_candidates.append(ancestor)

    if flag_anchor is None and not layout_candidates:
        return None

    if flag_file is not None:
        _ = _load_tomllib(str(flag_file))
    elif layout_candidates:
        _ = _load_tomllib(str(layout_candidates[0] / "finecode-layout.toml"))

    if flag_anchor is None:
        only = layout_candidates[0] / "finecode-layout.toml"
        raise DeclarationRefused(
            "layout-without-flag",
            f"layout file {only} exists but no managed flag "
            f"(.git/finecode/managed-workspace.toml) declares it for {start_path}",
        )

    # Find the first layout file whose declared source root contains start.
    wrapper_dir: Path | None = None
    wrapper_file: Path | None = None
    layout_doc: LayoutFileDoc | None = None
    for ancestor in ancestors:
        candidate = ancestor / "finecode-layout.toml"
        if not _safe_is_file(candidate):
            continue
        doc = _load_layout_doc(candidate)
        wrapper_real = _real(ancestor)
        source_real = _real(ancestor.joinpath(doc["source_root"]))
        if start_real == source_real or _is_within(start_real, source_real):
            wrapper_dir = wrapper_real
            wrapper_file = _real(candidate)
            layout_doc = doc
            break
    if wrapper_dir is None or wrapper_file is None or layout_doc is None:
        # Layout files exist but none claims start; from start's view
        # the flag has no layout.
        if layout_candidates:
            raise DeclarationRefused(
                "flag-without-layout",
                f"managed flag {flag_file} declares no layout containing "
                f"{start_path}; nearest layout dir {layout_candidates[0]}",
            )
        raise DeclarationRefused(
            "flag-without-layout",
            f"managed flag {flag_file} exists but no finecode-layout.toml "
            f"was found above {start_path}",
        )

    assert flag_anchor is not None and flag_file is not None
    flag_anchor_real = _real(flag_anchor)
    flag_doc = _load_flag_doc(_real(flag_file))
    claimed_layout_real = _real(flag_anchor_real.joinpath(flag_doc["layout_file"]))
    if claimed_layout_real != wrapper_file:
        raise DeclarationRefused(
            "declaration-mismatch",
            f"managed flag {flag_file} points at {claimed_layout_real} but "
            f"the layout file found is {wrapper_file}; source {flag_anchor}",
        )
    source_real = _real(wrapper_dir.joinpath(layout_doc["source_root"]))
    if source_real != flag_anchor_real:
        raise DeclarationRefused(
            "declaration-mismatch",
            f"layout file {wrapper_file} declares source_root "
            f"'{layout_doc['source_root']}' (resolving to {source_real}) "
            f"but the managed flag lives in {flag_anchor}",
        )

    git_dir = source_real / ".git"
    try:
        git_is_dir = git_dir.is_dir()
    except OSError:
        git_is_dir = False
    if not git_is_dir:
        raise DeclarationRefused(
            "git-not-directory",
            f"managed source root {source_real} has no .git directory at {git_dir}",
        )

    wrapper_real = _real(wrapper_dir)
    envs_lexical = wrapper_real.joinpath(layout_doc["envs_root"])
    try:
        envs_real = envs_lexical.resolve()
    except OSError:
        envs_real = envs_lexical.absolute()
    if envs_real != wrapper_real and not _is_within(envs_real, wrapper_real):
        raise DeclarationRefused(
            "envs-root-out-of-bounds",
            f"layout file {wrapper_file}: envs_root '{layout_doc['envs_root']}' "
            f"(resolving to {envs_real}) is not inside the layout "
            f"directory {wrapper_real}",
        )
    if (
        envs_real == source_real
        or _is_within(envs_real, source_real)
        or _is_within(source_real, envs_real)
    ):
        raise DeclarationRefused(
            "envs-root-out-of-bounds",
            f"layout file {wrapper_file}: envs_root '{layout_doc['envs_root']}' "
            f"(resolving to {envs_real}) must not equal, contain, or lie "
            f"inside the source root {source_real}",
        )

    mounted_at = Path(layout_doc["mounted_at"])
    if wrapper_real != mounted_at:
        raise DeclarationRefused(
            "seen-at-other-path",
            f"layout directory is at {wrapper_real} but the layout file "
            f"declares mounted_at {mounted_at}; open the checkout at the "
            "recorded path",
        )

    return ManagedLayout(
        source_root=source_real,
        layout_file=wrapper_file,
        envs_root=envs_lexical,
        mounted_at=mounted_at,
    )


def env_address(project_dir: Path, env_name: str) -> Path:
    """Return the environment directory for ``project_dir``/``env_name``."""
    project_path = Path(project_dir)
    layout = find_layout(project_path)
    if layout is None:
        return project_path / ".venvs" / env_name
    in_source = project_path / ".venvs"
    try:
        in_source_exists = in_source.exists()
    except OSError:
        in_source_exists = False
    if in_source_exists:
        raise DeclarationRefused(
            "in-source-environments",
            f"project {project_path} holds an in-source environment at "
            f"{in_source}; managed environments live under {layout.envs_root}",
        )
    try:
        project_real = project_path.resolve()
    except OSError:
        project_real = project_path.absolute()
    try:
        rel = project_real.relative_to(layout.source_root)
    except ValueError:
        raise DeclarationRefused(
            "declaration-mismatch",
            f"project {project_path} is not inside the managed source root "
            f"{layout.source_root}",
        ) from None
    if str(rel) == ".":
        return layout.envs_root / ".venvs" / env_name
    return layout.envs_root / rel / ".venvs" / env_name


def refuse_in_source_interpreter(prefix: Path) -> None:
    """Refuse when ``sys.prefix`` sits inside a managed source root."""
    try:
        layout = find_layout(Path(prefix))
    except DeclarationRefused as exc:
        # No managed flag above the prefix, so it is in no managed source
        # root. This is where the managed env address itself lives: under the
        # layout dir, beside the source root.
        if exc.case == "layout-without-flag":
            return
        raise
    if layout is not None:
        raise DeclarationRefused(
            "in-source-interpreter",
            f"interpreter at {prefix} sits inside the managed source root "
            f"{layout.source_root}; use the managed environment address "
            f"under {layout.envs_root}",
        )
