"""The migrate_remote operation: holders, refusals and cancellation.

A migration edits every clone of a workspace, so it must never run
under a container holding the wrapper, never while another operation
owns the workspace, and a cancel must leave the clone under exactly
one remote name with nothing refusing the next attempt.
"""

from __future__ import annotations

import asyncio
import collections.abc
import dataclasses
import os
import signal
import subprocess
import sys
import typing
from pathlib import Path, PurePosixPath

import pytest

from finecode_hub.api_types import OperationScope
from finecode_hub.boundaries.engine import ContainerStatus, MountInfo, MountKind
from finecode_hub.boundaries.records import WorkspacePhase, write_workspace_record
from finecode_hub.boundaries.remote_migration import CloneMigrationState, read_journal
from finecode_hub.engine import Engine, OperationCatalogue
from finecode_hub.errors import HubRefusal
from finecode_hub.model import CallRequest, ProgressEvent, Started
from finecode_hub.products.definition import RepositoryDef
from finecode_hub.products.records import write_product_data
from finecode_hub.records import IfServerDies
from tests.support.boundary_hub import (
    PRODUCT,
    attach_container,
    call_operation,
    engine_with_specs,
    entries,
    layout_mounts,
    make_container,
    make_layout,
    make_paths,
    register_product,
    wait_for_outcome,
)
from tests.support.fake_engine import FakeEngine
from tests.support.ops import make_hanging, make_spec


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
    _ = destination.parent.mkdir(parents=True, exist_ok=True)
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
    base: Path,
    *,
    nested: bool = False,
    own_status: ContainerStatus = ContainerStatus.EXITED,
) -> tuple[_Setup, Path]:
    paths = make_paths(base)
    layout = make_layout(base)
    data = register_product(paths, layout)
    if nested:
        url = data.definition.repositories[0].url
        definition = dataclasses.replace(
            data.definition,
            repositories=(
                RepositoryDef(path=PurePosixPath("."), url=url, optional=False),
                RepositoryDef(path=PurePosixPath("sub"), url=url, optional=True),
            ),
        )
        write_product_data(
            paths, PRODUCT, dataclasses.replace(data, definition=definition)
        )
    record = attach_container(paths, layout, "main", container_id="cid-1")
    wrapper = layout / PRODUCT / "main"
    fake = FakeEngine(paths)
    _ = fake.add_container(
        make_container(
            "cid-1", own_status, mounts=layout_mounts(layout), project="fch-proj"
        )
    )
    engine = engine_with_specs(paths, fake)
    store = _make_store(base / "git")
    _ = record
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


def _remote_url(clone: Path, remote: str) -> bytes:
    return _git(clone, "config", "--get", f"remote.{remote}.url").strip()


def _journal_state(setup: _Setup, repository: str) -> str:
    journal = read_journal(setup.paths, PRODUCT, "main")
    assert journal is not None
    return journal.clones[PurePosixPath(repository)].state.value


async def _wait_for(condition: collections.abc.Callable[[], bool]) -> None:
    for _ in range(300):
        if condition():
            return
        await asyncio.sleep(0.01)
    assert condition(), "condition not met within 3 s"


async def _call_refused(
    engine: Engine, operation: str, workspace: str, *, product: str = PRODUCT
) -> HubRefusal:
    request = CallRequest(
        operation=operation,
        target={"product": product, "workspace": workspace},
        params={},
        subscribe=False,
    )
    with pytest.raises(HubRefusal) as exc_info:
        _ = await engine.call(request, subscriber=None)
    return exc_info.value


async def test_stopped_workspace_is_migrated_with_nested_clones(
    tmp_path: Path,
) -> None:
    setup, store = _setup(tmp_path, nested=True)
    _ = _clone(store, setup.source)
    _ = _clone(store, setup.source / "sub")
    outcome = await call_operation(setup.engine, setup.paths, "migrate_remote", "main")
    assert outcome["status"] == "done", outcome
    clones = outcome["result"]["clones"]
    assert [(c["repository"], c["state"]) for c in clones] == [
        (".", "migrated"),
        ("sub", "migrated"),
    ]
    assert _journal_state(setup, ".") == "migrated"
    assert _journal_state(setup, "sub") == "migrated"
    assert _remote_url(setup.source, "store")
    assert _remote_url(setup.source / "sub", "store")


