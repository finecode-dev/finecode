"""Start of an existing prepared container (Task 4.12b)."""

from __future__ import annotations

import asyncio
import dataclasses
import shutil
import typing
from pathlib import Path

from finecode_hub.boundaries.engine import ContainerStatus, ExecResult
from finecode_hub.boundaries.records import (
    read_workspace_record,
    write_workspace_record,
)
from finecode_hub.paths import HubPaths
from tests.support.boundary_hub import (
    attach_container,
    call_operation,
    engine_with_specs,
    layout_mounts,
    make_container,
    make_layout,
    make_paths,
    register_product,
)
from tests.support.fake_engine import FakeEngine


def _setup_existing(
    tmp_path: Path, hidden: tuple[Path, ...] = ()
) -> tuple[HubPaths, Path, FakeEngine, typing.Any]:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    record = attach_container(
        paths, layout_root, "main", container_id="cid-1", hidden=hidden
    )
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root, hidden),
            project="fch-proj",
        )
    )
    return paths, layout_root, fake, record


async def test_existing_container_starts_without_prepare_and_runs_start_commands(
    tmp_path: Path,
) -> None:
    paths, _layout, fake, _record = _setup_existing(tmp_path)
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "done"
    assert outcome["result"]["created"] is False
    assert outcome["result"]["container"] == "cid-1"
    exec_argvs = [call[2] for call in fake.calls if call[0] == "exec" and len(call) > 2]
    assert ("sh", "start.sh") in exec_argvs
    assert ("sh", "prepare.sh") not in exec_argvs
    assert all(
        not (len(call) > 1 and call[0] == "create" and call[1] == "fch-proj")
        for call in fake.calls
    )
    assert fake.containers["cid-1"].status is ContainerStatus.RUNNING


async def test_failing_or_hanging_start_command_fails_nothing(tmp_path: Path) -> None:
    paths, _layout, fake, _record = _setup_existing(tmp_path)
    fake.exec_results[("sh", "start.sh")] = ExecResult(3, False, "boom")
    engine = engine_with_specs(paths, fake)
    outcome = await asyncio.wait_for(
        call_operation(engine, paths, "start", "main"), timeout=10
    )
    assert outcome["status"] == "done"
    reports = outcome["result"]["startCommands"]
    assert reports[0]["outcome"] == "exited-non-zero"
    assert reports[0]["exitStatus"] == 3
    assert reports[0]["outputTail"] == "boom"

    # A timed-out start command is reported and the operation still finishes.
    paths2, _l2, fake2, _r2 = _setup_existing(tmp_path / "second")
    fake2.exec_results[("sh", "start.sh")] = ExecResult(None, True, "")
    engine2 = engine_with_specs(paths2, fake2)
    outcome2 = await asyncio.wait_for(
        call_operation(engine2, paths2, "start", "main"), timeout=10
    )
    assert outcome2["status"] == "done"
    assert outcome2["result"]["startCommands"][0]["outcome"] == "timed-out"
    assert outcome2["result"]["startCommands"][0]["exitStatus"] is None


async def test_contract_check_runs_at_each_start(tmp_path: Path) -> None:
    """A recorded definition failing the contract check is refused unnamed-start."""
    paths, _layout_root, fake, record = _setup_existing(tmp_path)
    # Record a hidden path outside the layout: regenerated check must fail.
    bad = dataclasses.replace(
        record,
        container=dataclasses.replace(record.container, hidden=(Path("/elsewhere"),)),  # type: ignore[union-attr]
    )
    write_workspace_record(paths, bad)
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "boundary-contract-failed"
    assert fake.containers["cid-1"].status is ContainerStatus.EXITED
    assert all(call[0] != "start" for call in fake.calls)


async def test_start_of_a_stopped_container_remakes_a_removed_hidden_wrapper_then_removes_it(
    tmp_path: Path,
) -> None:
    """Removed hidden sibling/product dirs are window-made, then gone (D5.G63/64)."""
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    sibling = layout_root / "finecode" / "other"
    sibling.mkdir(parents=True)
    _ = (sibling / "secret.txt").write_text("x", encoding="utf-8")
    other_wrapper = layout_root / "otherprod" / "w"
    other_wrapper.mkdir(parents=True)
    hidden = (sibling, other_wrapper)
    record = attach_container(
        paths, layout_root, "main", container_id="cid-1", hidden=hidden
    )
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root, hidden),
            project="fch-proj",
        )
    )
    shutil.rmtree(sibling)
    shutil.rmtree(layout_root / "otherprod")
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "done"
    assert not sibling.exists()
    assert not (layout_root / "otherprod").exists()
    assert fake.engine_made == []
    _ = record


