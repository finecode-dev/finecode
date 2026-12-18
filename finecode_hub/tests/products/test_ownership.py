"""Product ownership: moves, non-owner reads, and two host users.

`move_ownership` moves the registry entry only when no live entry of
the product exists; an interrupted workspace entry moves along and
keeps refusing other operations on its workspace until cleared. A
non-owner lists but cannot change; two host users register the same
layout root independently.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from finecode_jsonrpc import JsonObject

from finecode_hub.api_types import OperationScope
from finecode_hub.boundaries.docker import DockerEngine
from finecode_hub.engine import Engine, OperationCatalogue, run_status
from finecode_hub.errors import HubRefusal
from finecode_hub.gitsafe.runner import HubGit
from finecode_hub.gitsafe.urls import parse_remote_url
from finecode_hub.model import Answered, CallRequest, Started
from finecode_hub.paths import (
    HubPaths,
    InstallIdentity,
    ensure_state_dir,
    server_environment,
)
from finecode_hub.products import api as _api
from finecode_hub.products import ops as _ops
from finecode_hub.products import pipeline as _pipeline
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

OTHER_ID = "f" * 16
OWN_ID = "0" * 16


def _hub_and_paths(
    tmp_path: Path,
    log: Path,
    cert: Path | None,
    install_id: str,
    state_name: str = "state",
    *,
    wrapper_name: str = "bin",
) -> tuple[HubPaths, HubGit, Path]:
    wrapper = forge.git_wrapper(tmp_path, wrapper_name, str(log), cert)
    paths = HubPaths(
        state_dir=tmp_path / state_name,
        install=InstallIdentity(id=install_id, prefix=tmp_path / install_id),
    )
    # The server secures the state directory at startup, before any git
    # process runs; the helper does the same so the tests start fenced.
    ensure_state_dir(paths)
    home = tmp_path / f"home-{install_id}"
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
    """The operation context surface the product operations need."""

    def __init__(self) -> None:
        self.widen_calls = 0

    async def widen_exclusion(self) -> None:
        self.widen_calls += 1


async def _registered(
    paths: HubPaths, git: HubGit, primary_url: str, definition: bytes
) -> Path:
    """Register product `p` with both repositories placed."""
    remote = await git.ls_remote(
        parse_remote_url(primary_url),
        credentials=(),
        forbidden_roots=[paths.state_dir.parent / "layout"],
    )
    assert remote.head_symref is not None and remote.head_symref in remote.refs
    commit = bytes(remote.refs[remote.head_symref]).hex()
    layout = paths.state_dir.parent / "layout"
    confirmed = _api.parse_confirmed_registration(
        {
            "layoutRoot": str(layout),
            "source": {"kind": "fetched", "url": primary_url, "ref": None},
            "commit": commit,
            "definitionDigest": _digest_of(definition),
            "credentials": [],
            "templatesHostDir": None,
            "existingStores": [],
        }
    )
    result = await _pipeline.run_registration(
        paths, git, "p", confirmed, context=_Context()
    )
    assert result["layoutRoot"] == str(layout)
    return layout


def _set_range(paths: HubPaths, specifier: str, product: str = "p") -> None:
    """Record a supported range the way `record_supported_range` will."""

    def _set(registry: Any) -> None:
        entry = registry.products[product]
        registry.products[product] = ProductEntry(
            owner=entry.owner,
            supported_hub_versions=specifier,
            otel_on=False,
            extra=entry.extra,
        )

    update_registry(paths.registry_path, _set)


def _status_spec() -> Any:
    """The status query, with the catalogue's own admission flags."""
    return make_spec("status", OperationScope.QUERY, run=run_status)


async def _move(engine: Engine, paths: HubPaths, product: str = "p") -> None:
    """Run `move_ownership` to completion, failing loudly on refusal."""
    started = await engine.call(
        CallRequest(
            operation="move_ownership",
            target={"product": product, "workspace": None},
            params={},
            subscribe=False,
        ),
        subscriber=None,
    )
    assert isinstance(started, Started)
    for _ in range(300):
        operations = read_operations(paths.operations_path)
        outcome = operations.outcomes.get(product)
        if outcome is not None and getattr(outcome, "status", None) is not None:
            assert isinstance(outcome, RecordedOutcome)
            assert outcome.status.value == "done", outcome
            return
        await asyncio.sleep(0.05)
    pytest.fail("move_ownership never finished")


