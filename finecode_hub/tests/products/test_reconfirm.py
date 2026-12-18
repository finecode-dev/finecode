"""Re-confirmation: retry the missing, keep the placed (Task 3.10).

A re-confirmation fetches every repository, builds only the stores the
record still misses, and replaces the product record atomically: a
repository already placed or confirmed existing keeps its store and is
never replaced. Nothing is fetched when a workspace operation of the
product is already running.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from finecode_jsonrpc import JsonObject

from finecode_hub.api_types import OperationScope
from finecode_hub.engine import Engine, OperationCatalogue
from finecode_hub.errors import HubRefusal
from finecode_hub.gitsafe.limits import Budget, Limits
from finecode_hub.gitsafe.repository import open_bare
from finecode_hub.gitsafe.runner import HubGit
from finecode_hub.gitsafe.urls import parse_remote_url
from finecode_hub.model import CallRequest, Started
from finecode_hub.paths import (
    HubPaths,
    InstallIdentity,
    ensure_state_dir,
    server_environment,
)
from finecode_hub.products import api as _api
from finecode_hub.products import ops as _ops
from finecode_hub.products import pipeline as _pipeline
from finecode_hub.products import records as _records
from finecode_hub.products import staging as staging_mod
from finecode_hub.products.records import read_product_data
from finecode_hub.records import (
    ProductEntry,
    RecordedOutcome,
    read_operations,
    read_registry,
    update_registry,
)
from tests.support import forge
from tests.support.definitions import CONTAINER_TABLE
from tests.support.ops import make_hanging, make_spec


def _load() -> tuple[Any, Any]:
    # Deferred attribute reads so each red test fails with an
    # AttributeError on the new names instead of a collection error.
    _spec = _ops.reconfirm_product_spec
    return _pipeline.run_reconfirmation, _spec


def _hub_and_paths(
    tmp_path: Path, log: Path, cert: Path | None = None, *, wrapper_name: str = "bin"
) -> tuple[HubPaths, HubGit, Path]:
    wrapper = forge.git_wrapper(tmp_path, wrapper_name, str(log), cert)
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )
    # The server secures the state directory at startup, before any git
    # process runs; the helper does the same so the tests start fenced.
    ensure_state_dir(paths)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    environment = dict(server_environment(paths))
    environment["PATH"] = os.pathsep.join([str(wrapper), "/usr/bin", "/bin"])
    git = HubGit(
        repositories_root=paths.repositories_dir,
        environment=environment,
        user_home=home,
    )
    return paths, git, home


def _definition(primary_url: str, second_url: str, optional: bool = True) -> bytes:
    return (
        "format = 1\n"
        'templates = ["templates/personal"]\n'
        "\n"
        "[[repositories]]\n"
        'path = "."\n'
        f'url = "{primary_url}"\n'
        "\n"
        "[[repositories]]\n"
        'path = "extensions/second"\n'
        f'url = "{second_url}"\n'
        f"optional = {'true' if optional else 'false'}\n" + CONTAINER_TABLE
    ).encode()


def _serve_primary(tmp_path: Path, definition: bytes, *, name: str = "primary") -> Path:
    primary = forge.init_repo(tmp_path / name)
    _ = forge.git(primary, "config", "user.name", "Test")
    _ = forge.git(primary, "config", "user.email", "test@example.com")
    _ = forge.git(primary, "config", "commit.gpgsign", "false")
    personal = primary / "templates" / "personal"
    personal.mkdir(parents=True, exist_ok=True)
    _ = (personal / "owner.toml").write_text("owner = true\n", encoding="utf-8")
    _ = (primary / "finecode-product.toml").write_bytes(definition)
    _ = forge.git(primary, "add", "-A")
    _ = forge.git(primary, "commit", "-q", "-m", "product")
    return primary


def _serve_second(tmp_path: Path, *, name: str = "second") -> Path:
    second = forge.init_repo(tmp_path / name)
    _ = forge.git(second, "config", "user.name", "Test")
    _ = forge.git(second, "config", "user.email", "test@example.com")
    _ = forge.git(second, "config", "commit.gpgsign", "false")
    _ = (second / "lib.txt").write_text("second\n", encoding="utf-8")
    _ = forge.git(second, "add", "-A")
    _ = forge.git(second, "commit", "-q", "-m", "second")
    return second


def _publish(tmp_path: Path, primary: Path, second: Path | None = None) -> None:
    for source, repo_name in ((primary, "primary.git"),):
        target = tmp_path / "forge" / repo_name
        shutil.rmtree(target, ignore_errors=True)
        _ = forge.git(tmp_path, "clone", "-q", "--bare", str(source), str(target))
    if second is not None:
        target = tmp_path / "forge" / "second.git"
        shutil.rmtree(target, ignore_errors=True)
        _ = forge.git(tmp_path, "clone", "-q", "--bare", str(source), str(target))


def _digest_of(definition: bytes) -> str:
    return hashlib.sha256(definition).hexdigest()


class _Context:
    """The operation context surface `run_reconfirmation` needs."""

    def __init__(self) -> None:
        self.widen_calls = 0

    async def widen_exclusion(self) -> None:
        self.widen_calls += 1


async def _confirmed(
    git: HubGit,
    primary_url: str,
    definition: bytes,
    layout: Path,
    *,
    layout_root: str | None = None,
    existing: list[str] | None = None,
) -> Any:
    remote = await git.ls_remote(
        parse_remote_url(primary_url), credentials=(), forbidden_roots=[layout]
    )
    assert remote.head_symref is not None and remote.head_symref in remote.refs
    tip = remote.refs[remote.head_symref]
    commit = bytes(tip).hex()
    params: dict[str, Any] = {
        "source": {"kind": "fetched", "url": primary_url, "ref": None},
        "commit": commit,
        "definitionDigest": _digest_of(definition),
        "credentials": [],
        "templatesHostDir": None,
        "existingStores": existing or [],
    }
    if layout_root is not None:
        params["layoutRoot"] = layout_root
    return _api.parse_confirmed_registration(params, layout_root=str(layout))


async def _registered(
    paths: HubPaths, git: HubGit, primary_url: str, definition: bytes
) -> tuple[Path, Any]:
    """Register a product whose optional repository is still missing."""
    layout = paths.state_dir.parent / "layout"
    confirmed = await _confirmed(git, primary_url, definition, layout)
    result = await _pipeline.run_registration(
        paths, git, "p", confirmed, context=_Context()
    )
    assert result["layoutRoot"] == str(layout)
    return layout, confirmed


async def _wait_idle(paths: HubPaths, key: str | None = None) -> None:
    """Wait until the outcome landed, and until nothing is live."""
    for _ in range(300):
        operations = read_operations(paths.operations_path)
        idle = not operations.entries if key is None else key in operations.outcomes
        if idle:
            return
        await asyncio.sleep(0.05)
    pytest.fail("operations never went idle")


def _reconfirm_params(reconfirmed: Any) -> JsonObject:
    """The engine params of a re-confirmation: everything but the layout root."""
    return {
        "source": {"kind": "fetched", "url": reconfirmed.source.url, "ref": None},
        "commit": reconfirmed.commit,
        "definitionDigest": reconfirmed.definition_digest,
        "credentials": [],
        "templatesHostDir": None,
        "existingStores": [],
    }


def _allow_release(paths: HubPaths, product: str = "p") -> None:
    """Record a supported range covering the test release.

    A product without a recorded range refuses every non-exempt
    operation (D2.G7); the engine tests below set the range first, the
    way `record_supported_range` will in Task 3.11.
    """

    def _set(registry: Any) -> None:
        entry = registry.products[product]
        registry.products[product] = ProductEntry(
            owner=entry.owner,
            supported_hub_versions=">=0.0",
            otel_on=False,
            extra=entry.extra,
        )

    update_registry(paths.registry_path, _set)


async def test_reconfirm_retries_a_missing_optional_repository_and_stores_it(
    tmp_path: Path,
) -> None:
    """A re-confirmation retries a missing optional repository and stores it.

    The first registration records the inaccessible repository missing
    with git's reason; once the remote serves it, the re-confirmation
    fetches, builds, places and records it placed.
    """
    run, _spec = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        absent_url = f"{base}/second.git"
        definition = _definition(primary_url, absent_url)
        primary = _serve_primary(tmp_path, definition)
        _publish(tmp_path, primary)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout, _confirmed_first = await _registered(
            paths, git, primary_url, definition
        )
        record = read_product_data(paths, "p")
        assert record is not None
        by_path = {entry.path.as_posix(): entry for entry in record.stores}
        assert by_path["extensions/second"].store is None

        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        reconfirmed = await _confirmed(git, primary_url, definition, layout)
        result = await run(paths, git, "p", reconfirmed, context=_Context())
        by_repo = {entry["repository"]: entry for entry in result["stores"]}
        assert by_repo["extensions/second"]["status"] == "placed"
        assert (layout / ".shared" / "git" / "extensions" / "second.git").is_dir()

        with open_bare(
            layout / ".shared" / "git" / "extensions" / "second.git",
            limits=Limits(),
            budget=Budget(60.0),
        ) as _repository:
            pass
        again = read_product_data(paths, "p")
        assert again is not None
        stored = {entry.path.as_posix(): entry for entry in again.stores}[
            "extensions/second"
        ]
        assert stored.store == layout / ".shared" / "git" / "extensions" / "second.git"
        assert stored.reason is None
        assert staging_mod.read_staging_list(paths, "p") is None


async def test_reconfirm_while_a_workspace_operation_runs_is_refused_before_any_fetch(
    tmp_path: Path,
) -> None:
    """A re-confirmation with a live workspace operation fetches nothing.

    The engine refuses the call while any live entry of the product
    exists; the git log stays empty because the fetch never starts.
    """
    _, spec_fn = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout, _confirmed_first = await _registered(
            paths, git, primary_url, definition
        )
        _allow_release(paths)

        gate = asyncio.Event()
        catalogue = OperationCatalogue(
            [
                spec_fn(paths, git),
                make_spec(
                    "hold",
                    OperationScope.WORKSPACE,
                    run=make_hanging(gate),
                ),
            ]
        )
        engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
        _ = await engine.call(
            CallRequest(
                operation="hold",
                target={"product": "p", "workspace": "w"},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
        reconfirmed = await _confirmed(git, primary_url, definition, layout)
        _ = log.write_text("", encoding="utf-8")
        with pytest.raises(HubRefusal) as exc_info:
            await engine.call(
                CallRequest(
                    operation="reconfirm_product",
                    target={"product": "p", "workspace": None},
                    params=_reconfirm_params(reconfirmed),
                    subscribe=False,
                ),
                subscriber=None,
            )
        assert exc_info.value.reason.value == "operation-running"
        assert exc_info.value.concerns.get("operation") == "hold"
        assert log.read_text(encoding="utf-8") == ""
        gate.set()


async def test_a_workspace_stop_and_remove_run_while_a_reconfirmation_fetches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Workspace operations admitted before the widening run during a fetch."""
    _, spec_fn = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout, _confirmed_first = await _registered(
            paths, git, primary_url, definition
        )
        _allow_release(paths)

        catalogue = OperationCatalogue(
            [
                spec_fn(paths, git),
                make_spec("stop", OperationScope.WORKSPACE),
                make_spec("remove", OperationScope.WORKSPACE),
            ]
        )
        engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
        started = asyncio.Event()
        release = asyncio.Event()
        real_fetch = _pipeline.fetch_product

        async def _blocking_fetch(*args: Any, **kwargs: Any) -> Any:
            started.set()
            await release.wait()
            return await real_fetch(*args, **kwargs)

        monkeypatch.setattr(_pipeline, "fetch_product", _blocking_fetch)
        reconfirmed = await _confirmed(git, primary_url, definition, layout)
        task = asyncio.ensure_future(
            engine.call(
                CallRequest(
                    operation="reconfirm_product",
                    target={"product": "p", "workspace": None},
                    params=_reconfirm_params(reconfirmed),
                    subscribe=False,
                ),
                subscriber=None,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=30.0)
        for operation in ("stop", "remove"):
            result = await engine.call(
                CallRequest(
                    operation=operation,
                    target={"product": "p", "workspace": "w"},
                    params={},
                    subscribe=False,
                ),
                subscriber=None,
            )
            assert result is not None
            await _wait_idle(paths, "p/w")
        release.set()
        await asyncio.wait_for(task, timeout=300.0)
        await _wait_idle(paths, "p")
        record = read_product_data(paths, "p")
        assert record is not None
        assert staging_mod.read_staging_list(paths, "p") is None


async def test_placement_refused_when_a_workspace_operation_is_live_names_it_and_a_rerun_reuses_the_staged_stores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A workspace operation started mid-fetch refuses the placement only.

    The widening names the live workspace operation; after it finishes
    the rerun reuses the staged stores and completes.
    """
    _, spec_fn = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        absent_url = f"{base}/second.git"
        definition = _definition(primary_url, absent_url)
        primary = _serve_primary(tmp_path, definition)
        _publish(tmp_path, primary)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout, _confirmed_first = await _registered(
            paths, git, primary_url, definition
        )
        _allow_release(paths)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)

        gate = asyncio.Event()
        catalogue = OperationCatalogue(
            [
                spec_fn(paths, git),
                make_spec(
                    "hold",
                    OperationScope.WORKSPACE,
                    run=make_hanging(gate),
                ),
            ]
        )
        engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
        started = asyncio.Event()
        release = asyncio.Event()
        real_fetch = _pipeline.fetch_product

        async def _blocking_fetch(*args: Any, **kwargs: Any) -> Any:
            started.set()
            await release.wait()
            return await real_fetch(*args, **kwargs)

        monkeypatch.setattr(_pipeline, "fetch_product", _blocking_fetch)
        reconfirmed = await _confirmed(git, primary_url, definition, layout)
        params = _reconfirm_params(reconfirmed)

        async def _reconfirm() -> Any:
            return await engine.call(
                CallRequest(
                    operation="reconfirm_product",
                    target={"product": "p", "workspace": None},
                    params=dict(params),
                    subscribe=False,
                ),
                subscriber=None,
            )

        task = asyncio.ensure_future(_reconfirm())
        await asyncio.wait_for(started.wait(), timeout=30.0)
        hold = await engine.call(
            CallRequest(
                operation="hold",
                target={"product": "p", "workspace": "w"},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
        assert isinstance(hold, Started)
        release.set()
        await asyncio.wait_for(task, timeout=300.0)
        await _wait_idle(paths, "p")
        operations = read_operations(paths.operations_path)
        outcome = operations.outcomes.get("p")
        assert isinstance(outcome, RecordedOutcome)
        assert outcome.status.value == "failed"
        assert outcome.reason == "operation-running"
        assert outcome.concerns.get("operation") == "hold"
        # The failure is at the widening: the staged stores stay listed.
        assert staging_mod.read_staging_list(paths, "p") is not None
        gate.set()
        for _ in range(200):
            operations = read_operations(paths.operations_path)
            if not operations.entries:
                break
            await asyncio.sleep(0.01)
        rerun = await _reconfirm()
        assert rerun is not None
        await _wait_idle(paths, "p")
        for _ in range(200):
            operations = read_operations(paths.operations_path)
            if not operations.entries:
                break
            await asyncio.sleep(0.01)
        record = read_product_data(paths, "p")
        assert record is not None
        by_path = {entry.path.as_posix(): entry for entry in record.stores}
        assert by_path["extensions/second"].status.value == "placed"
        assert staging_mod.read_staging_list(paths, "p") is None


async def test_second_reconfirmation_is_refused_naming_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second re-confirmation running alongside names the first one.

    (The unregister, credential-edit and ownership-move refusals of the
    same shape are covered when those operations land in Task 3.11.)
    """
    _, spec_fn = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout, _confirmed_first = await _registered(
            paths, git, primary_url, definition
        )
        _allow_release(paths)

        catalogue = OperationCatalogue([spec_fn(paths, git)])
        engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
        started = asyncio.Event()
        release = asyncio.Event()
        real_fetch = _pipeline.fetch_product

        async def _blocking_fetch(*args: Any, **kwargs: Any) -> Any:
            started.set()
            await release.wait()
            return await real_fetch(*args, **kwargs)

        monkeypatch.setattr(_pipeline, "fetch_product", _blocking_fetch)
        reconfirmed = await _confirmed(git, primary_url, definition, layout)
        params = _reconfirm_params(reconfirmed)

        async def _reconfirm() -> Any:
            return await engine.call(
                CallRequest(
                    operation="reconfirm_product",
                    target={"product": "p", "workspace": None},
                    params=dict(params),
                    subscribe=False,
                ),
                subscriber=None,
            )

        task = asyncio.ensure_future(_reconfirm())
        await asyncio.wait_for(started.wait(), timeout=30.0)
        with pytest.raises(HubRefusal) as exc_info:
            await _reconfirm()
        assert exc_info.value.reason.value == "operation-running"
        assert exc_info.value.concerns.get("operation") == "reconfirm_product"
        release.set()
        await asyncio.wait_for(task, timeout=300.0)
        await _wait_idle(paths, "p")
        assert staging_mod.read_staging_list(paths, "p") is None


async def test_reconfirm_at_another_layout_root_is_refused_naming_both(
    tmp_path: Path,
) -> None:
    """A re-confirmation naming another layout root names both paths."""
    run, _spec = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout, _confirmed_first = await _registered(
            paths, git, primary_url, definition
        )
        elsewhere = tmp_path / "elsewhere"
        moved = await _confirmed(
            git, primary_url, definition, layout, layout_root=str(elsewhere)
        )
        with pytest.raises(HubRefusal) as exc_info:
            await run(paths, git, "p", moved, context=_Context())
        assert exc_info.value.reason.value == "layout-root-mismatch"
        assert exc_info.value.concerns.get("layoutRoot") == str(elsewhere)
        assert exc_info.value.concerns.get("otherPath") == str(layout)


async def test_reconfirm_never_replaces_a_placed_store(tmp_path: Path) -> None:
    """A re-confirmation keeps every placed store byte for byte.

    A marker planted in a placed store survives the re-confirmation
    with the store's identity unchanged; nothing staged is left behind.
    """
    run, _spec = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout, _confirmed_first = await _registered(
            paths, git, primary_url, definition
        )
        store = layout / ".shared" / "git" / "..git"
        marker = store / "owner-marker.txt"
        _ = marker.write_text("owner\n", encoding="utf-8")
        before = os.stat(store)
        reconfirmed = await _confirmed(git, primary_url, definition, layout)
        result = await run(paths, git, "p", reconfirmed, context=_Context())
        by_repo = {entry["repository"]: entry for entry in result["stores"]}
        assert by_repo["."]["status"] == "placed"
        assert marker.read_text(encoding="utf-8") == "owner\n"
        after = os.stat(store)
        assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
        assert staging_mod.read_staging_list(paths, "p") is None


async def test_reconfirm_killed_at_each_write_leaves_the_old_or_new_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kill at each write leaves the old record or the new one, never less.

    The rerun always completes; the record parses before and after,
    naming the confirmed commit once the run finishes cleanly.
    """
    run, _spec = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        absent_url = f"{base}/second.git"
        definition = _definition(primary_url, absent_url)
        primary = _serve_primary(tmp_path, definition)
        _publish(tmp_path, primary)
        product = "pkill"
        paths = HubPaths(
            state_dir=tmp_path / "state",
            install=InstallIdentity(id="0" * 16, prefix=tmp_path),
        )
        ensure_state_dir(paths)
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        wrapper = forge.git_wrapper(tmp_path, "kill-bin", str(log), cert)
        environment = dict(server_environment(paths))
        environment["PATH"] = os.pathsep.join([str(wrapper), "/usr/bin", "/bin"])
        git = HubGit(
            repositories_root=paths.repositories_dir,
            environment=environment,
            user_home=home,
        )
        layout = tmp_path / "layout"
        first = await _confirmed(git, primary_url, definition, layout)
        _ = await _pipeline.run_registration(
            paths, git, product, first, context=_Context()
        )
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        reconfirmed = await _confirmed(git, primary_url, definition, layout)

        class _Killed(Exception):
            pass

        total = 25
        for attempt in range(1, total + 1):
            calls = 0
            real_mkdir = os.mkdir
            real_rename = os.rename
            real_staging_write = staging_mod.write_record_atomic
            real_product_write = _records.write_product_data

            def _counted(want: int) -> bool:
                nonlocal calls
                calls += 1
                return calls == want

            def _mkdir(
                path: str | Path,
                mode: int = 0o777,
                _want: int = attempt,
                _real: Any = real_mkdir,
            ) -> None:
                if _counted(_want):
                    raise _Killed()
                _real(path, mode)

            def _rename(
                source: str | Path,
                target: str | Path,
                _want: int = attempt,
                _real: Any = real_rename,
            ) -> None:
                if _counted(_want):
                    raise _Killed()
                _real(source, target)

            def _staging_write(
                *args: Any,
                _want: int = attempt,
                _real: Any = real_staging_write,
                **kwargs: Any,
            ) -> Any:
                if _counted(_want):
                    raise _Killed()
                return _real(*args, **kwargs)

            def _product_write(
                *args: Any,
                _want: int = attempt,
                _real: Any = real_product_write,
                **kwargs: Any,
            ) -> Any:
                if _counted(_want):
                    raise _Killed()
                return _real(*args, **kwargs)

            monkeypatch.setattr(os, "mkdir", _mkdir)
            monkeypatch.setattr(os, "rename", _rename)
            monkeypatch.setattr(staging_mod, "write_record_atomic", _staging_write)
            monkeypatch.setattr(_records, "write_product_data", _product_write)
            try:
                _ = await run(paths, git, product, reconfirmed, context=_Context())
            except _Killed:
                killed = True
            else:
                killed = False
            finally:
                monkeypatch.undo()
            # The record is whole before and after: old or new, never less.
            current = read_product_data(paths, product)
            assert current is not None
            assert current.commit == reconfirmed.commit
            assert (
                read_registry(paths.registry_path).products[product].owner
                == paths.install.id
            )
            # Every rerun from the killed state completes.
            _ = await run(paths, git, product, reconfirmed, context=_Context())
            if not killed:
                break
        else:
            pytest.fail("re-confirmation never completed without a kill")
        finished = read_product_data(paths, product)
        assert finished is not None
        by_path = {entry.path.as_posix(): entry for entry in finished.stores}
        assert by_path["extensions/second"].store is not None
        assert staging_mod.read_staging_list(paths, product) is None
