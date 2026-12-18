"""Migration before a start: D13.when meets D5.start.

A refused or unfinished migration never stops a start: the boundary
starts with the clone under hub and the result names the clone. A
successful migration finishes before the engine starts anything, and
a cancel leaves the start interrupted for its repeat to finish both.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import typing
from pathlib import Path, PurePosixPath

from finecode_hub.boundaries.engine import ContainerStatus, MountInfo, MountKind
from finecode_hub.boundaries.remote_migration import journal_path, read_journal
from finecode_hub.engine import Engine
from finecode_hub.model import CallRequest, ProgressEvent, Started
from tests.support.boundary_hub import (
    PRODUCT,
    attach_container,
    call_operation,
    engine_with_specs,
    layout_mounts,
    make_container,
    make_layout,
    make_paths,
    register_product,
    wait_for_outcome,
)
from tests.support.fake_engine import FakeEngine


def _git(repo: Path, *args: str) -> bytes:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        check=False,
        timeout=120,
    )
    assert completed.returncode == 0, (args, completed.stderr.decode("utf-8"))
    return completed.stdout


def _make_store(base: Path) -> Path:
    origin = base / "origin"
    _ = origin.mkdir(parents=True)
    _ = _git(origin, "init", "-q")
    _ = _git(origin, "config", "user.name", "Test")
    _ = _git(origin, "config", "user.email", "test@example.com")
    _ = _git(origin, "config", "commit.gpgsign", "false")
    _ = _git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
    _ = (origin / "a.txt").write_text("a\n", encoding="utf-8")
    _ = _git(origin, "add", "-A")
    _ = _git(origin, "commit", "-q", "-m", "one")
    bare = base / "store"
    _ = _git(base, "clone", "-q", "--bare", str(origin), str(bare))
    return bare


def _clone(store: Path, destination: Path) -> Path:
    _ = _git(
        destination.parent, "clone", "-q", "--origin=hub", str(store), str(destination)
    )
    return destination


class _Setup(typing.NamedTuple):
    paths: typing.Any
    layout: Path
    fake: FakeEngine
    engine: Engine
    wrapper: Path
    source: Path


def _setup(
    base: Path, *, own_status: ContainerStatus = ContainerStatus.EXITED
) -> tuple[_Setup, Path]:
    paths = make_paths(base)
    layout = make_layout(base)
    _ = register_product(paths, layout)
    _ = attach_container(paths, layout, "main", container_id="cid-1")
    wrapper = layout / PRODUCT / "main"
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1", own_status, mounts=layout_mounts(layout), project="fch-proj"
        )
    )
    engine = engine_with_specs(paths, fake)
    store = _make_store(base / "git")
    return (
        _Setup(
            paths=paths,
            layout=layout,
            fake=fake,
            engine=engine,
            wrapper=wrapper,
            source=wrapper / "source",
        ),
        store,
    )


def _config(setup: _Setup) -> bytes:
    return (setup.source / ".git" / "config").read_bytes()


async def test_start_migrates_before_the_engine_start(tmp_path: Path) -> None:
    setup, store = _setup(tmp_path)
    _ = _clone(store, setup.source)
    seen_at_start: list[bytes] = []
    original_start = setup.fake.start

    async def snapshot_start(container_id: str) -> None:
        seen_at_start.append(_config(setup))
        await original_start(container_id)

    setup.fake.start = snapshot_start
    outcome = await call_operation(setup.engine, setup.paths, "start", "main")
    assert outcome["status"] == "done", outcome
    assert b'[remote "store"]' in _config(setup)
    assert b'[remote "hub"]' not in _config(setup)
    assert seen_at_start and b'[remote "store"]' in seen_at_start[0]
    migration = outcome["result"]["remoteMigration"]
    assert [(m["repository"], m["state"]) for m in migration] == [(".", "migrated")]


async def test_refused_migration_lets_the_start_go_ahead(tmp_path: Path) -> None:
    # A clone the Hub cannot edit (reftable layout).
    setup, store = _setup(tmp_path / "reftable")
    clone = _clone(store, setup.source)
    _ = _git(clone, "config", "extensions.refstorage", "reftable")
    outcome = await call_operation(setup.engine, setup.paths, "start", "main")
    assert outcome["status"] == "done", outcome
    assert outcome["result"]["boundaryState"] == "running"
    assert b'[remote "hub"]' in _config(setup)
    migration = outcome["result"]["remoteMigration"]
    assert [(m["repository"], m["state"], m["cause"]) for m in migration] == [
        (".", "refused", "reftable")
    ]

    # A foreign paused container holding the wrapper.
    setup, store = _setup(tmp_path / "foreign")
    _ = _clone(store, setup.source)
    _ = setup.fake.add_container(
        make_container(
            "foreign-1",
            ContainerStatus.PAUSED,
            mounts=(MountInfo(MountKind.BIND, str(setup.wrapper), str(setup.wrapper)),),
            project="other-proj",
        )
    )
    outcome = await call_operation(setup.engine, setup.paths, "start", "main")
    assert outcome["status"] == "done", outcome
    assert outcome["result"]["boundaryState"] == "running"
    assert b'[remote "hub"]' in _config(setup)
    migration = outcome["result"]["remoteMigration"]
    assert [(m["repository"], m["state"], m["reason"]) for m in migration] == [
        (".", "refused", "boundary-not-stopped")
    ]
    assert migration[0]["boundaryState"] == "partly-stopped"


async def test_unfinished_migration_lets_the_start_go_ahead(
    tmp_path: Path,
) -> None:
    setup, store = _setup(tmp_path)
    clone = _clone(store, setup.source)
    _ = _git(clone, "pack-refs", "--all")
    _ = (clone / ".git" / "packed-refs.lock").write_bytes(b"held\n")
    outcome = await call_operation(setup.engine, setup.paths, "start", "main")
    assert outcome["status"] == "done", outcome
    migration = outcome["result"]["remoteMigration"]
    assert [(m["repository"], m["state"], m["cause"]) for m in migration] == [
        (".", "unfinished", "locked")
    ]
    journal = read_journal(setup.paths, PRODUCT, "main")
    assert journal is not None
    assert journal.clones[PurePosixPath(".")].state.value == "unfinished"


class _CancellingSink:
    """Cancels the operation on its first remote-migration progress."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.closed = False
        self.seen = False

    def progress(self, event: ProgressEvent) -> None:
        if self.seen or not event.message.startswith("remote migration"):
            return
        self.seen = True
        self.engine.cancel(event.operation_id)

    def finished(self, event: typing.Any) -> None:
        pass


