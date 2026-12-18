"""The per-product otel setting and its `set_otel` operation.

The setting is off until the product's owner turns it on; the operation
changes the registry entry and nothing else. An older release that does
not know the setting keeps it, because it rides in the entry's unknown
keys there.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from finecode_jsonrpc import JsonObject, JsonValue

from finecode_hub.api_types import OperationScope
from finecode_hub.catalogue import release_catalogue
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
from finecode_hub.products import pipeline as _pipeline
from finecode_hub.records import (
    ProductEntry,
    RecordedOutcome,
    StateLock,
    read_operations,
    read_registry,
    update_registry,
)
from tests.support import forge
from tests.support.definitions import CONTAINER_TABLE
from tests.support.fake_engine import FakeEngine
from tests.support.ops import make_spec

OWN_ID = "0" * 16
OTHER_ID = "f" * 16


def _paths(tmp_path: Path) -> HubPaths:
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id=OWN_ID, prefix=tmp_path),
    )
    ensure_state_dir(paths)
    return paths


def _write_registry(paths: HubPaths, products: dict[str, Any]) -> None:
    paths.shared_dir.mkdir(parents=True, exist_ok=True)
    _ = paths.registry_path.write_text(
        json.dumps({"format": 1, "installs": {}, "products": products}),
        encoding="utf-8",
    )


def _owned_product(**over: Any) -> dict[str, Any]:
    product: dict[str, Any] = {"owner": OWN_ID, "supported_hub_versions": ">=0.0"}
    product.update(over)
    return product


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


def _engine(paths: HubPaths, fake: FakeEngine) -> Engine:
    return Engine(
        paths=paths,
        catalogue=release_catalogue(paths, container_engine=fake),
        release="0.1.0",
    )


async def _call_set_otel(
    engine: Engine, paths: HubPaths, on: JsonValue, product: str = "p"
) -> RecordedOutcome:
    started = await engine.call(
        CallRequest(
            operation="set_otel",
            target={"product": product, "workspace": None},
            params={"on": on},
            subscribe=False,
        ),
        subscriber=None,
    )
    assert isinstance(started, Started)
    return await _wait_outcome(paths, product)


async def test_set_otel_records_the_setting_and_starts_nothing(tmp_path: Path) -> None:
    """`set_otel` writes only the registry entry; a repeat changes nothing."""
    paths = _paths(tmp_path)
    _write_registry(paths, {"p": _owned_product()})
    fake = FakeEngine(paths)
    engine = _engine(paths, fake)

    done = await _call_set_otel(engine, paths, True)
    assert done.status.value == "done"
    assert done.result == {"on": True, "changed": True}
    assert read_registry(paths.registry_path).products["p"].otel_on is True

    again = await _call_set_otel(engine, paths, True)
    assert again.status.value == "done"
    assert again.result == {"on": True, "changed": False}

    off = await _call_set_otel(engine, paths, False)
    assert off.result == {"on": False, "changed": True}
    assert read_registry(paths.registry_path).products["p"].otel_on is False
    assert fake.calls == []


async def test_set_otel_and_workspace_operations_exclude_each_other(
    tmp_path: Path,
) -> None:
    """`set_otel` and a workspace start refuse each other while running."""
    paths = _paths(tmp_path)
    _write_registry(paths, {"p": _owned_product()})
    fake = FakeEngine(paths)
    catalogue = release_catalogue(paths, container_engine=fake)
    specs: list[Any] = []
    set_otel = catalogue.get("set_otel")
    if set_otel is not None:
        specs.append(set_otel)
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def _hold(_context: Any, _params: JsonObject) -> JsonObject:
        entered.set()
        await gate.wait()
        return {}

    specs.append(make_spec("hold", OperationScope.WORKSPACE, run=_hold))
    prod_gate = asyncio.Event()
    prod_entered = asyncio.Event()
    if set_otel is not None:
        real_run = set_otel.run

        async def _gated_run(context: Any, params: JsonObject) -> JsonObject:
            prod_entered.set()
            await prod_gate.wait()
            return await real_run(context, params)

        specs[0] = dataclasses.replace(set_otel, run=_gated_run)
    engine = Engine(paths=paths, catalogue=OperationCatalogue(specs), release="0.1.0")

    started = await engine.call(
        CallRequest(
            operation="hold",
            target={"product": "p", "workspace": "w"},
            params={},
            subscribe=False,
        ),
        subscriber=None,
    )
    assert isinstance(started, Started)
    await asyncio.wait_for(entered.wait(), timeout=30.0)
    with pytest.raises(HubRefusal) as live_info:
        await engine.call(
            CallRequest(
                operation="set_otel",
                target={"product": "p", "workspace": None},
                params={"on": True},
                subscribe=False,
            ),
            subscriber=None,
        )
    assert live_info.value.reason.value == "operation-running"
    gate.set()
    _ = await _wait_outcome(paths, "p/w")

    started_ot = await engine.call(
        CallRequest(
            operation="set_otel",
            target={"product": "p", "workspace": None},
            params={"on": True},
            subscribe=False,
        ),
        subscriber=None,
    )
    assert isinstance(started_ot, Started)
    await asyncio.wait_for(prod_entered.wait(), timeout=30.0)
    with pytest.raises(HubRefusal) as workspace_info:
        await engine.call(
            CallRequest(
                operation="hold",
                target={"product": "p", "workspace": "w"},
                params={},
                subscribe=False,
            ),
            subscriber=None,
        )
    assert workspace_info.value.reason.value == "operation-running"
    prod_gate.set()
    outcome = await _wait_outcome(paths, "p")
    assert outcome.status.value == "done"
    assert read_registry(paths.registry_path).products["p"].otel_on is True


def _spawn_child(script: Path, state_dir: Path, ready: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, str(script), str(state_dir), str(ready)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


async def test_killed_server_while_set_otel_writes_leaves_old_or_new(
    tmp_path: Path,
) -> None:
    """A server killed mid-write leaves the old or the new value, readable."""
    paths = _paths(tmp_path)
    _write_registry(paths, {"p": _owned_product()})
    fake = FakeEngine(paths)
    engine = _engine(paths, fake)
    done = await _call_set_otel(engine, paths, True)
    assert done.status.value == "done"

    script = tmp_path / "child_set_otel.py"
    _ = script.write_text(
        "import asyncio, sys, time\n"
        "from pathlib import Path\n"
        "from finecode_hub import records\n"
        "from finecode_hub.engine import OperationContext\n"
        "from finecode_hub import model\n"
        "from finecode_hub.paths import HubPaths, InstallIdentity\n"
        "from finecode_hub.products.ops import set_otel_spec\n"
        "ready = Path(sys.argv[2])\n"
        "real = records.write_record_atomic\n"
        "def gated(path, data):\n"
        "    ready.write_text('ready', encoding='utf-8')\n"
        "    time.sleep(120)\n"
        "    return real(path, data)\n"
        "records.write_record_atomic = gated\n"
        "paths = HubPaths(state_dir=Path(sys.argv[1]), install=InstallIdentity(id='0' * 16, prefix=Path(sys.argv[1]).parent))\n"
        "spec = set_otel_spec(paths)\n"
        "ctx = OperationContext('child-op', model.Target(product='p', workspace=None))\n"
        "asyncio.run(spec.run(ctx, {'on': False}))\n",
        encoding="utf-8",
    )
    ready = tmp_path / "child-ready"
    child = _spawn_child(script, paths.state_dir, ready)
    try:
        for _ in range(600):
            if ready.exists():
                break
            if child.poll() is not None:
                pytest.fail(
                    f"child exited early: {child.stderr.read() if child.stderr else ''}"
                )
            await asyncio.sleep(0.1)
        assert ready.exists(), "child never reached its gated write"
        child.kill()
        _ = child.wait(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
            _ = child.wait(timeout=30)

    entry = read_registry(paths.registry_path).products["p"]
    assert entry.otel_on in (False, True)
    after = await _call_set_otel(engine, paths, False)
    assert after.status.value == "done"
    assert read_registry(paths.registry_path).products["p"].otel_on is False


async def test_set_otel_refusals(tmp_path: Path) -> None:
    """Unregistered, foreign-owned, out-of-range and bad params are refused."""
    paths = _paths(tmp_path)
    _write_registry(paths, {"p": _owned_product()})
    fake = FakeEngine(paths)
    engine = _engine(paths, fake)

    with pytest.raises(HubRefusal) as unknown_info:
        await engine.call(
            CallRequest(
                operation="set_otel",
                target={"product": "nope", "workspace": None},
                params={"on": True},
                subscribe=False,
            ),
            subscriber=None,
        )
    assert unknown_info.value.reason.value == "unknown-product"

    _write_registry(paths, {"p": _owned_product(owner=OTHER_ID)})
    with pytest.raises(HubRefusal) as owner_info:
        await engine.call(
            CallRequest(
                operation="set_otel",
                target={"product": "p", "workspace": None},
                params={"on": True},
                subscribe=False,
            ),
            subscriber=None,
        )
    assert owner_info.value.reason.value == "not-owner"

    _write_registry(paths, {"p": _owned_product(supported_hub_versions=">=9.0")})
    with pytest.raises(HubRefusal) as range_info:
        await engine.call(
            CallRequest(
                operation="set_otel",
                target={"product": "p", "workspace": None},
                params={"on": True},
                subscribe=False,
            ),
            subscriber=None,
        )
    assert range_info.value.reason.value == "hub-version-unsupported"

    _write_registry(paths, {"p": _owned_product()})
    param_sets: list[JsonObject] = [{}, {"on": "yes"}]
    for params in param_sets:
        started = await engine.call(
            CallRequest(
                operation="set_otel",
                target={"product": "p", "workspace": None},
                params=params,
                subscribe=False,
            ),
            subscriber=None,
        )
        assert isinstance(started, Started)
        failed = await _wait_outcome(paths, "p")
        assert failed.status.value == "failed"
        assert failed.reason == "invalid-request"
        assert failed.concerns.get("key") == "on"
    assert read_registry(paths.registry_path).products["p"].otel_on is False


def test_older_release_keeps_the_setting_and_starts_no_otel(tmp_path: Path) -> None:
    """A Part 4s parse/write round-trip keeps `otel_on` and unknown keys.

    The older release never starts otel: its `KNOWN_SERVICES` (checked on
    the committed source text) has no otel member.
    """
    paths = _paths(tmp_path)
    _write_registry(
        paths, {"p": _owned_product(owner="i1", otel_on=True, otel_future=1)}
    )
    registry = read_registry(paths.registry_path)

    def _touch(reg: Any) -> None:
        reg.products["p"] = ProductEntry(
            owner=reg.products["p"].owner,
            supported_hub_versions=reg.products["p"].supported_hub_versions,
            otel_on=True,
            extra=reg.products["p"].extra,
        )

    with StateLock(paths).hold():
        update_registry(paths.registry_path, _touch)
    data = json.loads(paths.registry_path.read_text(encoding="utf-8"))
    assert data["products"]["p"]["otel_on"] is True
    assert data["products"]["p"]["otel_future"] == 1
    assert registry.products["p"].extra.get("otel_future") == 1

    repo_root = Path(__file__).resolve().parents[3]
    source = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "show",
            "62200f68:finecode_hub/src/finecode_hub/boundaries/service_templates.py",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    known = source.split("KNOWN_SERVICES", 1)[1].split(")", 1)[0]
    assert "otel" not in known.lower()
    assert "OTEL" not in known


class _Context:
    """The operation context surface the registration pipeline needs."""

    def __init__(self) -> None:
        self.widen_calls = 0

    async def widen_exclusion(self) -> None:
        self.widen_calls += 1


def _forge_paths(
    tmp_path: Path, log: Path, cert: Path | None
) -> tuple[HubPaths, HubGit]:
    wrapper = forge.git_wrapper(tmp_path, "bin", str(log), cert)
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id=OWN_ID, prefix=tmp_path),
    )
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
    return paths, git


def _definition(primary_url: str, second_url: str) -> bytes:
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
        "optional = true\n" + CONTAINER_TABLE
    ).encode()


def _serve_primary(tmp_path: Path, definition: bytes) -> Path:
    primary = forge.init_repo(tmp_path / "primary")
    _ = forge.git(primary, "config", "user.name", "Test")
    _ = forge.git(primary, "config", "commit.gpgsign", "false")
    personal = primary / "templates" / "personal"
    personal.mkdir(parents=True, exist_ok=True)
    _ = (personal / "owner.toml").write_text("owner = true\n", encoding="utf-8")
    _ = (primary / "finecode-product.toml").write_bytes(definition)
    _ = forge.git(primary, "add", "-A")
    _ = forge.git(primary, "commit", "-q", "-m", "product")
    return primary


def _serve_second(tmp_path: Path) -> Path:
    second = forge.init_repo(tmp_path / "second")
    _ = forge.git(second, "config", "user.name", "Test")
    _ = forge.git(second, "config", "commit.gpgsign", "false")
    _ = (second / "lib.txt").write_text("second\n", encoding="utf-8")
    _ = forge.git(second, "add", "-A")
    _ = forge.git(second, "commit", "-q", "-m", "second")
    return second


async def _registered(
    paths: HubPaths, git: HubGit, primary_url: str, definition: bytes
) -> None:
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
            "definitionDigest": hashlib.sha256(definition).hexdigest(),
            "credentials": [],
            "templatesHostDir": None,
            "existingStores": [],
        }
    )
    result = await _pipeline.run_registration(
        paths, git, "p", confirmed, context=_Context()
    )
    assert result["layoutRoot"] == str(layout)


async def test_registration_writes_off_and_range_and_ownership_keep_the_setting(
    tmp_path: Path,
) -> None:
    """Registration writes off; range and ownership writes keep the value."""
    paths = _paths(tmp_path)
    _write_registry(paths, {"p": _owned_product(owner=OTHER_ID)})

    def _turn_on(registry: Any) -> None:
        entry = registry.products["p"]
        registry.products["p"] = ProductEntry(
            owner=entry.owner,
            supported_hub_versions=">=0.0",
            extra=entry.extra,
            otel_on=True,
        )

    with StateLock(paths).hold():
        update_registry(paths.registry_path, _turn_on)
    assert read_registry(paths.registry_path).products["p"].otel_on is True

    fake = FakeEngine(paths)
    engine = _engine(paths, fake)
    calls: list[tuple[str, JsonObject]] = [
        ("move_ownership", {}),
        ("record_supported_range", {"supportedHubVersions": ">=0.1"}),
    ]
    for operation, params in calls:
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
        outcome = await _wait_outcome(paths, "p")
        assert outcome.status.value == "done", outcome.reason
    entry = read_registry(paths.registry_path).products["p"]
    assert entry.owner == OWN_ID
    assert entry.supported_hub_versions == ">=0.1"
    assert entry.otel_on is True

    reg_root = tmp_path / "reg"
    reg_root.mkdir()
    root = reg_root / "forge"
    root.mkdir()
    log = reg_root / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, reg_root / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(reg_root, definition)
        second = _serve_second(reg_root)
        for source_repo, name in ((primary, "primary.git"), (second, "second.git")):
            target = root / name
            shutil.rmtree(target, ignore_errors=True)
            _ = forge.git(
                reg_root, "clone", "-q", "--bare", str(source_repo), str(target)
            )
        reg_paths, git = _forge_paths(reg_root, log, cert)
        await _registered(reg_paths, git, primary_url, definition)
    registered = read_registry(reg_paths.registry_path).products["p"]
    assert registered.otel_on is False
    raw = json.loads(reg_paths.registry_path.read_text(encoding="utf-8"))
    assert "otel_on" not in raw["products"]["p"]
