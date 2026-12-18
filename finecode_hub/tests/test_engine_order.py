"""Engine call order and catalogue admission (Task 1.7)."""

from __future__ import annotations

import asyncio
import json
import sys
import typing
from pathlib import Path

import pytest

from finecode_hub.api_types import OperationScope
from finecode_hub.catalogue import release_catalogue
from finecode_hub.config import read_hub_config
from finecode_hub.engine import Engine, OperationCatalogue
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.model import Answered, CallRequest, Started
from finecode_hub.paths import HubPaths, InstallIdentity
from finecode_hub.records import RecordLoaded, read_record
from tests.support.ops import make_spec, run_ok

OTHER_ID = "f" * 16
OWN_ID = "0" * 16


def _paths_at(state_dir: Path, install_id: str = OWN_ID) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity(id=install_id, prefix=state_dir),
    )


def _write_registry(
    paths: HubPaths,
    installs: dict[str, typing.Any],
    products: dict[str, typing.Any],
) -> None:
    paths.shared_dir.mkdir(parents=True, exist_ok=True)
    _ = paths.registry_path.write_text(
        json.dumps(
            {"format": 1, "installs": installs, "products": products},
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def _write_operations(paths: HubPaths, entries: list[typing.Any]) -> None:
    paths.shared_dir.mkdir(parents=True, exist_ok=True)
    _ = paths.operations_path.write_text(
        json.dumps({"format": 1, "entries": entries, "outcomes": {}}, indent=2) + "\n",
        encoding="utf-8",
    )


def _record_bytes(paths: HubPaths) -> tuple[bytes | None, bytes | None]:
    registry = (
        paths.registry_path.read_bytes() if paths.registry_path.exists() else None
    )
    operations = (
        paths.operations_path.read_bytes() if paths.operations_path.exists() else None
    )
    return registry, operations


def _other_install() -> dict[str, typing.Any]:
    return {
        "prefix": "/other",
        "command": "/other/bin/finecode-hub",
        "socket": "/other/sock",
        "release": "0.2.0",
    }


def _dead_entry(
    operation: str, product: str, workspace: str | None, install: str
) -> dict[str, typing.Any]:
    return {
        "id": "e1",
        "operation": operation,
        "scope": "workspace" if workspace is not None else "product",
        "product": product,
        "workspace": workspace,
        "install": install,
        "release": "0.1.0",
        "server_pid": 1,
        "server_started": 0.0,
        "started_at": "2026-01-01T00:00:00+00:00",
        "excludes_workspaces": False,
        "if_server_dies": "interrupted",
        "status": "running",
        "interrupted_reason": None,
    }


def _call(
    operation: str, product: str | None = None, workspace: str | None = None
) -> CallRequest:
    return CallRequest(
        operation=operation,
        target={"product": product, "workspace": workspace},
        params={},
        subscribe=False,
    )


def _result(call_result: typing.Any) -> typing.Any:
    assert isinstance(call_result, Answered)
    return call_result.result


async def _wait_quiet(paths: HubPaths) -> None:
    for _ in range(200):
        loaded = read_record(paths.operations_path)
        if isinstance(loaded, RecordLoaded) and loaded.data.get("entries") == []:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("operation did not finish")


async def test_list_then_unknown_name_refused_naming_it(tmp_path: Path) -> None:
    paths = _paths_at(tmp_path / "state")
    catalogue = OperationCatalogue(
        [
            make_spec("alpha", OperationScope.WORKSPACE),
            make_spec("beta", OperationScope.PRODUCT),
        ]
    )
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    assert [info.name for info in catalogue.infos()] == ["alpha", "beta"]
    _write_registry(paths, {}, {})
    _write_operations(paths, [])
    before = _record_bytes(paths)
    with pytest.raises(HubRefusal) as exc_info:
        await engine.call(_call("no-such-op", "p", "w"), subscriber=None)
    assert exc_info.value.reason.value == ReasonName.UNKNOWN_OPERATION.value
    assert exc_info.value.concerns.get("operation") == "no-such-op"
    assert _record_bytes(paths) == before


async def test_unknown_operation_precedes_not_owner(tmp_path: Path) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OTHER_ID: _other_install()},
        {"p": {"owner": OTHER_ID, "supported_hub_versions": None}},
    )
    catalogue = OperationCatalogue([make_spec("op", OperationScope.WORKSPACE)])
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    with pytest.raises(HubRefusal) as exc_info:
        await engine.call(_call("no-such-op", "p", "w"), subscriber=None)
    assert exc_info.value.reason.value == ReasonName.UNKNOWN_OPERATION.value


async def test_not_owner_names_owning_install_and_reach(tmp_path: Path) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OTHER_ID: _other_install()},
        {"p": {"owner": OTHER_ID, "supported_hub_versions": ">=0.1"}},
    )
    _write_operations(paths, [_dead_entry("their-op", "p", "w", OTHER_ID)])
    catalogue = OperationCatalogue([make_spec("op", OperationScope.WORKSPACE)])
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    with pytest.raises(HubRefusal) as exc_info:
        await engine.call(_call("op", "p", "w"), subscriber=None)
    assert exc_info.value.reason.value == ReasonName.NOT_OWNER.value
    install: typing.Any = exc_info.value.concerns.get("install")
    assert install["id"] == OTHER_ID
    assert install["socket"] == "/other/sock"
    assert install["command"] == "/other/bin/finecode-hub"


