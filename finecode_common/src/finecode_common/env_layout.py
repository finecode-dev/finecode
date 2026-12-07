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

import json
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
    "RemovalMarkerDoc",
    "WorkspaceRef",
    "env_address",
    "find_layout",
    "list_workspaces",
    "refuse_in_source_interpreter",
    "refuse_other_workspace",
    "refuse_wm_start_if_removing",
    "workspace_of_interpreter",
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
    "other-workspace",
    "removal-in-progress",
    "workspace-environment",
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


@dataclass(frozen=True)
class WorkspaceRef:
    """Workspace identity derived from an interpreter or a layout root.

    ``wrapper`` is the resolved layout directory (``<L>/finecode/<ws>``);
    ``layout_root`` is the resolved ``<L>`` when the wrapper sits directly
    under a directory named ``finecode``, else ``None``. ``source_root``
    and ``envs_root`` are resolved real paths read from the layout file.
    """

    name: str
    wrapper: Path
    layout_root: Path | None
    source_root: Path
    envs_root: Path


class RemovalMarkerDoc(TypedDict):
    """Removal marker written by lifecycle tooling before deleting a workspace.

    File: ``<wrapper>/removal-in-progress.json``. The reader here is
    deliberately read-only and shared with no writer: a present marker, or
    one that cannot be read or parsed, refuses the WM start (fail closed).
    """

    format_version: Literal[1]
    removal_id: str


_REMOVAL_MARKER_FILENAME = "removal-in-progress.json"
_REMOVAL_MARKER_FORMAT_VERSION = 1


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


def _ref_from_wrapper(wrapper_dir: Path) -> WorkspaceRef | None:
    """Build a ``WorkspaceRef`` from a layout directory, or ``None``.

    ``None`` means the entry cannot be located (no layout file, or a
    malformed one); callers skip it instead of refusing. A missing
    interpreter toolchain (``python-too-old``) still refuses loudly.
    """
    wrapper_real = _real(wrapper_dir)
    layout_file = wrapper_real / "finecode-layout.toml"
    if not _safe_is_file(layout_file):
        return None
    try:
        doc = _load_layout_doc(_real(layout_file))
    except DeclarationRefused as exc:
        if exc.case == "python-too-old":
            raise
        return None
    source_real = _real(wrapper_real.joinpath(doc["source_root"]))
    envs_real = _real(wrapper_real.joinpath(doc["envs_root"]))
    parent = wrapper_real.parent
    if parent.name == "finecode":
        layout_root: Path | None = parent.parent
    else:
        layout_root = None
    return WorkspaceRef(
        name=wrapper_real.name,
        wrapper=wrapper_real,
        layout_root=layout_root,
        source_root=source_real,
        envs_root=envs_real,
    )


def workspace_of_interpreter(prefix: Path) -> WorkspaceRef | None:
    """Map an interpreter prefix to its workspace, or ``None``.

    ``None`` covers every interpreter not under a declared
    ``<wrapper>/envs``: source checkouts, system prefixes, sibling
    directories, and wrappers whose layout cannot be read. Paths are
    compared resolved, so a symlinked spelling maps to the real wrapper.
    """
    prefix_path = Path(prefix)
    try:
        prefix_real = prefix_path.resolve()
    except OSError:
        prefix_real = prefix_path.absolute()
    ancestors: list[Path] = [prefix_real]
    ancestors.extend(prefix_real.parents)
    for ancestor in ancestors:
        if not _safe_is_file(ancestor / "finecode-layout.toml"):
            continue
        ref = _ref_from_wrapper(ancestor)
        if ref is None:
            return None
        if prefix_real == ref.envs_root or _is_within(prefix_real, ref.envs_root):
            return ref
        return None
    return None


def list_workspaces(layout_root: Path) -> list[WorkspaceRef]:
    """List each sibling workspace under ``<layout_root>/finecode/``.

    Entries without a readable layout file, and entries whose layout is
    malformed, are skipped, not refused: a directory inside them is still
    refused by ``find_layout`` itself when it is served.
    """
    root_real = _real(Path(layout_root))
    finecode_dir = root_real / "finecode"
    try:
        is_dir = finecode_dir.is_dir()
    except OSError:
        return []
    if not is_dir:
        return []
    try:
        entries = sorted(finecode_dir.iterdir())
    except OSError:
        return []
    refs: list[WorkspaceRef] = []
    for entry in entries:
        try:
            entry_is_dir = entry.is_dir()
        except OSError:
            continue
        if not entry_is_dir:
            continue
        ref = _ref_from_wrapper(entry)
        if ref is None:
            continue
        refs.append(ref)
    refs.sort(key=lambda ref: ref.name)
    return refs


