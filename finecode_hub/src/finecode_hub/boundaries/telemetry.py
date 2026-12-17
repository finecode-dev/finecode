"""Retiring and sweeping per-product telemetry copies (no lock taken here)."""

from __future__ import annotations

import contextlib
import os
import shutil
from pathlib import Path

from finecode_hub.paths import HubPaths


def _unique_trash_entry(trash: Path, base: str) -> Path:
    candidate = trash / base
    counter = 0
    while os.path.lexists(candidate):
        counter += 1
        candidate = trash / f"{base}.{counter}"
    return candidate


def retire_copy(paths: HubPaths, product: str, operation_id: str) -> Path | None:
    """Rename a product's telemetry copy into .trash/; None when absent or on failure."""
    source = paths.telemetry_dir(product)
    if not os.path.lexists(source):
        return None
    trash = paths.telemetry_trash_dir
    try:
        trash.mkdir(parents=True, exist_ok=True)
        safe_id = operation_id.replace("/", "-").replace(os.sep, "-")
        destination = _unique_trash_entry(trash, f"{product}.{safe_id}")
        os.rename(source, destination)
    except OSError:
        return None
    return destination


def delete_retired(path: Path) -> bool:
    """Remove a retired entry without following links; never raises."""
    try:
        if path.is_symlink() or not path.is_dir():
            path.unlink(missing_ok=True)
        else:
            shutil.rmtree(path)
    except OSError:
        return False
    return not os.path.lexists(path)


def sweep(paths: HubPaths, registered: frozenset[str]) -> tuple[Path, ...]:
    """Rename unregistered copies into .trash/ and list every .trash entry."""
    root = paths.telemetry_root
    trash = paths.telemetry_trash_dir
    listed: list[Path] = []
    if os.path.lexists(root) and root.is_dir() and not root.is_symlink():
        try:
            children = sorted(root.iterdir(), key=lambda item: item.name)
        except OSError:
            children: list[Path] = []

        for child in children:
            if child.name == ".trash" or child.name in registered:
                continue
            try:
                trash.mkdir(parents=True, exist_ok=True)
                destination = _unique_trash_entry(trash, f"{child.name}.sweep")
                os.rename(child, destination)
            except OSError:
                continue
    if trash.is_dir() and not trash.is_symlink():
        with contextlib.suppress(OSError):
            listed.extend(sorted(trash.iterdir(), key=lambda item: item.name))
    return tuple(listed)