async def test_holding_boundary_states_refuse_naming_the_state(
    tmp_path: Path,
) -> None:
    cases: list[tuple[str, ContainerStatus | None, str, str, str]] = [
        # case, own status, reason, boundaryState, container
        (
            "own-running",
            ContainerStatus.RUNNING,
            "boundary-not-stopped",
            "running",
            "cid-1",
        ),
        (
            "own-paused",
            ContainerStatus.PAUSED,
            "boundary-not-stopped",
            "partly-stopped",
            "cid-1",
        ),
    ]
    for case, status, reason, state, container in cases:
        assert status is not None
        setup, store = _setup(tmp_path / case, own_status=status)
        _ = _clone(store, setup.source)
        outcome = await call_operation(
            setup.engine, setup.paths, "migrate_remote", "main"
        )
        assert outcome["status"] == "failed", (case, outcome)
        assert outcome["reason"] == reason, (case, outcome)
        assert outcome["concerns"]["boundaryState"] == state, (case, outcome)
        assert outcome["concerns"]["container"] == container, (case, outcome)
        assert _remote_url(setup.source, "hub")
        journal = read_journal(setup.paths, PRODUCT, "main")
        assert journal is not None
        entry = journal.clones[PurePosixPath(".")]
        assert entry.state is CloneMigrationState.REFUSED
        assert entry.boundary_state is not None and entry.boundary_state.value == state
        assert entry.container == container

    # The engine listing fails: unobservable.
    setup, store = _setup(tmp_path / "unobservable")
    _ = _clone(store, setup.source)
    setup.fake.unavailable_on.add("list_containers")
    outcome = await call_operation(setup.engine, setup.paths, "migrate_remote", "main")
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "engine-unobservable", outcome
    assert _remote_url(setup.source, "hub")
    assert _journal_state(setup, ".") == "refused"

    # A foreign running container holding the wrapper.
    setup, store = _setup(tmp_path / "foreign")
    _ = _clone(store, setup.source)
    _ = setup.fake.add_container(
        make_container(
            "foreign-1",
            ContainerStatus.RUNNING,
            mounts=(MountInfo(MountKind.BIND, str(setup.wrapper), str(setup.wrapper)),),
            project="other-proj",
        )
    )
    outcome = await call_operation(setup.engine, setup.paths, "migrate_remote", "main")
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "foreign-boundary-running", outcome
    assert outcome["concerns"]["boundaryState"] == "running", outcome
    assert outcome["concerns"]["container"] == "foreign-1", outcome
    assert _remote_url(setup.source, "hub")

    # Another workspace's Hub-started container that does not hide this wrapper.
    setup, store = _setup(tmp_path / "other-hub")
    _ = _clone(store, setup.source)
    _ = attach_container(
        setup.paths,
        setup.layout,
        "other",
        container_id="hub-other",
        project="fch-other",
    )
    _ = setup.fake.add_container(
        make_container(
            "hub-other",
            ContainerStatus.RUNNING,
            mounts=layout_mounts(setup.layout),
            project="fch-other",
        )
    )
    outcome = await call_operation(setup.engine, setup.paths, "migrate_remote", "main")
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "boundary-not-stopped", outcome
    assert outcome["concerns"]["boundaryState"] == "running", outcome
    assert outcome["concerns"]["container"] == "hub-other", outcome
    assert _remote_url(setup.source, "hub")


async def test_refused_clone_is_named_and_the_others_still_migrate(
    tmp_path: Path,
) -> None:
    setup, store = _setup(tmp_path, nested=True)
    _ = _clone(store, setup.source)
    sub = _clone(store, setup.source / "sub")
    _ = _git(sub, "config", "extensions.worktreeConfig", "true")
    outcome = await call_operation(setup.engine, setup.paths, "migrate_remote", "main")
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "remote-migration-refused", outcome
    assert outcome["concerns"]["repository"] == "sub", outcome
    assert outcome["concerns"]["cause"] == "worktree-config", outcome
    assert _journal_state(setup, ".") == "migrated"
    assert _journal_state(setup, "sub") == "refused"
    assert _remote_url(setup.source, "store")


