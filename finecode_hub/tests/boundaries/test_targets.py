"""Hidden-path windows: making, removing and taking turns (Task 4.7b)."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import typing
from pathlib import Path
from types import ModuleType

import pytest

from finecode_hub.boundaries.engine import (
    ContainerInfo,
    ContainerStatus,
    EngineCommandFailed,
    EngineUnavailable,
    ExecResult,
    MountInfo,
    MountKind,
)
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.paths import HubPaths, InstallIdentity, ensure_state_dir
from tests.support.fake_engine import FakeEngine


def _targets() -> ModuleType:
    from finecode_hub.boundaries import targets as module  # noqa: PLC0415

    return module


def _paths(tmp_path: Path) -> HubPaths:
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )
    ensure_state_dir(paths)
    return paths


def _layout(tmp_path: Path) -> tuple[Path, Path]:
    layout_root = tmp_path / "layout"
    (layout_root / ".shared").mkdir(parents=True)
    wrapper = layout_root / "finecode" / "main"
    (wrapper / "source").mkdir(parents=True)
    return layout_root, wrapper


def _container(
    container_id: str = "cid-1",
    *,
    status: ContainerStatus = ContainerStatus.CREATED,
    mounts: tuple[MountInfo, ...] | None = None,
    project: str = "fch-main",
    layout_root: Path | None = None,
    hidden: tuple[Path, ...] = (),
) -> ContainerInfo:
    if mounts is None:
        built: list[MountInfo] = []
        if layout_root is not None:
            built.append(MountInfo(MountKind.BIND, str(layout_root), str(layout_root)))
        built.extend(MountInfo(MountKind.TMPFS, None, str(h)) for h in hidden)
        mounts = tuple(built)
    return ContainerInfo(
        id=container_id,
        name="fch-main-workspace-1",
        status=status,
        project=project,
        mounts=mounts,
        image_id="sha256:img",
    )


def _request(
    targets: ModuleType,
    *,
    hidden: tuple[Path, ...],
    layout_root: Path,
    wrapper: Path,
    container_id: str = "cid-1",
    operation_id: str = "op-1",
) -> typing.Any:
    return targets.WindowRequest(
        operation_id=operation_id,
        product="finecode",
        workspace="main",
        container_id=container_id,
        user="vscode",
        layout_root=layout_root,
        wrapper=wrapper,
        hidden=hidden,
    )


def _holder_script(state_dir: Path, held: Path, release: Path | None) -> str:
    wait_line = (
        f"        while not pathlib.Path({str(release)!r}).exists():"
        " await asyncio.sleep(0.02)"
        if release is not None
        else "        await asyncio.sleep(60)"
    )
    return (
        "import asyncio, pathlib, sys\n"
        "sys.path.insert(0, 'finecode_hub/src')\n"
        "from finecode_hub.paths import HubPaths, InstallIdentity\n"
        "from finecode_hub.boundaries import targets\n"
        f"paths = HubPaths(state_dir=pathlib.Path({str(state_dir)!r}), "
        "install=InstallIdentity(id='0'*16, prefix=pathlib.Path('/tmp')))\n"
        "async def main():\n"
        "    async with targets.hold_window(paths, None):\n"
        f"        pathlib.Path({str(held)!r}).write_text('held')\n"
        f"{wait_line}\n"
        "asyncio.run(main())\n"
    )


def _spawn_holder(script: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _entry_json(
    *,
    container_id: str = "cid-1",
    phase: str = "starting",
    paths: list[Path] | None = None,
    operation_id: str = "op-1",
) -> dict[str, object]:
    return {
        "id": f"entry-{operation_id}-{container_id}",
        "install": "0" * 16,
        "operationId": operation_id,
        "product": "finecode",
        "workspace": "main",
        "containerId": container_id,
        "phase": phase,
        "paths": [{"path": str(p)} for p in (paths or [])],
        "recordedAt": "2026-12-17T00:00:00+00:00",
    }


def _write_record(paths: HubPaths, windows: list[dict[str, object]]) -> None:
    payload = {"format": 1, "windows": windows}
    _ = paths.made_paths_path.write_text(json.dumps(payload), encoding="utf-8")


# -- 4.7b-1 record and classification --------------------------------------


def test_made_paths_record_round_trips_and_keeps_unknown_parts(tmp_path: Path) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, _wrapper_dir = _layout(tmp_path)
    made_dir = layout_root / "finecode" / "gone"
    made_dir.mkdir()
    foreign = _entry_json(phase="later-phase", paths=[made_dir])
    foreign["futureKey"] = {"nested": [1, 2]}
    known = _entry_json(paths=[made_dir])
    payload = {
        "format": 1,
        "futureTop": "keep-me",
        "windows": [known, foreign],
    }
    _ = paths.made_paths_path.write_text(json.dumps(payload), encoding="utf-8")

    record = targets.read_made_paths(paths)
    assert record.extra.get("futureTop") == "keep-me"
    assert len(record.windows) == 1
    assert len(record.foreign) == 1
    assert record.foreign[0].paths == (made_dir,)

    # Write it back through a window with nothing to make: unknown parts stay.
    fake = FakeEngine(paths)
    _ = fake.add_container(_container())
    layout_root2, wrapper2 = layout_root, _wrapper_dir

    async def run_window() -> None:
        async with targets.hold_window(paths, fake):
            pass

    asyncio.run(run_window())
    written = json.loads(paths.made_paths_path.read_text(encoding="utf-8"))
    assert written["futureTop"] == "keep-me"
    phases = [entry.get("phase") for entry in written["windows"]]
    assert "later-phase" in phases
    foreign_written = next(
        e for e in written["windows"] if e.get("phase") == "later-phase"
    )
    assert foreign_written["futureKey"] == {"nested": [1, 2]}
    _ = layout_root2, wrapper2


@pytest.mark.parametrize(
    "content",
    [
        b"{not json",
        b"\xff\xfe not utf8",
        b'{"format": 2, "windows": []}',
        b'{"format": "one", "windows": []}',
    ],
)
def test_unreadable_made_paths_record_is_refused_naming_it(
    tmp_path: Path, content: bytes
) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    _ = paths.made_paths_path.write_bytes(content)
    with pytest.raises(HubRefusal) as exc_info:
        _ = targets.read_made_paths(paths)
    assert exc_info.value.reason is ReasonName.RECORD_UNREADABLE
    assert exc_info.value.concerns.get("path") == str(paths.made_paths_path)


def test_listed_empty_paths_lists_only_empty_real_directories(tmp_path: Path) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, _w = _layout(tmp_path)
    empty = layout_root / "finecode" / "empty"
    empty.mkdir()
    full = layout_root / "finecode" / "full"
    full.mkdir()
    _ = (full / "file.txt").write_text("x", encoding="utf-8")
    linked = layout_root / "finecode" / "linked"
    linked.symlink_to(empty, target_is_directory=True)
    a_file = layout_root / "finecode" / "a-file"
    _ = a_file.write_text("x", encoding="utf-8")
    foreign_dir = layout_root / "finecode" / "foreign-empty"
    foreign_dir.mkdir()
    _write_record(
        paths,
        [
            _entry_json(paths=[empty, full, linked, a_file]),
            _entry_json(phase="later-phase", paths=[foreign_dir], operation_id="op-9"),
        ],
    )
    listed = targets.listed_empty_paths(paths)
    assert listed == frozenset({empty, foreign_dir})


# -- 4.7b-2 the window ------------------------------------------------------


async def test_removed_hidden_path_is_made_then_removed_around_the_engine_start(
    tmp_path: Path,
) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, wrapper = _layout(tmp_path)
    sibling = layout_root / "finecode" / "other"
    fake = FakeEngine(paths)
    layout_mount = MountInfo(MountKind.BIND, str(layout_root), str(layout_root))
    tmpfs_mount = MountInfo(MountKind.TMPFS, None, str(sibling))
    _ = fake.add_container(_container(mounts=(layout_mount, tmpfs_mount)))
    seen: dict[str, object] = {}

    async def observing_start() -> None:
        pass

    original_start = fake.start

    async def start_spy(container_id: str) -> None:
        seen["exists"] = sibling.is_dir()
        if sibling.exists():
            seen["mode"] = oct(sibling.stat().st_mode & 0o777)
            seen["uid"] = sibling.stat().st_uid
        record = targets.read_made_paths(paths)
        seen["phases"] = [entry.phase.value for entry in record.windows]
        await original_start(container_id)

    fake.start = start_spy
    _ = observing_start
    report = await targets.start_in_window(
        paths,
        fake,
        _request(targets, hidden=(sibling,), layout_root=layout_root, wrapper=wrapper),
    )
    assert seen["exists"] is True
    assert seen["mode"] == "0o700"
    assert seen["uid"] == os.getuid()
    assert seen["phases"] == ["starting"]
    assert not sibling.exists()
    assert fake.engine_made == []
    assert report.made == (sibling,)
    assert report.removed == (sibling,)
    assert targets.read_made_paths(paths).windows == ()


async def test_removed_product_directory_is_made_with_its_path_and_both_removed(
    tmp_path: Path,
) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, wrapper = _layout(tmp_path)
    other_wrapper = layout_root / "otherprod" / "w"
    fake = FakeEngine(paths)
    _ = fake.add_container(_container(layout_root=layout_root, hidden=(other_wrapper,)))
    report = await targets.start_in_window(
        paths,
        fake,
        _request(
            targets, hidden=(other_wrapper,), layout_root=layout_root, wrapper=wrapper
        ),
    )
    assert report.made == (layout_root / "otherprod", other_wrapper)
    assert not (layout_root / "otherprod").exists()
    assert fake.engine_made == []


async def test_existing_hidden_directory_is_neither_made_nor_removed(
    tmp_path: Path,
) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, wrapper = _layout(tmp_path)
    empty = layout_root / "finecode" / "empty"
    empty.mkdir()
    nonempty = layout_root / "finecode" / "full"
    nonempty.mkdir()
    _ = (nonempty / "f.txt").write_text("x", encoding="utf-8")
    fake = FakeEngine(paths)
    _ = fake.add_container(
        _container(layout_root=layout_root, hidden=(empty, nonempty))
    )
    report = await targets.start_in_window(
        paths,
        fake,
        _request(
            targets, hidden=(empty, nonempty), layout_root=layout_root, wrapper=wrapper
        ),
    )
    assert report.made == ()
    assert empty.is_dir()
    assert (nonempty / "f.txt").exists()
    assert fake.engine_made == []


async def test_symlink_or_file_at_a_hidden_path_or_parent_refuses_before_the_engine(
    tmp_path: Path,
) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, wrapper = _layout(tmp_path)
    _sibling = layout_root / "finecode" / "other"
    cases: list[tuple[Path, Path]] = []

    link_at_path = layout_root / "finecode" / "linkpath"
    link_at_path.symlink_to(layout_root / ".shared", target_is_directory=True)
    cases.append((link_at_path, link_at_path))

    file_at_path = layout_root / "finecode" / "filepath"
    _ = file_at_path.write_text("x", encoding="utf-8")
    cases.append((file_at_path, file_at_path))

    parent_link = layout_root / "linkparent"
    parent_link.symlink_to(layout_root / "finecode", target_is_directory=True)
    cases.append((parent_link / "other", parent_link))

    parent_file = layout_root / "fileparent"
    _ = parent_file.write_text("x", encoding="utf-8")
    cases.append((parent_file / "other", parent_file))

    fake = FakeEngine(paths)
    _ = fake.add_container(_container())
    for hidden_path, unsafe in cases:
        with pytest.raises(HubRefusal) as exc_info:
            _ = await targets.start_in_window(
                paths,
                fake,
                _request(
                    targets,
                    hidden=(hidden_path,),
                    layout_root=layout_root,
                    wrapper=wrapper,
                ),
            )
        assert exc_info.value.reason is ReasonName.HIDDEN_PATH_UNSAFE, hidden_path
        assert exc_info.value.concerns.get("path") == str(unsafe), hidden_path
    assert all(entry[0] != "start" for entry in fake.calls)
    assert targets.read_made_paths(paths).windows == ()


async def test_made_directory_changed_during_the_start_is_left_and_off_the_record(
    tmp_path: Path,
) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, wrapper = _layout(tmp_path)
    one = layout_root / "finecode" / "one"
    two = layout_root / "finecode" / "two"
    three = layout_root / "finecode" / "three"
    fake = FakeEngine(paths)
    _ = fake.add_container(
        _container(layout_root=layout_root, hidden=(one, two, three))
    )
    _tamper_mountinfo = "\n".join(
        f"0 0 0:1 {point} {point} rw - ext4 /dev -"
        for point in [str(layout_root), str(one), str(two), str(three)]
    )
    fake.exec_results[("cat", "/proc/self/mountinfo")] = ExecResult(
        0, False, _tamper_mountinfo
    )
    gate = fake.gate("start")

    async def tamper() -> None:
        await asyncio.sleep(0.05)
        _ = one.mkdir(exist_ok=True)
        _ = (one / "planted.txt").write_text("x", encoding="utf-8")
        if two.exists():
            two.rmdir()
        two.symlink_to(layout_root / ".shared", target_is_directory=True)
        if three.exists():
            three.rmdir()
        _ = three.write_text("x", encoding="utf-8")
        gate.set()

    task = asyncio.create_task(
        targets.start_in_window(
            paths,
            fake,
            _request(
                targets,
                hidden=(one, two, three),
                layout_root=layout_root,
                wrapper=wrapper,
            ),
        )
    )
    await tamper()
    _report = await task
    assert (one / "planted.txt").exists()
    assert two.is_symlink()
    assert three.is_file()
    assert sorted(p.name for p in (layout_root / ".shared").iterdir()) == []
    assert targets.read_made_paths(paths).windows == ()


async def test_failed_engine_start_still_removes_the_made_paths(tmp_path: Path) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, wrapper = _layout(tmp_path)
    sibling = layout_root / "finecode" / "other"
    fake = FakeEngine(paths)
    _ = fake.add_container(_container())
    fake.fail_on.add("start")
    with pytest.raises(EngineCommandFailed):
        _ = await targets.start_in_window(
            paths,
            fake,
            _request(
                targets, hidden=(sibling,), layout_root=layout_root, wrapper=wrapper
            ),
        )
    assert not sibling.exists()
    assert targets.read_made_paths(paths).windows == ()


async def test_mount_check_runs_before_removal_and_its_failure_settles_first(
    tmp_path: Path,
) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, wrapper = _layout(tmp_path)
    sibling = layout_root / "finecode" / "other"
    fake = FakeEngine(paths)
    mounts = (
        MountInfo(MountKind.BIND, str(layout_root), str(layout_root)),
        MountInfo(MountKind.TMPFS, None, str(sibling)),
    )
    _ = fake.add_container(_container(mounts=mounts))
    seen_at_mount_check: list[bool] = []

    def on_exec(argv: tuple[str, ...]) -> None:
        if argv == ("cat", "/proc/self/mountinfo"):
            seen_at_mount_check.append(sibling.is_dir())

    fake.on_exec = on_exec
    # Script a mountinfo lacking the hidden path.
    lacking = (
        "0 0 0:1 / / rw - ext4 /dev -\n"
        + f"0 0 0:2 {layout_root} {layout_root} rw - ext4 /dev -\n"
    )
    fake.exec_results[("cat", "/proc/self/mountinfo")] = ExecResult(0, False, lacking)
    with pytest.raises(HubRefusal) as exc_info:
        _ = await targets.start_in_window(
            paths,
            fake,
            _request(
                targets, hidden=(sibling,), layout_root=layout_root, wrapper=wrapper
            ),
        )
    assert seen_at_mount_check == [True]
    assert exc_info.value.concerns.get("condition") == "hiding-not-applied"
    assert exc_info.value.concerns.get("path") == str(sibling)
    assert not sibling.exists()

    # A non-zero mount-check exec is mounts-unreadable.
    fake.exec_results[("cat", "/proc/self/mountinfo")] = ExecResult(1, False, "boom")
    with pytest.raises(HubRefusal) as exc_info:
        _ = await targets.start_in_window(
            paths,
            fake,
            _request(
                targets, hidden=(sibling,), layout_root=layout_root, wrapper=wrapper
            ),
        )
    assert exc_info.value.concerns.get("condition") == "mounts-unreadable"
    assert not sibling.exists()


async def test_symlink_planted_after_the_check_is_named_by_the_mount_check(
    tmp_path: Path,
) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, wrapper = _layout(tmp_path)
    sibling = layout_root / "finecode" / "other"
    fake = FakeEngine(paths)
    mounts = (
        MountInfo(MountKind.BIND, str(layout_root), str(layout_root)),
        MountInfo(MountKind.TMPFS, None, str(sibling)),
    )
    _ = fake.add_container(_container(mounts=mounts))
    gate = fake.gate("start")

    async def begin() -> dict[str, object]:
        task = asyncio.create_task(
            targets.start_in_window(
                paths,
                fake,
                _request(
                    targets, hidden=(sibling,), layout_root=layout_root, wrapper=wrapper
                ),
            )
        )
        await asyncio.sleep(0.05)
        if sibling.is_dir() and not sibling.is_symlink():
            sibling.rmdir()
        sibling.symlink_to(wrapper, target_is_directory=True)
        gate.set()
        try:
            await task
        except HubRefusal as exc:
            return {"reason": exc.reason.value, "concerns": dict(exc.concerns)}
        return {}

    outcome = await begin()
    concerns = typing.cast(dict[str, object], outcome["concerns"])
    assert outcome["reason"] == "boundary-contract-failed"
    assert concerns["condition"] == "held-covered"
    assert concerns["path"] == str(wrapper)
    assert sibling.is_symlink()
    assert targets.read_made_paths(paths).windows == ()


# -- 4.7b-3 unfinished and concurrent windows -------------------------------


async def test_timed_out_engine_start_keeps_the_paths_until_the_container_is_not_starting(
    tmp_path: Path,
) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, wrapper = _layout(tmp_path)
    sibling = layout_root / "finecode" / "other"
    fake = FakeEngine(paths, call_bound_s=0.3)
    _ = fake.add_container(_container(status=ContainerStatus.EXITED))
    _gate = fake.gate("start")
    with pytest.raises(EngineUnavailable):
        _ = await targets.start_in_window(
            paths,
            fake,
            _request(
                targets, hidden=(sibling,), layout_root=layout_root, wrapper=wrapper
            ),
        )
    assert sibling.is_dir()
    record = targets.read_made_paths(paths)
    assert [entry.phase.value for entry in record.windows] == ["starting"]

    async with targets.hold_window(paths, fake):
        assert sibling.is_dir()
    fake.set_status("cid-1", ContainerStatus.RUNNING)
    async with targets.hold_window(paths, fake):
        pass
    assert not sibling.exists()
    assert targets.read_made_paths(paths).windows == ()


async def test_dead_window_cleanup_reads_the_engine_first(tmp_path: Path) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, _w = _layout(tmp_path)
    made_dir = layout_root / "finecode" / "made"
    made_dir.mkdir()
    fake = FakeEngine(paths)
    _ = fake.add_container(_container(status=ContainerStatus.EXITED))

    # A made entry is removed even with no engine.
    _write_record(paths, [_entry_json(phase="made", paths=[made_dir])])
    async with targets.hold_window(paths, None):
        pass
    assert not made_dir.exists()

    # A starting entry with engine=None is kept.
    made_dir.mkdir()
    _write_record(paths, [_entry_json(paths=[made_dir])])
    async with targets.hold_window(paths, None):
        pass
    assert made_dir.is_dir()

    # With its container absent it is removed.
    absent_fake = FakeEngine(paths)
    async with targets.hold_window(paths, absent_fake):
        pass
    assert not made_dir.exists()

    # With the engine unavailable it is kept.
    made_dir.mkdir()
    _write_record(paths, [_entry_json(paths=[made_dir])])
    unavailable = FakeEngine(paths)
    unavailable.unavailable_on.add("inspect")
    async with targets.hold_window(paths, unavailable):
        pass
    assert made_dir.is_dir()

    # A listed directory with content is left and its entry dropped.
    _ = (made_dir / "content.txt").write_text("x", encoding="utf-8")
    async with targets.hold_window(paths, absent_fake):
        pass
    assert (made_dir / "content.txt").exists()
    assert targets.read_made_paths(paths).windows == ()


async def test_cancel_inside_the_window_keeps_the_entry_and_releases(
    tmp_path: Path,
) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, wrapper = _layout(tmp_path)
    sibling = layout_root / "finecode" / "other"
    fake = FakeEngine(paths, call_bound_s=30.0)
    _ = fake.add_container(_container())
    _gate = fake.gate("start")
    task = asyncio.create_task(
        targets.start_in_window(
            paths,
            fake,
            _request(
                targets, hidden=(sibling,), layout_root=layout_root, wrapper=wrapper
            ),
        )
    )
    await asyncio.sleep(0.1)
    _ = task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert all(entry[0] != "inspect" for entry in fake.calls)
    started_at = time.monotonic()
    async with asyncio.timeout(0.5):
        async with targets.hold_window(paths, fake):
            pass
    assert time.monotonic() - started_at < 0.5
    record = targets.read_made_paths(paths)
    # The cleanup on entry may keep it: container is CREATED, so kept.
    assert [entry.phase.value for entry in record.windows] == ["starting"]


async def test_later_start_of_the_same_container_settles_its_kept_paths(
    tmp_path: Path,
) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, wrapper = _layout(tmp_path)
    kept = layout_root / "finecode" / "kept"
    kept.mkdir()
    _write_record(paths, [_entry_json(paths=[kept])])
    fake = FakeEngine(paths)
    _ = fake.add_container(
        _container(status=ContainerStatus.EXITED, layout_root=layout_root)
    )
    report = await targets.start_in_window(
        paths,
        fake,
        _request(targets, hidden=(), layout_root=layout_root, wrapper=wrapper),
    )
    assert not kept.exists()
    assert targets.read_made_paths(paths).windows == ()
    assert kept in report.removed


async def test_windows_take_turns_in_one_process_and_across_processes(
    tmp_path: Path,
) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, wrapper = _layout(tmp_path)
    sibling = layout_root / "finecode" / "other"
    fake = FakeEngine(paths)
    _ = fake.add_container(
        _container("cid-1", layout_root=layout_root, hidden=(sibling,))
    )
    _ = fake.add_container(
        _container("cid-2", layout_root=layout_root, hidden=(sibling,))
    )
    intervals: list[tuple[str, float, float]] = []
    gate = fake.gate("start")
    original_start = fake.start

    async def timed_start(container_id: str) -> None:
        entered = time.monotonic()
        intervals.append((container_id, entered, entered))
        await original_start(container_id)
        intervals[-1] = (container_id, entered, time.monotonic())

    fake.start = timed_start

    async def window(cid: str) -> object:
        return await targets.start_in_window(
            paths,
            fake,
            _request(
                targets,
                hidden=(sibling,),
                layout_root=layout_root,
                wrapper=wrapper,
                container_id=cid,
                operation_id=f"op-{cid}",
            ),
        )

    first = asyncio.create_task(window("cid-1"))
    await asyncio.sleep(0.1)
    second = asyncio.create_task(window("cid-2"))
    await asyncio.sleep(0.1)
    gate.set()
    _ = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
    assert len(intervals) == 2
    (_a, a0, a1), (_b, b0, b1) = intervals
    assert a1 <= b0 or b1 <= a0
    assert fake.engine_made == []

    # Across processes: a child holds the window; our window waits.
    release = tmp_path / "release-child"
    holder = _spawn_holder(
        _holder_script(paths.state_dir, tmp_path / "child-held", release)
    )
    try:
        deadline = time.monotonic() + 10
        while not (tmp_path / "child-held").exists():
            assert time.monotonic() < deadline
            await asyncio.sleep(0.05)
        waiter = asyncio.create_task(window("cid-1"))
        await asyncio.sleep(0.3)
        assert not waiter.done()
        _ = release.write_text("go", encoding="utf-8")
        _ = await asyncio.wait_for(waiter, timeout=5)
    finally:
        if holder.poll() is None:
            holder.kill()
        _ = holder.wait(timeout=10)


async def test_wait_ends_with_a_hung_or_killed_holder_and_is_never_refused(
    tmp_path: Path,
) -> None:
    targets = _targets()
    paths = _paths(tmp_path)
    layout_root, wrapper = _layout(tmp_path)
    sibling = layout_root / "finecode" / "other"
    fake = FakeEngine(paths, call_bound_s=0.5)
    _ = fake.add_container(
        _container("cid-1", layout_root=layout_root, hidden=(sibling,))
    )
    _ = fake.add_container(
        _container("cid-2", layout_root=layout_root, hidden=(sibling,))
    )
    _gate = fake.gate("start")

    async def window(cid: str) -> object:
        return await targets.start_in_window(
            paths,
            fake,
            _request(
                targets,
                hidden=(sibling,),
                layout_root=layout_root,
                wrapper=wrapper,
                container_id=cid,
                operation_id=f"op-{cid}",
            ),
        )

    holder_started = time.monotonic()
    holder = asyncio.create_task(window("cid-1"))
    await asyncio.sleep(0.1)
    waiter = asyncio.create_task(window("cid-2"))
    _holder_result = await asyncio.gather(holder, return_exceptions=True)
    _gate.set()
    _waiter_result = await asyncio.wait_for(waiter, timeout=5)
    assert time.monotonic() - holder_started < 3.0

    # A killed child holder releases the exclusion at once.
    child = _spawn_holder(
        _holder_script(paths.state_dir, tmp_path / "child2-held", None)
    )
    try:
        deadline = time.monotonic() + 10
        while not (tmp_path / "child2-held").exists():
            assert time.monotonic() < deadline
            await asyncio.sleep(0.05)
        gate2 = fake.gate("start")
        gate2.set()
        waiter2 = asyncio.create_task(window("cid-1"))
        await asyncio.sleep(0.2)
        assert not waiter2.done()
        child.send_signal(signal.SIGKILL)
        _ = await asyncio.wait_for(waiter2, timeout=5)
    finally:
        if child.poll() is None:
            child.kill()
        _ = child.wait(timeout=10)
