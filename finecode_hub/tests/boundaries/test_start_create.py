"""Start's creation path (Task 4.12c)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import shutil
import typing
from pathlib import Path

import pytest

from finecode_hub.boundaries.engine import ContainerStatus, ExecResult
from finecode_hub.boundaries.environment import command_environment
from finecode_hub.boundaries.records import (
    WorkspacePhase,
    read_workspace_record,
)
from finecode_hub.boundaries.targets import listed_empty_paths
from finecode_hub.errors import HubRefusal
from finecode_hub.model import CallRequest
from finecode_hub.paths import HubPaths
from tests.support.boundary_hub import (
    attach_container,
    call_operation,
    container_settings,
    engine_with_specs,
    make_container,
    make_layout,
    make_paths,
    register_product,
)
from tests.support.fake_engine import FakeEngine
from tests.support.workspaces import make_workspace


def _setup(
    tmp_path: Path, *, settings: typing.Any = None
) -> tuple[HubPaths, Path, FakeEngine]:
    paths = make_paths(tmp_path)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root, settings=settings)
    _ = make_workspace(paths, layout_root, "finecode", "main")
    fake = FakeEngine(paths)
    return paths, layout_root, fake


async def test_new_container_is_created_started_prepared_then_launched(
    tmp_path: Path,
) -> None:
    paths, layout_root, fake = _setup(tmp_path)
    sibling = layout_root / "finecode" / "sibling"
    sibling.mkdir(parents=True)
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "done", outcome
    assert outcome["result"]["created"] is True
    names = [call[0] for call in fake.calls]
    order = ["pull", "create", "start"]
    positions = [names.index(name) for name in order]
    assert positions == sorted(positions)
    exec_argvs = [
        typing.cast(tuple[typing.Any, ...], call)[2]
        for call in fake.calls
        if call[0] == "exec" and len(call) > 2
    ]
    assert ("sh", "prepare.sh") in exec_argvs
    assert ("sh", "start.sh") in exec_argvs
    assert exec_argvs.index(("sh", "prepare.sh")) < exec_argvs.index(("sh", "start.sh"))
    record = read_workspace_record(paths, "finecode", "main")
    assert record is not None and record.container is not None
    assert (
        record.container.image_id == fake.images["example.invalid/hub-test:1"].image_id
    )
    assert (
        record.container.repo_digest
        == fake.images["example.invalid/hub-test:1"].repo_digest
    )
    assert record.container.definition_digest
    assert sibling in record.container.hidden
    assert record.container.prepare.value == "completed"


async def test_prepare_failure_removes_the_container_and_names_the_command(
    tmp_path: Path,
) -> None:
    paths, _layout, fake = _setup(tmp_path)
    fake.exec_results[("sh", "prepare.sh")] = ExecResult(3, False, "prep boom \ufffd")
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "prepare-failed"
    assert outcome["concerns"].get("command") == ["sh", "prepare.sh"]
    assert outcome["concerns"].get("exitStatus") == 3
    assert fake.containers == {}
    assert fake.networks == set()

    # A timed-out prepare command also fails and removes.
    paths2, _l2, fake2 = _setup(tmp_path / "second")
    fake2.exec_results[("sh", "prepare.sh")] = ExecResult(None, True, "")
    outcome2 = await call_operation(
        engine_with_specs(paths2, fake2), paths2, "start", "main"
    )
    assert outcome2["reason"] == "prepare-failed"
    assert fake2.containers == {}

    # The container stopping mid-prepare also fails.
    paths3, _l3, fake3 = _setup(tmp_path / "third")

    def stop_mid(argv: tuple[str, ...]) -> None:
        if argv == ("sh", "prepare.sh"):
            for cid in list(fake3.containers):
                fake3.set_status(cid, ContainerStatus.EXITED)

    fake3.on_exec = stop_mid
    outcome3 = await call_operation(
        engine_with_specs(paths3, fake3), paths3, "start", "main"
    )
    assert outcome3["reason"] == "prepare-failed"
    assert fake3.containers == {}


async def test_pull_failure_creates_nothing_and_names_the_image(tmp_path: Path) -> None:
    paths, _layout, fake = _setup(tmp_path)
    fake.fail_on.add("pull")
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "image-unavailable"
    assert outcome["concerns"].get("image") == "example.invalid/hub-test:1"
    assert fake.containers == {}


async def test_uid_mismatch_removes_the_container_naming_both_ids(
    tmp_path: Path,
) -> None:
    paths, _layout, fake = _setup(tmp_path)
    fake.exec_results[("id", "-u")] = ExecResult(0, False, "0")
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "container-user-mismatch"
    assert outcome["concerns"].get("hostUid") == os.getuid()
    assert outcome["concerns"].get("containerUid") == 0
    assert fake.containers == {}
    assert no_product_command_ran(fake)


def no_product_command_ran(fake: FakeEngine) -> bool:
    return all(
        call[2] not in (("sh", "prepare.sh"), ("sh", "start.sh"))
        for call in fake.calls
        if call[0] == "exec" and len(call) > 2
    )


async def test_rollback_names_what_it_removed_and_leaves_no_network(
    tmp_path: Path,
) -> None:
    paths, _layout, fake = _setup(tmp_path)
    fake.fail_on.add("start")
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "start-failed"
    assert fake.containers == {}
    assert fake.networks == set()
    assert "container" in outcome["concerns"]


async def test_rollback_that_cannot_reach_the_engine_leaves_it_interrupted(
    tmp_path: Path,
) -> None:
    paths, _layout, fake = _setup(tmp_path)
    fake.fail_on.add("start")
    fake.fail_on.add("remove")
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "interrupted"
    # A stop is then refused operation-interrupted (start half of D5.G60).
    engine = engine_with_specs(paths, fake)
    with pytest.raises(HubRefusal) as exc_info:
        _ = await engine.call(
            CallRequest(
                operation="stop",
                target={"product": "finecode", "workspace": "main"},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
    assert exc_info.value.reason.value == "operation-interrupted"


async def test_no_prepare_and_no_start_commands_run_nothing_inside(
    tmp_path: Path,
) -> None:
    settings = container_settings(prepare=(), start=())
    paths, _layout, fake = _setup(tmp_path, settings=settings)
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "done"
    exec_argvs = [
        typing.cast(tuple[typing.Any, ...], call)[2]
        for call in fake.calls
        if call[0] == "exec" and len(call) > 2
    ]
    product_argvs = [argv for argv in exec_argvs if argv[:1] == ("sh",)]
    assert product_argvs == []
    assert ("id", "-u") in exec_argvs


async def test_prepare_and_start_commands_see_only_the_defined_environment(
    tmp_path: Path,
) -> None:
    paths, layout_root, fake = _setup(tmp_path)
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "done"
    wrapper = layout_root / "finecode" / "main"
    expected = command_environment(wrapper, layout_root)
    for call in fake.calls:
        if (
            call[0] == "exec"
            and len(call) > 2
            and call[2] in (("sh", "prepare.sh"), ("sh", "start.sh"))
        ):
            assert call[5] == expected, call


async def test_new_start_commands_run_on_an_old_preparation(tmp_path: Path) -> None:
    paths, layout_root, fake = _setup(tmp_path)
    engine = engine_with_specs(paths, fake)
    outcome = await call_operation(engine, paths, "start", "main")
    assert outcome["status"] == "done"
    record_before = read_workspace_record(paths, "finecode", "main")
    assert record_before is not None and record_before.container is not None
    old_digest = record_before.container.product_definition_digest
    # Stop, re-confirm with a new start command, start again.
    fake.calls.clear()
    _ = await call_operation(engine, paths, "stop", "main")
    _ = register_product(
        paths,
        layout_root,
        settings=container_settings(start=(("sh", "new-start.sh"),)),
        digest="f" * 64,
    )
    fake.calls.clear()
    outcome2 = await call_operation(engine, paths, "start", "main")
    assert outcome2["status"] == "done"
    exec_argvs = [
        typing.cast(tuple[typing.Any, ...], call)[2]
        for call in fake.calls
        if call[0] == "exec" and len(call) > 2
    ]
    assert ("sh", "new-start.sh") in exec_argvs
    assert ("sh", "prepare.sh") not in exec_argvs
    record_after = read_workspace_record(paths, "finecode", "main")
    assert record_after is not None and record_after.container is not None
    assert record_after.container.product_definition_digest == old_digest


async def test_record_is_tied_to_the_container_id(tmp_path: Path) -> None:
    """A hand-made container in the same project is a leftover, never started."""
    paths, layout_root, fake = _setup(tmp_path)
    record = attach_container(paths, layout_root, "main", container_id="cid-recorded")
    _ = fake.add_container(
        make_container(
            "cid-handmade",
            ContainerStatus.EXITED,
            project=record.container.project if record.container else "fch-proj",
        )
    )
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "container-leftover"
    assert fake.containers["cid-handmade"].status is ContainerStatus.EXITED


async def test_made_directories_are_gone_before_the_first_command(
    tmp_path: Path,
) -> None:
    paths, layout_root, fake = _setup(tmp_path)
    sibling = layout_root / "finecode" / "sibling"
    sibling.mkdir(parents=True)
    seen: list[tuple[tuple[str, ...], bool, int]] = []

    def on_exec(argv: tuple[str, ...]) -> None:
        if argv[0] in ("id", "mkdir", "sh") or argv == ("cat", "/proc/self/mountinfo"):
            seen.append((argv, sibling.exists(), len(listed_empty_paths(paths))))

    fake.on_exec = on_exec
    gate = fake.gate("create")
    engine = engine_with_specs(paths, fake)
    task = asyncio.create_task(call_operation(engine, paths, "start", "main"))
    await asyncio.sleep(0.15)
    shutil.rmtree(sibling)
    gate.set()
    outcome = await asyncio.wait_for(task, timeout=10)
    assert outcome["status"] == "done", outcome
    command_seen = [entry for entry in seen if entry[0][0] in ("id", "mkdir", "sh")]
    assert command_seen, "expected execs"
    assert all(not exists and listed == 0 for _argv, exists, listed in command_seen), (
        seen
    )


async def test_window_refusal_or_failure_on_a_created_container_rolls_it_back(
    tmp_path: Path,
) -> None:
    # Symlink parent planted while create is gated.
    paths, layout_root, fake = _setup(tmp_path)
    sibling = layout_root / "finecode" / "sibling"
    sibling.mkdir(parents=True)
    other = layout_root / "otherprod"
    other_wrapper = other / "w"
    other_wrapper.mkdir(parents=True)
    gate = fake.gate("create")

    async def plant() -> None:
        await asyncio.sleep(0.1)
        shutil.rmtree(other)
        other.symlink_to(layout_root / ".shared", target_is_directory=True)
        gate.set()

    engine = engine_with_specs(paths, fake)
    task = asyncio.create_task(call_operation(engine, paths, "start", "main"))
    await plant()
    outcome = await asyncio.wait_for(task, timeout=10)
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "hidden-path-unsafe"
    assert fake.containers == {}
    record = read_workspace_record(paths, "finecode", "main")
    assert record is not None and record.container is None

    # An engine start the engine refuses also rolls back.
    paths2, _l2, fake2 = _setup(tmp_path / "second")
    fake2.fail_on.add("start")
    outcome2 = await call_operation(
        engine_with_specs(paths2, fake2), paths2, "start", "main"
    )
    assert outcome2["status"] == "failed"
    assert fake2.containers == {}

    # A mount-check failure also rolls back.
    paths3, _layout3, fake3 = _setup(tmp_path / "third")
    fake3.exec_results[("cat", "/proc/self/mountinfo")] = ExecResult(1, False, "no")
    outcome3 = await call_operation(
        engine_with_specs(paths3, fake3), paths3, "start", "main"
    )
    assert outcome3["status"] == "failed"
    assert fake3.containers == {}


async def test_new_container_does_not_hide_a_hub_made_path(tmp_path: Path) -> None:
    paths, layout_root, fake = _setup(tmp_path)
    made_dir = layout_root / "finecode" / "ghost"
    made_dir.mkdir(parents=True)
    entry = {
        "id": "entry-1",
        "install": "0" * 16,
        "operationId": "op-1",
        "product": "finecode",
        "workspace": "ghost",
        "containerId": "cid-x",
        "phase": "starting",
        "paths": [{"path": str(made_dir)}],
        "recordedAt": "2026-12-17T00:00:00+00:00",
    }
    _ = paths.made_paths_path.write_text(
        json.dumps({"format": 1, "windows": [entry]}), encoding="utf-8"
    )
    outcome = await call_operation(
        engine_with_specs(paths, fake), paths, "start", "main"
    )
    assert outcome["status"] == "done", outcome
    record = read_workspace_record(paths, "finecode", "main")
    assert record is not None and record.container is not None
    assert made_dir not in record.container.hidden
    _ = WorkspacePhase.COMPLETE
    _ = HubPaths
    _ = dataclasses.replace