async def test_archived_running_or_interrupted_workspace_is_refused(
    tmp_path: Path,
) -> None:
    # Archived (removed) workspace: the run refuses workspace-removed.
    setup, store = _setup(tmp_path / "archived")
    _ = _clone(store, setup.source)
    record = attach_container(setup.paths, setup.layout, "main", container_id="cid-1")
    removed = dataclasses.replace(record, phase=WorkspacePhase.REMOVED)
    write_workspace_record(setup.paths, removed)
    outcome = await call_operation(setup.engine, setup.paths, "migrate_remote", "main")
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "workspace-removed", outcome
    assert _remote_url(setup.source, "hub")

    # A running hanging operation on the same workspace, and a running
    # product operation, each refuse migrate_remote operation-running.
    setup, store = _setup(tmp_path / "running")
    _ = _clone(store, setup.source)
    gate = asyncio.Event()
    from finecode_hub.boundaries.ops import boundary_specs  # noqa: PLC0415

    catalogue = OperationCatalogue(
        [
            *boundary_specs(setup.paths, setup.fake),
            make_spec(
                "hang",
                OperationScope.WORKSPACE,
                run=make_hanging(gate),
                if_server_dies=IfServerDies.INTERRUPTED,
            ),
            make_spec(
                "hangprod",
                OperationScope.PRODUCT,
                run=make_hanging(gate),
                if_server_dies=IfServerDies.INTERRUPTED,
                initial_workspace_exclusion=True,
            ),
        ]
    )
    engine = Engine(paths=setup.paths, catalogue=catalogue, release="0.1.0")
    hanging = await engine.call(
        CallRequest(
            operation="hang",
            target={"product": PRODUCT, "workspace": "main"},
            params={},
            subscribe=False,
        ),
        subscriber=None,
    )
    assert isinstance(hanging, Started)
    refused = await _call_refused(engine, "migrate_remote", "main")
    assert refused.reason.value == "operation-running"
    gate.set()
    _ = await wait_for_outcome(setup.paths, f"{PRODUCT}/main")
    prod = await engine.call(
        CallRequest(
            operation="hangprod",
            target={"product": PRODUCT, "workspace": None},
            params={},
            subscribe=False,
        ),
        subscriber=None,
    )
    assert isinstance(prod, Started)
    refused = await _call_refused(engine, "migrate_remote", "main")
    assert refused.reason.value == "operation-running"
    gate.set()
    assert _remote_url(setup.source, "hub")

    # An interrupted start pending on the workspace refuses it.
    setup, store = _setup(tmp_path / "interrupted")
    _ = _clone(store, setup.source)
    import json as _json  # noqa: PLC0415

    entry = {
        "id": "e-start",
        "operation": "start",
        "scope": "workspace",
        "product": PRODUCT,
        "workspace": "main",
        "install": "0" * 16,
        "release": "0.1.0",
        "server_pid": 1,
        "server_started": 0.0,
        "started_at": "2026-12-18T00:00:00+00:00",
        "excludes_workspaces": False,
        "if_server_dies": "interrupted",
        "status": "interrupted",
        "interrupted_reason": "operation-cancelled",
    }
    _ = setup.paths.operations_path.write_text(
        _json.dumps({"format": 1, "entries": [entry], "outcomes": {}}),
        encoding="utf-8",
    )
    refused = await _call_refused(setup.engine, "migrate_remote", "main")
    assert refused.reason.value == "operation-interrupted"
    assert _remote_url(setup.source, "hub")


class _CancellingSink:
    """Cancels (or stops) the operation on its first progress event."""

    def __init__(self, engine: Engine, action: str) -> None:
        self.engine = engine
        self.action = action
        self.events: list[ProgressEvent] = []
        self.closed = False
        self.refusal: HubRefusal | None = None
        self._fired = False
        self.finished_event: typing.Any = None
        self._stop_task: asyncio.Task[None] | None = None

    def progress(self, event: ProgressEvent) -> None:
        self.events.append(event)
        if self._fired or not event.message.startswith("remote migration"):
            return
        self._fired = True
        if self.action == "cancel":
            self.engine.cancel(event.operation_id)
        else:
            self._stop_task = asyncio.ensure_future(self._stop())

    async def _stop(self) -> None:
        try:
            _ = await self.engine.call(
                CallRequest(
                    operation="stop",
                    target={"product": PRODUCT, "workspace": "main"},
                    params={},
                    subscribe=False,
                ),
                subscriber=None,
            )
        except HubRefusal as exc:
            self.refusal = exc

    def finished(self, event: typing.Any) -> None:
        self.finished_event = event


