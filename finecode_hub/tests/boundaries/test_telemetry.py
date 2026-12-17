"""Telemetry copy retirement, sweeping and server-start cleanup."""

from __future__ import annotations

import shutil
import tempfile
import typing
from pathlib import Path

import pytest

from finecode_hub.boundaries.telemetry import delete_retired, retire_copy, sweep
from finecode_hub.engine import OperationCatalogue
from finecode_hub.paths import HubPaths, InstallIdentity, ensure_state_dir
from finecode_hub.server import run_server
from tests.support.boundary_hub import make_layout, make_paths, register_product


def _root_property(root: Path) -> property:
    def get(_self: HubPaths) -> Path:
        return root

    return typing.cast(property, property(get))


def _use_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[HubPaths, Path]:
    paths = make_paths(tmp_path)
    root = tmp_path / "telemetry-root"
    monkeypatch.setattr(HubPaths, "telemetry_root", _root_property(root))
    return paths, root


def _plant(paths: HubPaths, product: str) -> Path:
    directory = paths.telemetry_dir(product)
    directory.mkdir(parents=True, exist_ok=True)
    _ = (directory / "data.txt").write_text(product, encoding="utf-8")
    return directory


async def test_server_start_sweeps_unregistered_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server start deletes trash and unregistered copies, keeping registered ones."""
    _ = tmp_path
    base = Path(tempfile.mkdtemp(prefix="hubt-"))
    try:
        paths = HubPaths(
            state_dir=base / "state", install=InstallIdentity(id="0" * 16, prefix=base)
        )
        ensure_state_dir(paths)
        root = base / "telemetry-root"
        monkeypatch.setattr(HubPaths, "telemetry_root", _root_property(root))
        layout_root = make_layout(base)
        _ = register_product(paths, layout_root)
        kept = _plant(paths, "finecode")
        ghost = _plant(paths, "ghostprod")
        trash = paths.telemetry_trash_dir
        trash.mkdir(parents=True, exist_ok=True)
        _ = (trash / "old-entry").mkdir()
        _ = (trash / "old-entry" / "x.txt").write_text("x", encoding="utf-8")
        code = await run_server(
            paths, catalogue=OperationCatalogue([]), release="0.1.0", idle_grace_s=0.2
        )
        assert code == 0
        assert kept.exists()
        assert not ghost.exists()
        assert not (trash / "old-entry").exists()
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_retire_and_sweep_follow_no_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Symlinks are removed themselves; their targets stay untouched."""
    paths, _root = _use_telemetry(tmp_path, monkeypatch)
    target_dir = tmp_path / "target-dir"
    target_dir.mkdir()
    target_file = target_dir / "keep.txt"
    _ = target_file.write_text("keep", encoding="utf-8")
    root = paths.telemetry_root
    root.mkdir(parents=True, exist_ok=True)
    link = paths.telemetry_dir("finecode")
    link.symlink_to(target_dir, target_is_directory=True)
    retired = retire_copy(paths, "finecode", "op-1")
    assert retired is not None
    assert retired.is_symlink()
    assert delete_retired(retired)
    assert not retired.exists() and not retired.is_symlink()
    assert target_file.read_text(encoding="utf-8") == "keep"
    # A symlink inside .trash is removed itself by sweep+delete.
    trash = paths.telemetry_trash_dir
    trash.mkdir(parents=True, exist_ok=True)
    inner = trash / "inner-link"
    inner.symlink_to(target_file)
    listed = sweep(paths, frozenset({"finecode"}))
    assert inner in listed
    for entry in listed:
        assert delete_retired(entry)
    assert not inner.is_symlink()
    assert target_file.exists()