async def test_cancel_during_start_migration_leaves_start_interrupted_and_repeat_finishes_both(
    tmp_path: Path,
) -> None:
    setup, store = _setup(tmp_path)
    _ = _clone(store, setup.source)
    sink = _CancellingSink(setup.engine)
    request = CallRequest(
        operation="start",
        target={"product": PRODUCT, "workspace": "main"},
        params={},
        subscribe=True,
    )
    started = await setup.engine.call(request, subscriber=sink)
    assert isinstance(started, Started)
    for _ in range(300):
        if sink.seen:
            break
        await asyncio.sleep(0.01)
    assert sink.seen
    outcome = await wait_for_outcome(setup.paths, f"{PRODUCT}/main")
    assert outcome["status"] == "interrupted", outcome
    assert outcome["reason"] == "operation-cancelled", outcome
    config = _config(setup)
    assert (b'[remote "hub"]' in config) != (b'[remote "store"]' in config)
    repeated = await call_operation(setup.engine, setup.paths, "start", "main")
    assert repeated["status"] == "done", repeated
    assert repeated["result"]["repeated"] is True
    assert b'[remote "store"]' in _config(setup)
    migration = repeated["result"]["remoteMigration"]
    assert [(m["repository"], m["state"]) for m in migration] == [(".", "migrated")]


async def test_migrated_clone_is_skipped_by_later_starts(tmp_path: Path) -> None:
    setup, store = _setup(tmp_path)
    _ = _clone(store, setup.source)
    first = await call_operation(setup.engine, setup.paths, "start", "main")
    assert first["status"] == "done", first
    setup.fake.set_status("cid-1", ContainerStatus.EXITED)
    with (setup.source / ".git" / "config").open("ab") as handle:
        _ = handle.write(f'[remote "hub"]\n\turl = {store}\n'.encode())
    second = await call_operation(setup.engine, setup.paths, "start", "main")
    assert second["status"] == "done", second
    assert second["result"]["remoteMigration"] == []
    assert b'[remote "hub"]' in _config(setup)


async def test_refused_start_runs_no_migration(tmp_path: Path) -> None:
    setup, store = _setup(tmp_path, own_status=ContainerStatus.PAUSED)
    _ = _clone(store, setup.source)
    before = _config(setup)
    outcome = await call_operation(setup.engine, setup.paths, "start", "main")
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "boundary-partly-stopped", outcome
    assert _config(setup) == before
    assert not journal_path(setup.paths, PRODUCT, "main").exists()