async def test_not_owner_precedes_version_refusal(tmp_path: Path) -> None:
    paths = _paths_at(tmp_path / "state")
    _write_registry(
        paths,
        {OTHER_ID: _other_install()},
        {"p": {"owner": OTHER_ID, "supported_hub_versions": "<0.1"}},
    )
    catalogue = OperationCatalogue([make_spec("op", OperationScope.WORKSPACE)])
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    with pytest.raises(HubRefusal) as exc_info:
        await engine.call(_call("op", "p", "w"), subscriber=None)
    assert exc_info.value.reason.value == ReasonName.NOT_OWNER.value


async def test_version_range_in_out_missing_and_allowed_ops(tmp_path: Path) -> None:
    catalogue = OperationCatalogue(
        [
            make_spec("op", OperationScope.WORKSPACE, run=run_ok),
            make_spec(
                "free", OperationScope.WORKSPACE, allowed_outside_version_range=True
            ),
        ]
    )
    own_install = {
        "prefix": "/own",
        "command": "/own/bin/finecode-hub",
        "socket": "/own/sock",
        "release": "0.1.0",
    }

    async def _attempt(
        state: Path, products: dict[str, typing.Any], operation: str
    ) -> tuple[typing.Any, bool, HubPaths]:
        paths = _paths_at(state)
        _write_registry(paths, {OWN_ID: own_install}, products)
        _write_operations(paths, [])
        before = _record_bytes(paths)
        engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
        try:
            result = await engine.call(_call(operation, "p", "w"), subscriber=None)
        except HubRefusal as exc:
            result = exc
        return result, _record_bytes(paths) == before, paths

    in_range, _, in_range_paths = await _attempt(
        tmp_path / "s1",
        {"p": {"owner": OWN_ID, "supported_hub_versions": ">=0.1"}},
        "op",
    )
    assert isinstance(in_range, Started)
    await _wait_quiet(in_range_paths)

    out_of_range, out_same, _ = await _attempt(
        tmp_path / "s2",
        {"p": {"owner": OWN_ID, "supported_hub_versions": "<0.1"}},
        "op",
    )
    assert isinstance(out_of_range, HubRefusal)
    assert out_of_range.reason.value == ReasonName.HUB_VERSION_UNSUPPORTED.value
    assert out_of_range.concerns.get("release") == "0.1.0"
    assert out_of_range.concerns.get("range") == "<0.1"
    assert out_same

    missing_range, missing_same, _ = await _attempt(
        tmp_path / "s3", {"p": {"owner": OWN_ID}}, "op"
    )
    assert isinstance(missing_range, HubRefusal)
    assert missing_range.reason.value == ReasonName.HUB_VERSION_UNSUPPORTED.value
    assert missing_range.concerns.get("range") is None
    assert missing_same

    free_out, _, free_out_paths = await _attempt(
        tmp_path / "s4",
        {"p": {"owner": OWN_ID, "supported_hub_versions": "<0.1"}},
        "free",
    )
    assert isinstance(free_out, Started)
    await _wait_quiet(free_out_paths)
    free_missing, _, free_missing_paths = await _attempt(
        tmp_path / "s5", {"p": {"owner": OWN_ID}}, "free"
    )
    assert isinstance(free_missing, Started)
    await _wait_quiet(free_missing_paths)


async def test_version_refusal_precedes_exclusion(tmp_path: Path) -> None:
    paths = _paths_at(tmp_path / "state")
    own = OWN_ID
    _write_registry(
        paths,
        {OWN_ID: _other_install()},
        {"p": {"owner": own, "supported_hub_versions": "<0.1"}},
    )
    _write_operations(paths, [_dead_entry("running-op", "p", "w", own)])
    catalogue = OperationCatalogue([make_spec("op", OperationScope.WORKSPACE)])
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    with pytest.raises(HubRefusal) as exc_info:
        await engine.call(_call("op", "p", "w"), subscriber=None)
    assert exc_info.value.reason.value == ReasonName.HUB_VERSION_UNSUPPORTED.value


