"""Test helpers making workspace wrappers and records (Task 4.8)."""

from __future__ import annotations

from pathlib import Path

from finecode_hub.boundaries.records import (
    WorkspacePhase,
    WorkspaceRecord,
    write_workspace_record,
)
from finecode_hub.paths import HubPaths


def make_workspace(
    paths: HubPaths, layout_root: Path, product: str, name: str
) -> WorkspaceRecord:
    """Make a wrapper with ``source``/``home`` and a COMPLETE record."""
    wrapper = layout_root / product / name
    (wrapper / "source").mkdir(parents=True, exist_ok=True)
    (wrapper / "home").mkdir(parents=True, exist_ok=True)
    record = WorkspaceRecord(
        format=1,
        product=product,
        workspace=name,
        wrapper=wrapper,
        phase=WorkspacePhase.COMPLETE,
        container=None,
        extra={},
    )
    write_workspace_record(paths, record)
    return record
