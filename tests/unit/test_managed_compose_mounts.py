"""Managed compose mounts every workspace's envs for WAL collection (F18).

The generated override mounts ``<L>/finecode`` (all workspaces) at
``/workspace-envs`` so the collector's ``/workspace-envs/**`` glob sees
every workspace's WAL — not just the first workspace's ``envs``.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ADOPT_SCRIPT = REPO_ROOT / "scripts" / "adopt_managed_layout.py"

_spec = importlib.util.spec_from_file_location(
    "adopt_managed_layout", str(ADOPT_SCRIPT)
)
assert _spec is not None and _spec.loader is not None
adopt = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = adopt
_spec.loader.exec_module(adopt)


def _wal_tree(tmp_path: Path) -> Path:
    """A layout with two workspaces, each holding a WAL file."""
    layout = tmp_path / "L"
    for workspace in ("ws1", "ws2"):
        wal = (
            layout
            / "finecode"
            / workspace
            / "envs"
            / ".venvs"
            / "dev_workspace"
            / "state"
            / "finecode"
            / "wal"
            / "events.jsonl"
        )
        _ = wal.parent.mkdir(parents=True)
        _ = wal.write_text('{"span": "test"}\n', encoding="utf-8")
    return layout


def _envs_mount(compose_text: str) -> str:
    """The host path mounted at /workspace-envs in a compose override."""
    for line in compose_text.splitlines():
        text = line.strip()
        if text.startswith("-"):
            text = text[1:].strip()
        text = text.strip('"')
        if text.endswith(":/workspace-envs:ro"):
            return text.rpartition(":/workspace-envs:ro")[0]
    raise AssertionError(f"no /workspace-envs mount in:\n{compose_text}")


def test_collector_globs_match_wal_of_two_workspaces(tmp_path: Path) -> None:
    """Both workspaces' WALs resolve under the single /workspace-envs mount."""
    layout = _wal_tree(tmp_path)
    mount = Path("/workspaces/finecode-layout")
    source = layout / "finecode" / "ws1" / "source"
    _ = source.mkdir(parents=True)
    tracked = source / ".devcontainer" / "devcontainer.json"
    _ = tracked.parent.mkdir(parents=True)
    _ = tracked.write_text('{"name": "fixture"}\n', encoding="utf-8")

    _, _, generated = adopt.do_devcontainer_config(
        source=source, layout_root=layout, workspace="ws1", mount=mount
    )
    compose_text = (
        source / ".devcontainer" / "managed" / "docker-compose.managed.yml"
    ).read_text(encoding="utf-8")
    assert generated  # the generator wrote the override
    host_mount = _envs_mount(compose_text)
    assert Path(host_mount) == layout / "finecode"
    for workspace in ("ws1", "ws2"):
        wal = (
            layout
            / "finecode"
            / workspace
            / "envs"
            / ".venvs"
            / "dev_workspace"
            / "state"
            / "finecode"
            / "wal"
            / "events.jsonl"
        )
        assert wal.is_file()
        container = Path("/workspace-envs") / wal.relative_to(layout / "finecode")
        assert str(container).startswith("/workspace-envs/")