async def test_move_ownership_moves_only_when_idle_and_refuses_naming_the_running_operation(
    tmp_path: Path,
) -> None:
    """Ownership moves when idle; a live operation refuses the move naming it.

    The new owner's install runs the move; while an operation of the
    product runs on any install — including an older one — the move is
    refused `operation-running` naming that operation.
    """
    _ = _ops.move_ownership_spec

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
        paths_a, git, _home = _hub_and_paths(tmp_path, log, cert, OWN_ID)
        _ = await _registered(paths_a, git, primary_url, definition)
        _set_range(paths_a, ">=0.0")
        paths_b, _, _ = _hub_and_paths(
            tmp_path, log, cert, OTHER_ID, wrapper_name="bin-b"
        )

        # No move by expiry: before any move the dead owner's record stays.
        idle = Engine(
            paths=paths_b,
            catalogue=OperationCatalogue(
                [_ops.move_ownership_spec(paths_b), _status_spec()]
            ),
            release="0.1.0",
        )
        listed = await idle.call(
            CallRequest(
                operation="status",
                target={"product": None, "workspace": None},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
        assert isinstance(listed, Answered)
        assert read_registry(paths_a.registry_path).products["p"].owner == OWN_ID

        # A live operation on the owning install refuses the new owner's move.
        gate = asyncio.Event()
        engine_a = Engine(
            paths=paths_a,
            catalogue=OperationCatalogue(
                [
                    make_spec("hold", OperationScope.WORKSPACE, run=make_hanging(gate)),
                ]
            ),
            release="0.1.0",
        )
        _ = await engine_a.call(
            CallRequest(
                operation="hold",
                target={"product": "p", "workspace": "w"},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
        owner_mover = Engine(
            paths=paths_b,
            catalogue=OperationCatalogue([_ops.move_ownership_spec(paths_b)]),
            release="0.1.0",
        )
        with pytest.raises(HubRefusal) as busy_info:
            await owner_mover.call(
                CallRequest(
                    operation="move_ownership",
                    target={"product": "p", "workspace": None},
                    params={},
                    subscribe=False,
                ),
                subscriber=None,
            )
        assert busy_info.value.reason.value == "operation-running"
        assert busy_info.value.concerns.get("operation") == "hold"
        gate.set()
        for _ in range(300):
            operations = read_operations(paths_a.operations_path)
            if not operations.entries:
                break
            await asyncio.sleep(0.05)

        # Once idle, the move runs on the install that becomes owner.
        await _move(idle, paths_a)
        assert read_registry(paths_a.registry_path).products["p"].owner == OTHER_ID


async def test_interrupted_workspace_entry_moves_with_ownership_and_unreadable_one_names_its_format(
    tmp_path: Path,
) -> None:
    """An interrupted entry moves along; a foreign one names its format.

    The move succeeds while an interrupted workspace entry of the
    product is recorded. The new owner's other operations on that
    workspace stay refused until the entry is cleared; a foreign entry
    refuses the unregister naming the record's format.
    """
    _ = (_ops.move_ownership_spec, _ops.unregister_product_spec)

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
        paths_a, git, _home = _hub_and_paths(tmp_path, log, cert, OWN_ID)
        _ = await _registered(paths_a, git, primary_url, definition)
        _set_range(paths_a, ">=0.0")
        paths_b, _, _ = _hub_and_paths(
            tmp_path, log, cert, OTHER_ID, wrapper_name="bin-b"
        )

        def _write_operations(entries: list[dict[str, Any]]) -> None:
            paths_a.shared_dir.mkdir(parents=True, exist_ok=True)
            _ = paths_a.operations_path.write_text(
                json.dumps({"format": 1, "entries": entries, "outcomes": {}}),
                encoding="utf-8",
            )

        def _entry(**over: Any) -> JsonObject:
            record: JsonObject = {
                "id": "e1",
                "operation": "sync",
                "scope": "workspace",
                "product": "p",
                "workspace": "w",
                "install": OWN_ID,
                "release": "0.1.0",
                "server_pid": 1,
                "server_started": 0.0,
                "started_at": "2026-01-01T00:00:00+00:00",
                "excludes_workspaces": False,
                "if_server_dies": "interrupted",
                "status": "running",
                "interrupted_reason": None,
            }
            record.update(over)
            return record

        _write_operations([_entry()])
        mover = Engine(
            paths=paths_b,
            catalogue=OperationCatalogue([_ops.move_ownership_spec(paths_b)]),
            release="0.1.0",
        )
        await _move(mover, paths_b)
        assert read_registry(paths_a.registry_path).products["p"].owner == OTHER_ID

        # The interrupted entry stays and refuses the workspace until cleared.
        worker = Engine(
            paths=paths_b,
            catalogue=OperationCatalogue([make_spec("sync", OperationScope.WORKSPACE)]),
            release="0.1.0",
        )
        with pytest.raises(HubRefusal) as stuck_info:
            await worker.call(
                CallRequest(
                    operation="sync",
                    target={"product": "p", "workspace": "w"},
                    params={},
                    subscribe=False,
                ),
                subscriber=None,
            )
        assert stuck_info.value.reason.value == "operation-interrupted"
        assert stuck_info.value.concerns.get("operation") == "sync"

        # A foreign entry of the product refuses the unregister naming format.
        foreign: JsonObject = {
            **_entry(operation="migrate", scope="spaceship"),
            "format": 2,
        }
        _write_operations([foreign])
        remover = Engine(
            paths=paths_b,
            catalogue=OperationCatalogue(
                [
                    _ops.unregister_product_spec(
                        paths_b,
                        DockerEngine(
                            None, environment={}, work_dir=paths_b.boundaries_dir
                        ),
                    )
                ]
            ),
            release="0.1.0",
        )
        started = await remover.call(
            CallRequest(
                operation="unregister_product",
                target={"product": "p", "workspace": None},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
        assert isinstance(started, Started)
        for _ in range(300):
            operations = read_operations(paths_a.operations_path)
            outcome = operations.outcomes.get("p")
            if outcome is not None:
                assert isinstance(outcome, RecordedOutcome)
                assert outcome.reason == "operation-interrupted"
                assert outcome.concerns.get("format") == 2
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("unregister never finished")


async def test_a_non_owner_lists_but_cannot_change(tmp_path: Path) -> None:
    """A non-owner sees the product in listings but changes nothing.

    `status` names the other install as owner; a credential edit and
    an unregistration by the non-owner are refused `not-owner` naming it.
    """
    _ = (_ops.set_credentials_spec, _ops.unregister_product_spec)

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
        paths_a, git, _home = _hub_and_paths(tmp_path, log, cert, OWN_ID)
        _ = await _registered(paths_a, git, primary_url, definition)
        _set_range(paths_a, ">=0.0")
        paths_b, _, _ = _hub_and_paths(
            tmp_path, log, cert, OTHER_ID, wrapper_name="bin-b"
        )

        stranger = Engine(
            paths=paths_b,
            catalogue=OperationCatalogue(
                [
                    _status_spec(),
                    _ops.set_credentials_spec(paths_b),
                    _ops.unregister_product_spec(
                        paths_b,
                        DockerEngine(
                            None, environment={}, work_dir=paths_b.boundaries_dir
                        ),
                    ),
                ]
            ),
            release="0.1.0",
        )
        listed = await stranger.call(
            CallRequest(
                operation="status",
                target={"product": None, "workspace": None},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
        assert isinstance(listed, Answered)
        views_any: Any = listed.result["products"]
        products = {view["name"]: view for view in views_any}
        assert products["p"]["ownedHere"] is False
        assert products["p"]["owner"]["id"] == OWN_ID

        cases: tuple[tuple[str, JsonObject], ...] = (
            ("set_credentials", {"credentials": []}),
            ("unregister_product", {}),
        )
        for operation, params in cases:
            with pytest.raises(HubRefusal) as denied_info:
                await stranger.call(
                    CallRequest(
                        operation=operation,
                        target={"product": "p", "workspace": None},
                        params=params,
                        subscribe=False,
                    ),
                    subscriber=None,
                )
            assert denied_info.value.reason.value == "not-owner", operation
            assert denied_info.value.concerns.get("product") == "p", operation
            install = denied_info.value.concerns.get("install")
            assert isinstance(install, dict), operation
            assert install["id"] == OWN_ID, operation
        assert read_product_data(paths_a, "p") is not None
        assert "p" in read_registry(paths_a.registry_path).products


async def test_two_host_users_register_the_same_layout_root_independently(
    tmp_path: Path,
) -> None:
    """Two host users register the same layout root; neither refuses the other."""
    _ = _pipeline.run_registration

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
        layout = tmp_path / "shared-layout"

        async def _register(
            state_name: str, install_id: str, name: str, wrapper: str
        ) -> HubPaths:
            paths, git, _ = _hub_and_paths(
                tmp_path, log, cert, install_id, state_name, wrapper_name=wrapper
            )
            remote = await git.ls_remote(
                parse_remote_url(primary_url),
                credentials=(),
                forbidden_roots=[layout],
            )
            assert remote.head_symref is not None
            commit = bytes(remote.refs[remote.head_symref]).hex()
            confirmed = _api.parse_confirmed_registration(
                {
                    "layoutRoot": str(layout),
                    "source": {"kind": "fetched", "url": primary_url, "ref": None},
                    "commit": commit,
                    "definitionDigest": _digest_of(definition),
                    "credentials": [],
                    "templatesHostDir": None,
                    "existingStores": [],
                }
            )
            result = await _pipeline.run_registration(
                paths, git, name, confirmed, context=_Context()
            )
            assert result["layoutRoot"] == str(layout)
            return paths

        paths_a = await _register("state-a", OWN_ID, "p", "bin")
        paths_b = await _register("state-b", OTHER_ID, "p", "bin-b")
        for paths in (paths_a, paths_b):
            record = read_product_data(paths, "p")
            assert record is not None
            assert record.layout_root == layout
        assert read_registry(paths_a.registry_path).products["p"].owner == OWN_ID
        assert read_registry(paths_b.registry_path).products["p"].owner == OTHER_ID
