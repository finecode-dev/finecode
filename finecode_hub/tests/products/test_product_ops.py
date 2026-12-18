"""The remaining product operations: credentials, range and unregistration.

`set_credentials` replaces the credential references atomically;
`record_supported_range` writes the registry's range;
`unregister_product` refuses while any entry of the product is live,
interrupted or unreadable, then removes the state this part owns and
keeps the layout root and its stores.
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

from finecode_hub import engine as _engine_module
from finecode_hub.api_types import OperationScope
from finecode_hub.boundaries.docker import DockerEngine
from finecode_hub.engine import Engine, OperationCatalogue
from finecode_hub.errors import HubRefusal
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
from finecode_hub.products import records as _product_records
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

OTHER_ID = "f" * 16
OWN_ID = "0" * 16


def _hub_and_paths(
    tmp_path: Path, log: Path, cert: Path | None = None, *, wrapper_name: str = "bin"
) -> tuple[HubPaths, HubGit, Path]:
    wrapper = forge.git_wrapper(tmp_path, wrapper_name, str(log), cert)
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id=OWN_ID, prefix=tmp_path),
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


async def _wait_settled(paths: HubPaths, operation: str) -> bool:
    """Wait until the operation settles; True when a kill took effect.

    A kill in the run lands in the outcome; a kill in the outcome write
    itself leaves no outcome and no entry behind.
    """
    for _ in range(300):
        operations = read_operations(paths.operations_path)
        outcome = operations.outcomes.get("p")
        if isinstance(outcome, RecordedOutcome):
            assert outcome.status.value in ("done", "failed")
            return outcome.status.value == "failed"
        if not [
            entry
            for entry in operations.entries
            if getattr(entry, "operation", None) == operation
        ]:
            return True
        await asyncio.sleep(0.05)
    pytest.fail(f"no settlement for {operation}")
    raise AssertionError("unreachable")


async def _wait_outcome(paths: HubPaths, key: str) -> RecordedOutcome:
    """Wait until the outcome for one target key lands."""
    for _ in range(300):
        operations = read_operations(paths.operations_path)
        outcome = operations.outcomes.get(key)
        if isinstance(outcome, RecordedOutcome):
            return outcome
        await asyncio.sleep(0.05)
    pytest.fail(f"no outcome landed for {key}")
    raise AssertionError("unreachable")


async def test_set_credentials_replaces_the_references_atomically_and_refuses_one_under_the_layout_root(
    tmp_path: Path,
) -> None:
    """`set_credentials` swaps the references in one write, fencing the root.

    A reference naming a file under the layout root is refused naming
    the path; nothing of the record changes.
    """
    _ = _ops.set_credentials_spec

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
        layout = await _registered(paths, git, primary_url, definition)
        _set_range(paths, ">=0.0")

        key = tmp_path / "deploy-key"
        _ = key.write_text("secret\n", encoding="utf-8")
        os.chmod(key, 0o600)
        engine = Engine(
            paths=paths,
            catalogue=OperationCatalogue([_ops.set_credentials_spec(paths)]),
            release="0.1.0",
        )
        started = await engine.call(
            CallRequest(
                operation="set_credentials",
                target={"product": "p", "workspace": None},
                params={
                    "credentials": [
                        {
                            "kind": "ssh-key",
                            "prefix": "ssh://git@example.com/",
                            "value": str(key),
                        }
                    ]
                },
                subscribe=False,
            ),
            subscriber=None,
        )
        assert isinstance(started, Started)
        outcome = await _wait_outcome(paths, "p")
        assert outcome.status.value == "done"
        record = read_product_data(paths, "p")
        assert record is not None
        assert [(ref.kind.value, ref.value) for ref in record.credentials] == [
            ("ssh-key", str(key))
        ]

        refused = await engine.call(
            CallRequest(
                operation="set_credentials",
                target={"product": "p", "workspace": None},
                params={
                    "credentials": [
                        {
                            "kind": "ssh-key",
                            "prefix": "ssh://git@example.com/",
                            "value": str(layout / "planted-key"),
                        }
                    ]
                },
                subscribe=False,
            ),
            subscriber=None,
        )
        assert isinstance(refused, Started)
        failed = await _wait_outcome(paths, "p")
        assert failed.status.value == "failed"
        assert failed.reason == "credential-refused"
        assert failed.concerns.get("path") == str(layout / "planted-key")
        again = read_product_data(paths, "p")
        assert again is not None
        assert [(ref.kind.value, ref.value) for ref in again.credentials] == [
            ("ssh-key", str(key))
        ]


async def test_record_supported_range_validates_and_writes_the_registry_entry(
    tmp_path: Path,
) -> None:
    """`record_supported_range` validates the specifier, then writes it."""
    spec_fn = _ops.record_supported_range_spec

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
        _ = await _registered(paths, git, primary_url, definition)
        engine = Engine(
            paths=paths,
            catalogue=OperationCatalogue([spec_fn(paths)]),
            release="0.1.0",
        )

        async def _record(specifier: str) -> RecordedOutcome:
            started = await engine.call(
                CallRequest(
                    operation="record_supported_range",
                    target={"product": "p", "workspace": None},
                    params={"supportedHubVersions": specifier},
                    subscribe=False,
                ),
                subscriber=None,
            )
            assert isinstance(started, Started)
            return await _wait_outcome(paths, "p")

        done = await _record(">=0.1")
        assert done.status.value == "done"
        assert (
            read_registry(paths.registry_path).products["p"].supported_hub_versions
            == ">=0.1"
        )

        failed = await _record("not a range !!!")
        assert failed.status.value == "failed"
        assert failed.reason == "invalid-request"
        assert failed.concerns.get("key") == "supportedHubVersions"
        assert (
            read_registry(paths.registry_path).products["p"].supported_hub_versions
            == ">=0.1"
        )


async def test_an_unparseable_or_missing_range_refuses_every_operation_but_the_exempt_ones_naming_it(
    tmp_path: Path,
) -> None:
    """Outside or missing range, only the exempt operations run, naming it.

    The refusal names the release and the range (or its absence); the
    engine's decision uses only the registry's range, never a
    workspace's own field (D2.G15 has no such field to consult).
    """
    _ = (_ops.reconfirm_product_spec, _ops.set_credentials_spec)
    _ = (_ops.record_supported_range_spec, _ops.unregister_product_spec)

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
        _ = await _registered(paths, git, primary_url, definition)

        remote = await git.ls_remote(
            parse_remote_url(primary_url),
            credentials=(),
            forbidden_roots=[paths.state_dir.parent / "layout"],
        )
        assert remote.head_symref is not None
        commit = bytes(remote.refs[remote.head_symref]).hex()
        reconfirm_params: JsonObject = {
            "source": {"kind": "fetched", "url": primary_url, "ref": None},
            "commit": commit,
            "definitionDigest": _digest_of(definition),
            "credentials": [],
            "templatesHostDir": None,
            "existingStores": [],
        }
        engine = Engine(
            paths=paths,
            catalogue=OperationCatalogue(
                [
                    _ops.reconfirm_product_spec(paths, git),
                    _ops.set_credentials_spec(paths),
                    _ops.record_supported_range_spec(paths),
                    _ops.unregister_product_spec(
                        paths,
                        DockerEngine(
                            None, environment={}, work_dir=paths.boundaries_dir
                        ),
                    ),
                    _ops.move_ownership_spec(paths),
                    make_spec("ws-op", OperationScope.WORKSPACE),
                ]
            ),
            release="0.1.0",
        )

        async def _product_op(operation: str, params: JsonObject) -> RecordedOutcome:
            started = await engine.call(
                CallRequest(
                    operation=operation,
                    target={"product": "p", "workspace": None},
                    params=params,
                    subscribe=False,
                ),
                subscriber=None,
            )
            assert isinstance(started, Started)
            return await _wait_outcome(paths, "p")

        async def _refused(operation: str, params: JsonObject) -> HubRefusal:
            with pytest.raises(HubRefusal) as exc_info:
                await engine.call(
                    CallRequest(
                        operation=operation,
                        target={"product": "p", "workspace": None},
                        params=params,
                        subscribe=False,
                    ),
                    subscriber=None,
                )
            return exc_info.value

        # A missing range refuses the non-exempt operations, naming it.
        refused = await _refused("reconfirm_product", reconfirm_params)
        assert refused.reason.value == "hub-version-unsupported"
        assert refused.concerns.get("release") == "0.1.0"
        assert refused.concerns.get("range") is None

        # A workspace decision consults only the registry's range (D2.G15).
        with pytest.raises(HubRefusal) as workspace_info:
            await engine.call(
                CallRequest(
                    operation="ws-op",
                    target={"product": "p", "workspace": "w"},
                    params={},
                    subscribe=False,
                ),
                subscriber=None,
            )
        assert workspace_info.value.reason.value == "hub-version-unsupported"
        assert workspace_info.value.concerns.get("range") is None

        # An outside range refuses the same way, naming it.
        _set_range(paths, "<0.1")
        outside = await _refused("reconfirm_product", reconfirm_params)
        assert outside.reason.value == "hub-version-unsupported"
        assert outside.concerns.get("range") == "<0.1"
        locked = await _refused("set_credentials", {"credentials": []})
        assert locked.reason.value == "hub-version-unsupported"
        moving = await _refused("move_ownership", {})
        assert moving.reason.value == "hub-version-unsupported"

        # The exempt operations still run: the range, then the unregister.
        fixed = await _product_op(
            "record_supported_range", {"supportedHubVersions": ">=0.0"}
        )
        assert fixed.status.value == "done"
        gone = await _product_op("unregister_product", {})
        assert gone.status.value == "done"
        assert "p" not in read_registry(paths.registry_path).products


async def test_unregister_is_refused_while_an_operation_runs_is_interrupted_or_unreadable(
    tmp_path: Path,
) -> None:
    """Unregister waits for a quiet product: live, interrupted or foreign.

    A live entry refuses at admission; an interrupted or foreign entry
    refuses in the operation, the foreign one naming its format.
    """
    _ = (_ops.unregister_product_spec, _ops.move_ownership_spec)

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
        _ = await _registered(paths, git, primary_url, definition)
        _set_range(paths, ">=0.0")

        gate = asyncio.Event()
        engine = Engine(
            paths=paths,
            catalogue=OperationCatalogue(
                [
                    _ops.unregister_product_spec(
                        paths,
                        DockerEngine(
                            None, environment={}, work_dir=paths.boundaries_dir
                        ),
                    ),
                    make_spec("hold", OperationScope.WORKSPACE, run=make_hanging(gate)),
                ]
            ),
            release="0.1.0",
        )
        _ = await engine.call(
            CallRequest(
                operation="hold",
                target={"product": "p", "workspace": "w"},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
        with pytest.raises(HubRefusal) as live_info:
            await engine.call(
                CallRequest(
                    operation="unregister_product",
                    target={"product": "p", "workspace": None},
                    params={},
                    subscribe=False,
                ),
                subscriber=None,
            )
        assert live_info.value.reason.value == "operation-running"
        assert live_info.value.concerns.get("operation") == "hold"
        gate.set()

        def _write_operations(entries: list[JsonObject]) -> None:
            paths.shared_dir.mkdir(parents=True, exist_ok=True)
            _ = paths.operations_path.write_text(
                json.dumps({"format": 1, "entries": entries, "outcomes": {}}),
                encoding="utf-8",
            )

        def _entry(operation: str, **over: Any) -> JsonObject:
            record: JsonObject = {
                "id": "e1",
                "operation": operation,
                "scope": "workspace",
                "product": "p",
                "workspace": "w",
                "install": OWN_ID,
                "release": "0.1.0",
                "server_pid": 1,
                "server_started": 0.0,
                "started_at": "2026-01-01T00:00:00+00:00",
                "excludes_workspaces": False,
                "if_server_dies": "discarded",
                "status": "running",
                "interrupted_reason": None,
            }
            record.update(over)
            return record

        _write_operations([_entry("stop", if_server_dies="interrupted")])
        started = await engine.call(
            CallRequest(
                operation="unregister_product",
                target={"product": "p", "workspace": None},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
        assert isinstance(started, Started)
        interrupted = await _wait_outcome(paths, "p")
        assert interrupted.status.value == "failed"
        assert interrupted.reason == "operation-interrupted"
        assert interrupted.concerns.get("operation") == "stop"

        foreign = _entry("migrate", scope="spaceship")
        foreign["format"] = 2
        _write_operations([foreign])
        again = await engine.call(
            CallRequest(
                operation="unregister_product",
                target={"product": "p", "workspace": None},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
        assert isinstance(again, Started)
        unreadable = await _wait_outcome(paths, "p")
        assert unreadable.status.value == "failed"
        assert unreadable.reason == "operation-interrupted"
        assert unreadable.concerns.get("format") == 2

        _ = paths.operations_path.write_text("[oops", encoding="utf-8")
        with pytest.raises(HubRefusal) as damaged_info:
            await engine.call(
                CallRequest(
                    operation="unregister_product",
                    target={"product": "p", "workspace": None},
                    params={},
                    subscribe=False,
                ),
                subscriber=None,
            )
        assert damaged_info.value.reason.value == "record-unreadable"
        assert "p" in read_registry(paths.registry_path).products


async def test_unregister_removes_the_state_this_part_owns_and_keeps_stores_and_layout_root(
    tmp_path: Path,
) -> None:
    """Unregister deletes the record, staging and repositories, nothing else."""
    _ = _ops.unregister_product_spec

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
        layout = await _registered(paths, git, primary_url, definition)
        _set_range(paths, ">=0.0")
        marker = layout / ".shared" / "git" / "..git" / "owner-marker.txt"
        _ = marker.write_text("owner\n", encoding="utf-8")

        _ = staging_mod.write_staging_list(
            paths,
            staging_mod.StagingList(
                format=1, product="p", registration_id="stale", paths=()
            ),
        )
        engine = Engine(
            paths=paths,
            catalogue=OperationCatalogue(
                [
                    _ops.unregister_product_spec(
                        paths,
                        DockerEngine(
                            None, environment={}, work_dir=paths.boundaries_dir
                        ),
                    )
                ]
            ),
            release="0.1.0",
        )
        started = await engine.call(
            CallRequest(
                operation="unregister_product",
                target={"product": "p", "workspace": None},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
        assert isinstance(started, Started)
        outcome = await _wait_outcome(paths, "p")
        assert outcome.status.value == "done"
        assert outcome.result is not None
        removed = outcome.result["removed"]
        assert isinstance(removed, list)
        assert set(removed) == {
            "product-record",
            "staging-list",
            "repositories",
        }
        assert "p" not in read_registry(paths.registry_path).products
        assert not (paths.products_dir / "p.json").exists()
        assert not (paths.staging_dir / "p.json").exists()
        assert not (paths.repositories_dir / "p").exists()
        assert layout.is_dir()
        assert (layout / ".shared" / "git" / "..git").is_dir()
        assert marker.read_text(encoding="utf-8") == "owner\n"


async def test_register_again_after_unregister_shows_no_stale_record(
    tmp_path: Path,
) -> None:
    """Registering again after unregister records the new definition only."""
    _ = _ops.unregister_product_spec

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
        layout = await _registered(paths, git, primary_url, definition)
        _set_range(paths, ">=0.0")
        engine = Engine(
            paths=paths,
            catalogue=OperationCatalogue(
                [
                    _ops.unregister_product_spec(
                        paths,
                        DockerEngine(
                            None, environment={}, work_dir=paths.boundaries_dir
                        ),
                    )
                ]
            ),
            release="0.1.0",
        )
        started = await engine.call(
            CallRequest(
                operation="unregister_product",
                target={"product": "p", "workspace": None},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
        assert isinstance(started, Started)
        gone = await _wait_outcome(paths, "p")
        assert gone.status.value == "done"

        other_url = f"{base}/other.git"
        changed = _definition(primary_url, other_url)
        _ = (primary / "finecode-product.toml").write_bytes(changed)
        _ = forge.git(primary, "commit", "-qam", "changed")
        _publish(tmp_path, primary, second)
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
                "definitionDigest": _digest_of(changed),
                "credentials": [],
                "templatesHostDir": None,
                # The unregistration kept the layout's stores; the owner
                # confirms them again instead of the Hub touching them.
                "existingStores": [".", "extensions/second"],
            }
        )
        result = await _pipeline.run_registration(
            paths, git, "p", confirmed, context=_Context()
        )
        assert {entry["repository"] for entry in result["stores"]} == {
            ".",
            "extensions/second",
        }
        record = read_product_data(paths, "p")
        assert record is not None
        assert sorted(repo.url.text for repo in record.definition.repositories) == (
            sorted([primary_url, other_url])
        )


async def test_product_operations_are_not_cancellable_and_leave_no_interrupted_entry_after_a_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Product operations cannot cancel, and a kill leaves no lingering entry."""
    _ = (
        _ops.set_credentials_spec,
        _ops.record_supported_range_spec,
        _ops.move_ownership_spec,
        _ops.unregister_product_spec,
    )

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
        _ = await _registered(paths, git, primary_url, definition)
        _set_range(paths, ">=0.0")

        gate = asyncio.Event()
        real_replace = _ops.replace_credentials

        async def _blocking_replace(*args: Any, **kwargs: Any) -> Any:
            gate.set()
            await release.wait()
            return await real_replace(*args, **kwargs)

        release = asyncio.Event()
        monkeypatch.setattr(_ops, "replace_credentials", _blocking_replace)
        engine = Engine(
            paths=paths,
            catalogue=OperationCatalogue([_ops.set_credentials_spec(paths)]),
            release="0.1.0",
        )
        task = asyncio.ensure_future(
            engine.call(
                CallRequest(
                    operation="set_credentials",
                    target={"product": "p", "workspace": None},
                    params={"credentials": []},
                    subscribe=False,
                ),
                subscriber=None,
            )
        )
        await asyncio.wait_for(gate.wait(), timeout=30.0)
        operations = read_operations(paths.operations_path)
        live = [entry for entry in operations.entries if entry.id]
        assert len(live) == 1
        live_id = live[0].id
        assert isinstance(live_id, str)
        with pytest.raises(HubRefusal) as cancel_info:
            engine.cancel(live_id)
        assert cancel_info.value.reason.value == "not-cancellable"
        release.set()
        started = await asyncio.wait_for(task, timeout=60.0)
        assert isinstance(started, Started)
        settled = await _wait_outcome(paths, "p")
        assert settled.status.value == "done"
        monkeypatch.undo()

        class _Killed(Exception):
            pass

        async def _kill_each_write(
            operation: str, params: JsonObject, attempt: int
        ) -> bool:
            # Every module binds `write_record_atomic` by name; patch each
            # use site so the kill lands wherever the operation writes.
            targets = (_engine_module, _product_records, staging_mod)
            calls = 0

            def _wrap(real: Any, want: int) -> Any:
                def _write(*args: Any, **kwargs: Any) -> Any:
                    nonlocal calls
                    calls += 1
                    if calls == want:
                        raise _Killed()
                    return real(*args, **kwargs)

                return _write

            for module in targets:
                monkeypatch.setattr(
                    module,
                    "write_record_atomic",
                    _wrap(module.write_record_atomic, attempt),
                )
            try:
                local_engine = Engine(
                    paths=paths,
                    catalogue=OperationCatalogue(
                        [
                            _ops.set_credentials_spec(paths),
                            _ops.record_supported_range_spec(paths),
                            _ops.move_ownership_spec(paths),
                            _ops.unregister_product_spec(
                                paths,
                                DockerEngine(
                                    None, environment={}, work_dir=paths.boundaries_dir
                                ),
                            ),
                        ]
                    ),
                    release="0.1.0",
                )
                started_call = await local_engine.call(
                    CallRequest(
                        operation=operation,
                        target={"product": "p", "workspace": None},
                        params=params,
                        subscribe=False,
                    ),
                    subscriber=None,
                )
                assert isinstance(started_call, Started)
            except _Killed:
                killed = True
            else:
                try:
                    killed = await _wait_settled(paths, operation)
                finally:
                    monkeypatch.undo()
                return killed
            finally:
                monkeypatch.undo()
            operations_now = read_operations(paths.operations_path)
            assert not [
                entry
                for entry in operations_now.entries
                if getattr(entry, "status", None) == "interrupted"
                and getattr(entry, "operation", None) == operation
            ]
            return killed

        for attempt in range(1, 13):
            killed_credentials = await _kill_each_write(
                "set_credentials", {"credentials": []}, attempt
            )
            killed_range = await _kill_each_write(
                "record_supported_range", {"supportedHubVersions": ">=0.0"}, attempt
            )
            killed_move = await _kill_each_write("move_ownership", {}, attempt)
            if not (killed_credentials or killed_range or killed_move):
                break
        else:
            pytest.fail("a product operation never completed without a kill")

        for attempt in range(1, 13):
            await _kill_each_write("unregister_product", {}, attempt)
            registry = read_registry(paths.registry_path)
            if "p" in registry.products:
                continue
            operations_now = read_operations(paths.operations_path)
            assert not [
                entry
                for entry in operations_now.entries
                if getattr(entry, "operation", None) == "unregister_product"
            ]
            break
        assert "p" not in read_registry(paths.registry_path).products
