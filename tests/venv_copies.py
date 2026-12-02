"""One shared helper for the venv copies tests make.

Every integration/e2e test that hands a venv to the WM copies the current
environment and rewrites the copy's recorded self-path: ``shutil.copytree``
preserves the source venv's absolute path baked into ``bin/activate`` (or
``Scripts/activate.bat`` on Windows) at creation time, and
``finecode.wm_server.runner.finecode_cmd`` reads that recorded path to detect
venvs that were moved on disk. On a mismatch it raises ``VenvRelocatedError``
and wipes/reinstalls the env, which would strip the pre-seeded
``finecode_extension_runner`` install the test relies on. Each copy's activate
script must therefore record the copy's own path, and each copy must be deleted
at its test's teardown.
"""

from __future__ import annotations

import collections.abc
import contextlib
import dataclasses
import math
import os
import shutil
import sys
import warnings
from pathlib import Path
from typing import Final

import pytest

MAX_VENV_COPIES_PER_TEST: Final[int] = 4
FREE_SPACE_MARGIN_BYTES: Final[int] = 1_000_000_000

_MB: Final[int] = 1_000_000

_open_scope: list[Path] | None = None


class VenvCopyCleanupWarning(UserWarning):
    """A venv copy could not be fully deleted at teardown."""


def source_env() -> Path:
    """The environment every test site copies."""
    return Path(sys.executable).parent.parent


def _activate_path(venv_dir: Path) -> Path:
    if sys.platform == "win32":
        return venv_dir / "Scripts" / "activate.bat"
    return venv_dir / "bin" / "activate"


def _bytecode_ignore(_dir: str, names: list[str]) -> list[str]:
    return [name for name in names if name == "__pycache__" or name.endswith(".pyc")]


def copy_venv(source: Path, dst: Path) -> Path:
    """Copy *source* venv to *dst* and record *dst* in the copy's activate script."""
    _ = shutil.copytree(source, dst, symlinks=True, ignore=_bytecode_ignore)
    activate = _activate_path(dst)
    if activate.exists():
        _ = activate.write_text(
            activate.read_text(encoding="utf-8").replace(str(source), str(dst)),
            encoding="utf-8",
        )
    return dst


def copy_venv_for_test(source: Path, dst: Path) -> Path:
    """Copy *source* venv to *dst*, tracked by the open per-test scope."""
    scope = _open_scope
    if scope is None:
        raise RuntimeError(
            "copy_venv_for_test requires an open per_test_venv_copies scope"
        )
    if len(scope) >= MAX_VENV_COPIES_PER_TEST:
        raise RuntimeError(
            f"per-test venv copy limit reached: MAX_VENV_COPIES_PER_TEST="
            f"{MAX_VENV_COPIES_PER_TEST}"
        )
    result = copy_venv(source, dst)
    scope.append(result)
    return result


@contextlib.contextmanager
def per_test_venv_copies() -> collections.abc.Iterator[None]:
    """Track venv copies made inside; delete each of them on exit."""
    global _open_scope
    if _open_scope is not None:
        raise RuntimeError("a per_test_venv_copies scope is already open")
    scope: list[Path] = []
    _open_scope = scope
    try:
        yield
    finally:
        for copy in scope:
            remove_venv_copy(copy)
        _open_scope = None


def remove_venv_copy(path: Path) -> None:
    """Delete a venv copy; missing paths are silent, other failures warn."""
    if not os.path.lexists(path):
        return
    errors: list[BaseException] = []

    def _onerror(
        _func: object,
        _path: object,
        exc_info: tuple[type[BaseException], BaseException, object],
    ) -> None:
        _, exc, _ = exc_info
        if isinstance(exc, FileNotFoundError):
            return
        errors.append(exc)

    try:
        # onerror (not onexc): onexc needs Python 3.12+ and this helper
        # must also run on 3.11, where only onerror exists.
        shutil.rmtree(path, onerror=_onerror)
    except OSError as exc:
        if isinstance(exc, FileNotFoundError):
            return
        errors.append(exc)
    if errors:
        warnings.warn(
            f"could not remove venv copy at {path}: {errors[0]}",
            VenvCopyCleanupWarning,
            stacklevel=2,
        )


def venv_copy_size(source: Path) -> int:
    """Byte size of exactly the entries :func:`copy_venv` copies."""
    total = 0
    for path in source.rglob("*"):
        relative = path.relative_to(source)
        if any(part == "__pycache__" for part in relative.parts):
            continue
        if path.name.endswith(".pyc"):
            is_dir = path.is_dir() and not path.is_symlink()
            if not is_dir:
                continue
        total += path.lstat().st_size
    return total


@dataclasses.dataclass(frozen=True)
class FreeSpaceCheck:
    path: Path
    free_bytes: int
    required_bytes: int
    copies: int
    venv_bytes: int

    @property
    def shortfall_bytes(self) -> int:
        return max(0, self.required_bytes - self.free_bytes)


def measure_free_space(
    path: Path, source: Path, copies: int = MAX_VENV_COPIES_PER_TEST
) -> FreeSpaceCheck:
    """Free vs required space for *copies* of *source* at *path*."""
    free_bytes = shutil.disk_usage(path).free
    venv_bytes = venv_copy_size(source)
    required_bytes = copies * venv_bytes + FREE_SPACE_MARGIN_BYTES
    return FreeSpaceCheck(
        path=path,
        free_bytes=free_bytes,
        required_bytes=required_bytes,
        copies=copies,
        venv_bytes=venv_bytes,
    )


def exit_on_shortfall(check: FreeSpaceCheck) -> None:
    """Stop the tier with a message when *check* shows too little space."""
    if check.shortfall_bytes == 0:
        return
    free_mb = check.free_bytes // _MB
    required_mb = math.ceil(check.required_bytes / _MB)
    shortfall_mb = math.ceil(check.shortfall_bytes / _MB)
    venv_mb = math.ceil(check.venv_bytes / _MB)
    margin_mb = math.ceil(FREE_SPACE_MARGIN_BYTES / _MB)
    pytest.exit(
        f"not enough free space for test venv copies at {check.path}: "
        f"free {free_mb} MB, required {required_mb} MB, short by {shortfall_mb} MB "
        f"(copies={check.copies}, venv {venv_mb} MB, margin {margin_mb} MB)"
    )