async def test_stop_while_migration_runs_is_refused_operation_running(
    tmp_path: Path,
) -> None:
    setup, store = _setup(tmp_path)
    _ = _clone(store, setup.source)
    sink = _CancellingSink(setup.engine, "stop")
    request = CallRequest(
        operation="migrate_remote",
        target={"product": PRODUCT, "workspace": "main"},
        params={},
        subscribe=True,
    )
    started = await setup.engine.call(request, subscriber=sink)
    assert isinstance(started, Started)
    outcome = await wait_for_outcome(setup.paths, f"{PRODUCT}/main")
    assert outcome["status"] == "done", outcome
    await _wait_for(lambda: sink.refusal is not None)
    assert sink.refusal is not None
    assert sink.refusal.reason.value == "operation-running"
    assert sink.refusal.concerns.get("operation") == "migrate_remote"


async def test_cancel_midway_leaves_one_remote_refuses_nothing_and_rerun_finishes(
    tmp_path: Path,
) -> None:
    setup, store = _setup(tmp_path)
    clone = _clone(store, setup.source)
    sha = _git(clone, "rev-parse", "refs/remotes/hub/main").strip().decode()
    for index in range(40):
        _ = _git(clone, "update-ref", f"refs/remotes/hub/topic{index}", sha)
    sink = _CancellingSink(setup.engine, "cancel")
    request = CallRequest(
        operation="migrate_remote",
        target={"product": PRODUCT, "workspace": "main"},
        params={},
        subscribe=True,
    )
    started = await setup.engine.call(request, subscriber=sink)
    assert isinstance(started, Started)
    outcome = await wait_for_outcome(setup.paths, f"{PRODUCT}/main")
    assert outcome["status"] == "failed", outcome
    assert outcome["reason"] == "operation-cancelled", outcome
    assert all(entry["id"] != started.operation_id for entry in entries(setup.paths))
    config = (clone / ".git" / "config").read_bytes()
    has_hub = b'[remote "hub"]' in config
    has_store = b'[remote "store"]' in config
    assert has_hub != has_store
    named = "hub" if has_hub else "store"
    refs = _git(clone, "for-each-ref", f"refs/remotes/{named}")
    assert f"refs/remotes/{named}/main".encode() in refs
    assert _journal_state(setup, ".") == "unfinished"
    outcome = await call_operation(setup.engine, setup.paths, "migrate_remote", "main")
    assert outcome["status"] == "done", outcome
    assert _journal_state(setup, ".") == "migrated"
    assert _remote_url(clone, "store")


async def test_migrations_of_two_workspaces_run_as_separate_operations(
    tmp_path: Path,
) -> None:
    setup, store = _setup(tmp_path)
    _ = _clone(store, setup.source)
    _ = attach_container(setup.paths, setup.layout, "other", container_id="cid-2")
    _ = setup.fake.add_container(
        make_container(
            "cid-2",
            ContainerStatus.EXITED,
            mounts=layout_mounts(setup.layout),
            project="fch-proj",
        )
    )
    other_source = setup.layout / PRODUCT / "other" / "source"
    _ = _clone(store, other_source)
    gate = asyncio.Event()
    from finecode_hub.boundaries.ops import boundary_specs  # noqa: PLC0415

    catalogue = OperationCatalogue(
        [
            *boundary_specs(setup.paths, setup.fake),
            make_spec(
                "hang",
                OperationScope.WORKSPACE,
                run=make_hanging(gate),
                if_server_dies=IfServerDies.INTERRUPTED,
            ),
        ]
    )
    engine = Engine(paths=setup.paths, catalogue=catalogue, release="0.1.0")
    hanging = await engine.call(
        CallRequest(
            operation="hang",
            target={"product": PRODUCT, "workspace": "main"},
            params={},
            subscribe=False,
        ),
        subscriber=None,
    )
    assert isinstance(hanging, Started)
    refused = await _call_refused(engine, "migrate_remote", "main")
    assert refused.reason.value == "operation-running"
    outcome = await call_operation(engine, setup.paths, "migrate_remote", "other")
    assert outcome["status"] == "done", outcome
    gate.set()