async def test_unreadable_registry_refuses_with_cause_status_still_lists(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    paths.shared_dir.mkdir(parents=True, exist_ok=True)
    _ = paths.registry_path.write_text("[oops", encoding="utf-8")
    catalogue = OperationCatalogue([make_spec("op", OperationScope.WORKSPACE)])
    engine = Engine(paths=paths, catalogue=catalogue, release="0.1.0")
    with pytest.raises(HubRefusal) as exc_info:
        await engine.call(_call("op", "p", "w"), subscriber=None)
    assert exc_info.value.reason.value == ReasonName.RECORD_UNREADABLE.value
    assert exc_info.value.concerns.get("path") == str(paths.registry_path)
    assert exc_info.value.concerns.get("cause") == "damaged"

    status_engine = Engine(
        paths=paths, catalogue=release_catalogue(paths), release="0.1.0"
    )
    status = await status_engine.call(_call("status"), subscriber=None)
    assert isinstance(status, Answered)
    problems = _result(status)["recordProblems"]
    assert len(problems) == 1
    assert problems[0]["reason"] == ReasonName.RECORD_UNREADABLE.value
    assert problems[0]["concerns"].get("cause") == "damaged"


async def test_hub_config_naming_operation_refused(tmp_path: Path) -> None:
    paths = _paths_at(tmp_path / "state")
    paths.config_path.parent.mkdir(parents=True, exist_ok=True)
    _ = paths.config_path.write_text("[operations]\n", encoding="utf-8")
    with pytest.raises(HubRefusal) as exc_info:
        read_hub_config(paths)
    assert exc_info.value.reason.value == ReasonName.CONFIG_UNSUPPORTED.value
    assert exc_info.value.concerns.get("key") == "operations"
    assert exc_info.value.concerns.get("path") == str(paths.config_path)

    _ = paths.config_path.write_text("other = 1\n", encoding="utf-8")
    with pytest.raises(HubRefusal) as other_info:
        read_hub_config(paths)
    assert other_info.value.concerns.get("key") == "other"

    paths.config_path.unlink()
    read_hub_config(paths)
    _ = paths.config_path.write_text("format = 1\n", encoding="utf-8")
    read_hub_config(paths)


async def test_release_catalogue_is_own_code_and_loads_no_extension(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    assert release_catalogue(paths).names() == [
        "status",
        "propose_registration",
        "register_product",
        "reconfirm_product",
        "set_credentials",
        "record_supported_range",
        "set_otel",
        "unregister_product",
        "move_ownership",
        "propose_layout",
        "start",
        "stop",
        "recreate",
        "migrate_remote",
        "start_services",
        "stop_services",
    ]
    script = (
        "import json, sys;"
        "import finecode_hub.engine, finecode_hub.catalogue;"
        "import tempfile;"
        "from pathlib import Path;"
        "from finecode_hub.paths import HubPaths, InstallIdentity;"
        "root = Path(tempfile.mkdtemp());"
        "catalogue_paths = HubPaths(state_dir=root, install=InstallIdentity(id=chr(48) * 16, prefix=root));"
        "names = finecode_hub.catalogue.release_catalogue(catalogue_paths).names();"
        "bad = sorted(m for m in sys.modules"
        " if m.split('.')[0] in {'finecode', 'finecode_extension_api',"
        " 'finecode_extension_runner', 'finecode_agents_tooling'});"
        "print(json.dumps({'names': names, 'bad': bad}))"
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await child.communicate()
    assert child.returncode == 0, stderr.decode()
    loaded = json.loads(stdout.decode())
    assert loaded["names"] == [
        "status",
        "propose_registration",
        "register_product",
        "reconfirm_product",
        "set_credentials",
        "record_supported_range",
        "set_otel",
        "unregister_product",
        "move_ownership",
        "propose_layout",
        "start",
        "stop",
        "recreate",
        "migrate_remote",
        "start_services",
        "stop_services",
    ]
    assert loaded["bad"] == []


async def test_workspace_config_naming_an_operation_has_no_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _ = (workspace / "pyproject.toml").write_text(
        "[tool.finecode]\n[tool.finecode.hub.operations]\n", encoding="utf-8"
    )
    monkeypatch.chdir(workspace)
    paths = _paths_at(tmp_path / "state")
    catalogue = release_catalogue(paths)
    assert catalogue.names() == [
        "status",
        "propose_registration",
        "register_product",
        "reconfirm_product",
        "set_credentials",
        "record_supported_range",
        "set_otel",
        "unregister_product",
        "move_ownership",
        "propose_layout",
        "start",
        "stop",
        "recreate",
        "migrate_remote",
        "start_services",
        "stop_services",
    ]


async def test_overview_lists_owner_only_for_foreign_products(
    tmp_path: Path,
) -> None:
    paths = _paths_at(tmp_path / "state")
    own = OWN_ID
    _write_registry(
        paths,
        {OWN_ID: _other_install(), OTHER_ID: _other_install()},
        {
            "p1": {"owner": own, "supported_hub_versions": ">=0.1"},
            "p2": {"owner": OTHER_ID, "supported_hub_versions": ">=0.1"},
        },
    )
    engine = Engine(paths=paths, catalogue=release_catalogue(paths), release="0.1.0")
    status = await engine.call(_call("status"), subscriber=None)
    products = {view["name"]: view for view in _result(status)["products"]}
    assert products["p1"]["supportedHubVersions"] == ">=0.1"
    assert products["p1"]["ownedHere"] is True
    assert set(products["p2"]) == {"name", "owner", "ownedHere", "otelOn"}
    assert products["p2"]["ownedHere"] is False
    assert products["p2"]["owner"]["socket"] == "/other/sock"
    assert products["p2"]["owner"]["command"] == "/other/bin/finecode-hub"
