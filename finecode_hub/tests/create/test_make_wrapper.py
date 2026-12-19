"""Making a new workspace's wrapper under the window (Task 5w.9a)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from finecode_hub.boundaries import targets
from finecode_hub.create.confine import CreateWriteFailed, WriteFailureCause
from finecode_hub.create.wrapper import MadeWrapper, make_wrapper
from finecode_hub.paths import HubPaths, InstallIdentity, ensure_state_dir


def _paths(tmp_path: Path) -> HubPaths:
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )
    ensure_state_dir(paths)
    return paths


def _list_wrapper(paths: HubPaths, wrapper: Path) -> None:
    payload = {
        "format": 1,
        "windows": [
            {
                "id": "entry-dead",
                "install": "0" * 16,
                "operationId": "op-dead",
                "product": "finecode",
                "workspace": "main",
                "containerId": "cid-dead",
                "phase": "made",
                "paths": [{"path": str(wrapper)}],
                "recordedAt": "2026-12-18T00:00:00+00:00",
            }
        ],
    }
    _ = paths.made_paths_path.write_text(json.dumps(payload), encoding="utf-8")


def test_make_wrapper_waits_for_a_held_window(tmp_path: Path) -> None:
    """A wrapper is made only while holding the window exclusion.

    Two creates must not race over the same wrapper path: while another
    holder has the window, making the wrapper waits, and proceeds once
    the window is released.
    """
    paths = _paths(tmp_path)
    layout_root = tmp_path / "L"
    layout_root.mkdir()

    async def run() -> None:
        held = asyncio.Event()
        release = asyncio.Event()

        async def holder() -> None:
            async with targets.hold_window(paths, None):
                held.set()
                await release.wait()

        holder_task = asyncio.create_task(holder())
        await held.wait()
        making = asyncio.create_task(
            make_wrapper(
                paths, None, layout_root=layout_root, product="p", workspace="w"
            )
        )
        await asyncio.sleep(0.3)
        assert not making.done()
        _ = release.set()
        made = await making
        await holder_task
        assert made.wrapper == layout_root / "p" / "w"
        assert made.wrapper.is_dir()

    asyncio.run(run())


def test_dead_window_directory_is_adopted_and_other_entries_refused(
    tmp_path: Path,
) -> None:
    """An empty directory a dead window listed is adopted; the rest refuse.

    A crashed create may have left the empty wrapper directory listed in
    the made-paths record; the next create takes it over instead of
    refusing, while any other entry at the wrapper path refuses naming it.
    """
    paths = _paths(tmp_path)
    layout_root = tmp_path / "L"
    layout_root.mkdir()
    wrapper = layout_root / "p" / "w"
    _ = wrapper.mkdir(parents=True)
    _list_wrapper(paths, wrapper)

    async def run() -> MadeWrapper:
        return await make_wrapper(
            paths, None, layout_root=layout_root, product="p", workspace="w"
        )

    made = asyncio.run(run())
    assert made.wrapper == wrapper

    busy = layout_root / "p" / "busy"
    _ = busy.mkdir()
    _ = (busy / "file").write_bytes(b"x")
    _list_wrapper(paths, busy)

    async def run_busy() -> MadeWrapper:
        return await make_wrapper(
            paths, None, layout_root=layout_root, product="p", workspace="busy"
        )

    with pytest.raises(CreateWriteFailed) as exc_info:
        _ = asyncio.run(run_busy())
    assert exc_info.value.cause is WriteFailureCause.ENTRY_EXISTS
    assert exc_info.value.path == busy