def _run_killed_child(script: str) -> tuple[int, bytes]:
    child = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(Path(__file__).resolve().parents[3]),
    )
    try:
        _stdout, stderr = child.communicate(timeout=60)
    finally:
        if child.poll() is None:
            child.kill()
            _ = child.wait(timeout=10)
    return child.returncode if child.returncode is not None else -1, stderr


def _remove_stale_locks(clone: Path) -> None:
    for stale in (clone / ".git").rglob("*.lock"):
        _ = stale.unlink(missing_ok=True)


async def test_server_killed_midway_refuses_nothing_and_overview_names_unfinished(
    tmp_path: Path,
) -> None:
    """A server killed mid-migration leaves no refusal and an unfinished journal."""
    setup, store = _setup(tmp_path)
    clone = _clone(store, setup.source)
    sha = _git(clone, "rev-parse", "refs/remotes/hub/main").strip().decode()
    for index in range(40):
        _ = _git(clone, "update-ref", f"refs/remotes/hub/topic{index}", sha)
    script = (
        "import asyncio, os, pathlib, signal, sys\n"
        "sys.path.insert(0, 'finecode_hub/src')\n"
        "sys.path.insert(0, 'finecode_hub')\n"
        "count = [0]\n"
        "def _is_git_write(args):\n"
        "    return any('/.git/' in str(a) for a in args)\n"
        "def _wrap(name):\n"
        "    real = getattr(os, name)\n"
        "    def wrapper(*a, **k):\n"
        "        if _is_git_write(a):\n"
        "            count[0] += 1\n"
        "            if count[0] == 3:\n"
        "                os.kill(os.getpid(), signal.SIGKILL)\n"
        "        return real(*a, **k)\n"
        "    return wrapper\n"
        "for _name in ('replace', 'rename', 'unlink', 'rmdir'):\n"
        "    setattr(os, _name, _wrap(_name))\n"
        "from finecode_hub.boundaries.ops import boundary_specs\n"
        "from finecode_hub.engine import Engine, OperationCatalogue\n"
        "from finecode_hub.model import CallRequest\n"
        "from finecode_hub.paths import HubPaths, InstallIdentity\n"
        "from tests.support.fake_engine import FakeEngine\n"
        f"paths = HubPaths(state_dir=pathlib.Path({str(setup.paths.state_dir)!r}), install=InstallIdentity(id='0000000000000000', prefix=pathlib.Path('/tmp')))\n"
        "async def main():\n"
        "    engine = Engine(paths=paths, catalogue=OperationCatalogue(boundary_specs(paths, FakeEngine(paths))), release='0.1.0', container_engine=FakeEngine(paths))\n"
        "    await engine.call(CallRequest(operation='migrate_remote', target={'product': 'finecode', 'workspace': 'main'}, params={}, subscribe=False), subscriber=None)\n"
        "    await asyncio.sleep(3600)\n"
        "asyncio.run(main())\n"
    )
    returncode, stderr = await asyncio.to_thread(_run_killed_child, script)
    assert returncode == -signal.SIGKILL, stderr.decode("utf-8", "replace")
    # Nothing refuses the next operation; the journal names the clone unfinished.
    assert all(entry.get("status") != "interrupted" for entry in entries(setup.paths))
    from finecode_hub.boundaries.ops import boundary_specs as _specs  # noqa: PLC0415

    overview_engine = Engine(
        paths=setup.paths,
        catalogue=OperationCatalogue(_specs(setup.paths, setup.fake)),
        release="0.1.0",
        container_engine=setup.fake,
    )
    overview = await overview_engine.overview_with_boundaries()
    view = next(v for v in overview.workspaces if v.workspace == "main")
    assert [(m.repository, m.state) for m in view.remote_migration] == [
        (".", "unfinished")
    ]
    # The kill left the lock it was holding; its owner is dead, so the
    # stale lock files it left under the clone are removed by hand.
    _remove_stale_locks(clone)
    outcome = await call_operation(setup.engine, setup.paths, "migrate_remote", "main")
    assert outcome["status"] == "done", outcome
    assert _journal_state(setup, ".") == "migrated"