async def test_symlink_or_file_at_a_hidden_path_refuses_the_start_and_changes_nothing(
    tmp_path: Path,
) -> None:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    sibling = layout_root / "finecode" / "other"
    sibling.parent.mkdir(parents=True, exist_ok=True)
    sibling.symlink_to(layout_root / ".shared", target_is_directory=True)
    record = attach_container(
        paths, layout_root, "main", container_id="cid-1", hidden=(sibling,)
    )
    before = read_workspace_record(paths, "finecode", "main")
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root, (sibling,)),
            project="fch-proj",
        )
    )
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "hidden-path-unsafe"
    assert str(sibling) in str(outcome["concerns"])
    assert fake.containers["cid-1"].status is ContainerStatus.EXITED
    assert all(call[0] != "start" for call in fake.calls)
    assert read_workspace_record(paths, "finecode", "main") == before
    _ = record


async def test_misplaced_mount_after_the_engine_start_stops_it_and_names_it(
    tmp_path: Path,
) -> None:
    """Symlink to the held wrapper planted mid-start: stopped, held-covered named."""
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    wrapper = layout_root / "finecode" / "main"
    sibling = layout_root / "finecode" / "other"
    _ = attach_container(
        paths, layout_root, "main", container_id="cid-1", hidden=(sibling,)
    )
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout_root, (sibling,)),
            project="fch-proj",
        )
    )
    gate = fake.gate("start")

    async def plant() -> None:
        await asyncio.sleep(0.1)
        if sibling.is_dir() and not sibling.is_symlink():
            sibling.rmdir()
        sibling.symlink_to(wrapper, target_is_directory=True)
        gate.set()

    engine = engine_with_specs(paths, fake)
    task = asyncio.create_task(call_operation(engine, paths, "start", "main"))
    await plant()
    outcome = await asyncio.wait_for(task, timeout=10)
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "boundary-contract-failed"
    assert outcome["concerns"].get("condition") == "held-covered"
    assert outcome["concerns"].get("path") == str(wrapper)
    assert fake.containers["cid-1"].status is ContainerStatus.EXITED

    # With the stop failing, the outcome is interrupted instead.
    paths2 = make_paths(tmp_path / "second")
    layout2 = make_layout(tmp_path / "second")
    _ = register_product(paths2, layout2)
    wrapper2 = layout2 / "finecode" / "main"
    sibling2 = layout2 / "finecode" / "other"
    _ = attach_container(
        paths2, layout2, "main", container_id="cid-1", hidden=(sibling2,)
    )
    fake2 = FakeEngine(paths2)
    _ = fake2.add_container(
        make_container(
            "cid-1",
            ContainerStatus.EXITED,
            mounts=layout_mounts(layout2, (sibling2,)),
            project="fch-proj",
        )
    )
    fake2.fail_on.add("stop")
    gate2 = fake2.gate("start")

    async def plant2() -> None:
        await asyncio.sleep(0.1)
        if sibling2.is_dir() and not sibling2.is_symlink():
            sibling2.rmdir()
        sibling2.symlink_to(wrapper2, target_is_directory=True)
        gate2.set()

    engine2 = engine_with_specs(paths2, fake2)
    task2 = asyncio.create_task(call_operation(engine2, paths2, "start", "main"))
    await plant2()
    outcome2 = await asyncio.wait_for(task2, timeout=10)
    assert outcome2["status"] == "interrupted"


async def test_engine_start_refused_or_unanswered_on_an_existing_container(
    tmp_path: Path,
) -> None:
    paths, _layout, fake, _record = _setup_existing(tmp_path)
    fake.fail_on.add("start")
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "start-failed"
    assert "start refused" in str(outcome["concerns"])

    paths2, _l2, fake2, _r2 = _setup_existing(tmp_path / "second")
    fake2.unavailable_on.add("start")
    engine2 = engine_with_specs(paths2, fake2)
    outcome2 = await call_operation(engine2, paths2, "start", "main")
    assert outcome2["status"] == "interrupted"