def _owning_workspace(directory_real: Path) -> WorkspaceRef | None:
    """Nearest ancestor-or-self workspace whose layout parses, if any.

    Unresolvable or malformed layouts are skipped outward: a directory
    whose own declaration cannot be read is still refused by
    ``find_layout`` itself when it is served.
    """
    ancestors: list[Path] = [directory_real]
    ancestors.extend(directory_real.parents)
    for ancestor in ancestors:
        if not _safe_is_file(ancestor / "finecode-layout.toml"):
            continue
        ref = _ref_from_wrapper(ancestor)
        if ref is None:
            continue
        return ref
    return None


def refuse_other_workspace(directory: Path, interpreter_prefix: Path) -> None:
    """Refuse serving a directory of another workspace of the same layout.

    Allows the interpreter's own wrapper, directories inside no workspace
    that contain none, every directory for an unmanaged interpreter, and
    everything for an interpreter whose wrapper names no layout root.
    Only resolved real paths are compared; ``find_layout`` is never used
    to classify, so env-root paths and the wrapper itself classify here.
    """
    me = workspace_of_interpreter(interpreter_prefix)
    if me is None or me.layout_root is None:
        return
    directory_path = Path(directory)
    try:
        directory_real = directory_path.resolve()
    except OSError:
        directory_real = directory_path.absolute()
    if directory_real == me.wrapper or _is_within(directory_real, me.wrapper):
        return
    owner = _owning_workspace(directory_real)
    if (
        owner is not None
        and owner.layout_root is not None
        and owner.layout_root == me.layout_root
        and owner.wrapper != me.wrapper
    ):
        raise DeclarationRefused(
            "other-workspace",
            f"directory {directory_real} belongs to workspace "
            f"'{owner.name}' but the interpreter belongs to workspace "
            f"'{me.name}'; serve it from workspace '{owner.name}' instead",
        )
    for sibling in list_workspaces(me.layout_root):
        if sibling.wrapper == me.wrapper:
            continue
        if sibling.source_root == directory_real or _is_within(
            sibling.source_root, directory_real
        ):
            raise DeclarationRefused(
                "other-workspace",
                f"directory {directory_real} contains the source root of "
                f"workspace '{sibling.name}' but the interpreter belongs to "
                f"workspace '{me.name}'; serve it from workspace "
                f"'{sibling.name}' instead",
            )


def refuse_wm_start_if_removing(interpreter_prefix: Path) -> None:
    """Refuse the WM start while a removal marker names this workspace.

    The marker is ``<wrapper>/removal-in-progress.json`` holding a
    ``RemovalMarkerDoc``. A present marker, an unreadable file, an
    unparseable document, or an unknown ``format_version`` all refuse
    (fail closed); a missing marker, or an unmanaged interpreter, returns.
    The check only reads: it never creates a directory or a lock file.
    """
    me = workspace_of_interpreter(interpreter_prefix)
    if me is None:
        return
    marker = me.wrapper / _REMOVAL_MARKER_FILENAME
    try:
        with open(marker, "rb") as handle:
            raw = handle.read()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise DeclarationRefused(
            "removal-in-progress",
            f"workspace '{me.name}' holds an unreadable removal marker "
            f"at {marker} ({exc}); refusing the WM start fail-closed",
        ) from exc
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DeclarationRefused(
            "removal-in-progress",
            f"workspace '{me.name}' holds an unparseable removal marker "
            f"at {marker} ({exc}); refusing the WM start fail-closed",
        ) from exc
    if (
        not isinstance(doc, dict)
        or doc.get("format_version") != _REMOVAL_MARKER_FORMAT_VERSION
        or not isinstance(doc.get("removal_id"), str)
        or not doc["removal_id"]
    ):
        raise DeclarationRefused(
            "removal-in-progress",
            f"workspace '{me.name}' holds a removal marker at {marker} "
            "with an unknown format; refusing the WM start fail-closed",
        )
    removal_id = doc["removal_id"]
    raise DeclarationRefused(
        "removal-in-progress",
        f"workspace '{me.name}' is being removed "
        f"(removal '{removal_id}'); refusing the WM start",
    )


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
