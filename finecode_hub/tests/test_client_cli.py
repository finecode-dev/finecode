"""Client library and CLI (Task 1.10)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import shutil
import signal
import sys
import tempfile
import typing
from pathlib import Path

import pytest
from finecode_jsonrpc import TransportLimits, start_unix_server
from finecode_jsonrpc.server_transport import StreamServerTransport

from finecode_hub import __version__ as HUB_VERSION
from finecode_hub import model as _model
from finecode_hub.paths import HubPaths, InstallIdentity

SERVE_TEST_OPS = Path(__file__).resolve().parent / "support" / "serve_test_ops.py"

_SHORT_ROOTS: list[Path] = []


@pytest.fixture(autouse=True)
def _cleanup_short_dirs() -> typing.Iterator[None]:
    yield
    for base in _SHORT_ROOTS:
        shutil.rmtree(base, ignore_errors=True)
    _SHORT_ROOTS.clear()


def _short_state_dir(name: str) -> Path:
    base = Path(tempfile.mkdtemp(prefix="hubc-"))
    _SHORT_ROOTS.append(base)
    return base / name


def _paths_at(state_dir: Path) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity.of_prefix(state_dir),
    )


def _serve_command(
    paths: HubPaths, release: str, extra_args: list[str] | None = None
) -> list[str]:
    command = [
        sys.executable,
        str(SERVE_TEST_OPS),
        "--state-dir",
        str(paths.state_dir),
        "--install-prefix",
        str(paths.install.prefix),
        "--release",
        release,
    ]
    if extra_args:
        command.extend(extra_args)
    return command


async def test_server_environment_holds_only_defined_keys() -> None:
    """A Hub-spawned server runs with exactly the defined environment."""
    from finecode_hub.client import ensure_server
    from finecode_hub.server import server_environment

    paths = _paths_at(_short_state_dir("state"))
    os.environ["GIT_DIR"] = "/tmp/should-not-leak"
    os.environ["GIT_CONFIG_COUNT"] = "1"
    os.environ["GIT_CONFIG_KEY_0"] = "x"
    os.environ["DOCKER_HOST"] = "unix:///tmp/should-not-leak.sock"
    os.environ["SSH_AUTH_SOCK"] = "/tmp/should-not-leak.sock"
    try:
        client = await ensure_server(
            paths,
            release=HUB_VERSION,
            server_command=_serve_command(paths, HUB_VERSION),
        )
    finally:
        for key in (
            "GIT_DIR",
            "GIT_CONFIG_COUNT",
            "GIT_CONFIG_KEY_0",
            "DOCKER_HOST",
            "SSH_AUTH_SOCK",
        ):
            _ = os.environ.pop(key, None)
    try:
        child_pid = client.server_pid
        assert child_pid is not None, "client exposes the spawned server pid"
        environ = Path(f"/proc/{child_pid}/environ").read_bytes().split(b"\0")
        pairs = dict(
            part.split("=", 1)
            for part in (e.decode() for e in environ if e)
            if "=" in part
        )
        expected = server_environment(paths)
        assert pairs == expected
    finally:
        await client.close()


async def test_config_refusal_reported_by_ensure_server() -> None:
    """A bad hub.toml surfaces as config-unsupported with no server left."""
    from finecode_hub.client import ensure_server
    from finecode_hub.errors import HubRefusal

    paths = _paths_at(_short_state_dir("state"))
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(paths.state_dir, 0o700)
    _ = paths.config_path.write_text("[operations]\n", encoding="utf-8")
    with pytest.raises(HubRefusal) as exc_info:
        await ensure_server(
            paths,
            release=HUB_VERSION,
            server_command=_serve_command(paths, HUB_VERSION),
        )
    refusal = exc_info.value.to_wire()
    assert refusal["reason"] == "config-unsupported"
    assert refusal["concerns"].get("key") == "operations"
    assert refusal["concerns"].get("path") == str(paths.config_path)
    assert paths.start_failure_path.exists()
    assert not paths.socket_path.exists()


async def test_reach_does_not_start_server_and_next_call_does() -> None:
    """Reach reports how to reach the install without starting a server."""
    from finecode_hub import cli

    paths = _paths_at(_short_state_dir("state"))
    server_command = _serve_command(paths, HUB_VERSION)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(["reach"], paths=paths, server_command=server_command)
    assert code == 0
    text = out.getvalue()
    assert str(paths.socket_path) in text
    assert "not running" in text
    assert not paths.socket_path.exists()

    out2 = io.StringIO()
    with contextlib.redirect_stdout(out2):
        code2 = cli.main(["operations"], paths=paths, server_command=server_command)
    assert code2 == 0
    assert paths.socket_path.exists()


async def test_cli_matches_api_outcome_and_reason() -> None:
    """Every CLI command reports the same outcome and reason as its API call."""
    import json as json_lib

    from finecode_hub import cli, wire
    from finecode_hub.client import ensure_server
    from finecode_hub.model import Answered

    paths = _paths_at(_short_state_dir("state"))
    server_command = _serve_command(paths, HUB_VERSION)

    async def _api_result(
        method: str, params: dict[str, typing.Any] | None
    ) -> typing.Any:
        client = await ensure_server(
            paths, release=HUB_VERSION, server_command=server_command
        )
        try:
            if method == "hub/listOperations":
                infos = await client.list_operations()
                return {"operations": [wire.operation_info_to_wire(i) for i in infos]}
            if method == "hub/call" and params is not None:
                assert params["operation"] == "status"
                answered = await client.call(
                    "status",
                    {"product": None, "workspace": None},
                    {},
                )
                assert isinstance(answered, Answered)
                return wire.as_json(wire.overview_to_wire(await client.overview()))
            raise AssertionError(method)
        finally:
            await client.close()

    status_params: dict[str, typing.Any] = {
        "operation": "status",
        "target": {"product": None, "workspace": None},
    }
    for argv, method, params in (
        (["operations", "--json"], "hub/listOperations", None),
        (
            ["status", "--json"],
            "hub/call",
            status_params,
        ),
    ):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(argv, paths=paths, server_command=server_command)
        assert code == 0
        assert json_lib.loads(out.getvalue()) == await _api_result(method, params)

    for argv in (
        ["cancel", "no-such-op", "--json"],
        ["follow", "no-such-op", "--json"],
    ):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, paths=paths, server_command=server_command)
        assert code == 1
        refusal = json_lib.loads(out.getvalue() or err.getvalue() or "{}")
        reason = refusal.get("reason", refusal.get("data", {}).get("reason"))
        assert reason == "unknown-operation-id"


async def test_client_ignores_unknown_result_fields() -> None:
    """A client ignores result fields its release does not know."""
    from finecode_hub.client import ensure_server

    paths = _paths_at(_short_state_dir("state"))
    paths.install_dir.mkdir(parents=True, exist_ok=True)

    async def _on_connection(transport: StreamServerTransport) -> None:
        async def _handle(message: dict[str, typing.Any]) -> None:
            request_id = message.get("id")
            method = message.get("method")
            if method == "hub/handshake":
                transport.send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "apiVersion": {"major": 1, "minor": 0},
                            "release": "9.9.9",
                            "install": {
                                "id": "x" * 16,
                                "prefix": None,
                                "command": None,
                                "socket": None,
                            },
                            "futureField": {"nested": [1, 2, 3]},
                        },
                    }
                )
            elif method == "hub/listOperations":
                transport.send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "operations": [],
                            "futureField": "zzz",
                        },
                    }
                )
            elif method == "hub/call":
                transport.send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "kind": "answered",
                            "result": {
                                "install": {
                                    "id": "x" * 16,
                                    "prefix": None,
                                    "command": None,
                                    "socket": None,
                                },
                                "release": "9.9.9",
                                "apiVersion": {"major": 1, "minor": 0},
                                "products": [],
                                "operations": [],
                                "outcomes": [],
                                "recordProblems": [],
                                "futureField": 1,
                            },
                        },
                    }
                )
            else:
                transport.send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32601, "message": "nope"},
                    }
                )

        transport.on_message(_handle)
        closed = asyncio.Event()

        async def _closed() -> None:
            closed.set()

        transport.on_exit(_closed)
        await closed.wait()

    handle = await start_unix_server(
        paths.socket_path,
        _on_connection,
        limits=TransportLimits(
            max_frame_bytes=1024 * 1024, max_queued_bytes=1024 * 1024
        ),
        mode=0o600,
    )
    try:
        paths.install_dir.mkdir(parents=True, exist_ok=True)
        client = await ensure_server(
            paths,
            release="9.9.9",
            server_command=[
                sys.executable,
                "-c",
                "import time; time.sleep(30)",
            ],
        )
        try:
            from finecode_hub import model

            operations = await client.list_operations()
            assert operations == ()
            overview = await client.overview()
            assert overview.release == "9.9.9"
            assert overview.install == model.InstallRef(
                id="x" * 16, prefix=None, command=None, socket=None
            )
            assert overview.products == ()
            assert overview.operations == ()
            assert overview.outcomes == ()
            assert overview.record_problems == ()
        finally:
            await client.close()
    finally:
        await handle.close()


async def test_new_release_replaces_idle_server_and_watcher_reconnects() -> None:
    """A new release replaces an idle server; watchers see server-replaced."""
    from finecode_hub.client import ensure_server

    paths = _paths_at(_short_state_dir("state"))
    old = await ensure_server(
        paths, release="0.0.1", server_command=_serve_command(paths, "0.0.1")
    )
    try:
        watcher_gone: list[str] = []

        async def _watch() -> str:
            reason = await old.wait_closed()
            watcher_gone.append(reason)
            return reason

        watch_task = asyncio.get_running_loop().create_task(_watch())
        new = await ensure_server(
            paths, release="0.0.2", server_command=_serve_command(paths, "0.0.2")
        )
        try:
            reason = await asyncio.wait_for(watch_task, timeout=10.0)
            assert reason == "server-replaced"
            assert new.release == "0.0.2"
            operations = await new.list_operations()
            names = {entry.name for entry in operations}
            assert "status" in names
        finally:
            await new.close()
    finally:
        await old.close()


def _write_owned_product(paths: HubPaths, supported: str = ">=0.0.0") -> None:
    paths.shared_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(paths.state_dir, 0o700)
    with contextlib.suppress(OSError):
        os.chmod(paths.shared_dir, 0o700)
    _ = paths.registry_path.write_text(
        json.dumps(
            {
                "format": 1,
                "installs": {
                    paths.install.id: {
                        "prefix": str(paths.install.prefix),
                        "command": str(paths.command),
                        "socket": str(paths.socket_path),
                        "release": HUB_VERSION,
                    }
                },
                "products": {
                    "p": {
                        "owner": paths.install.id,
                        "supported_hub_versions": supported,
                    }
                },
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


async def test_new_release_reports_both_and_changes_nothing_while_running() -> None:
    """A running operation blocks a release replace and is reported."""
    from finecode_hub import cli
    from finecode_hub.client import ServerReleaseMismatch, ensure_server

    paths = _paths_at(_short_state_dir("state"))
    _write_owned_product(paths)
    old = await ensure_server(
        paths, release="0.0.1", server_command=_serve_command(paths, "0.0.1")
    )
    try:
        from finecode_hub.model import Started as _Started

        started = await old.call(
            "wait",
            {"product": "p", "workspace": "w"},
            {"seconds": 30},
        )
        assert isinstance(started, _Started)
        operation_id = started.operation_id
        with pytest.raises(ServerReleaseMismatch) as exc_info:
            await ensure_server(
                paths, release="0.0.2", server_command=_serve_command(paths, "0.0.2")
            )
        assert exc_info.value.server_release == "0.0.1"
        assert exc_info.value.client_release == "0.0.2"
        assert exc_info.value.operation == "wait"
        outcome_holder: list[_model.FinishedEvent] = []
        old.on_finished(
            operation_id,
            lambda event: outcome_holder.append(event),
        )
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(
                ["status", "--json"],
                paths=paths,
                server_command=_serve_command(paths, "0.0.2"),
            )
        assert code == 3
        combined = out.getvalue() + err.getvalue()
        assert "0.0.1" in combined
        assert HUB_VERSION in combined
    finally:
        await old.close()


async def test_ctrl_c_in_follow_detaches_operation_continues() -> None:
    """SIGINT in follow exits 130 with the detach line; the operation goes on."""
    paths = _paths_at(_short_state_dir("state"))
    _write_owned_product(paths)
    script = (
        "import signal, sys; signal.signal(signal.SIGINT, signal.default_int_handler); "
        "from finecode_hub import cli; "
        "from finecode_hub.paths import HubPaths, InstallIdentity; "
        f"from pathlib import Path; paths=HubPaths(state_dir=Path({str(paths.state_dir)!r}), "
        f"install=InstallIdentity.of_prefix(Path({str(paths.install.prefix)!r}))); "
        "sys.exit(cli.main(['follow', sys.argv[1]], paths=paths, "
        f"server_command={_serve_command(paths, HUB_VERSION)!r}))"
    )
    from finecode_hub.client import ensure_server

    starter = await ensure_server(
        paths, release=HUB_VERSION, server_command=_serve_command(paths, HUB_VERSION)
    )
    try:
        started = await starter.request_raw(
            "hub/call",
            {
                "operation": "wait",
                "target": {"product": "p", "workspace": "w"},
                "params": {"seconds": 5},
                "subscribe": False,
            },
        )
        assert isinstance(started, dict)
        operation_id = started.get("operationId")
        assert isinstance(operation_id, str)
    finally:
        await starter.close()
    env = dict(os.environ)
    root = Path(__file__).resolve().parents[2]
    extra = [str(root / "finecode_hub" / "src"), str(root / "finecode_jsonrpc" / "src")]
    env["PYTHONPATH"] = os.pathsep.join(
        [*extra, env["PYTHONPATH"]] if env.get("PYTHONPATH") else extra
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        operation_id,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        await asyncio.sleep(2.0)
        child.send_signal(signal.SIGINT)
        try:
            raw_out, raw_err = await asyncio.wait_for(child.communicate(), timeout=20.0)
        except TimeoutError:
            child.kill()
            raise AssertionError("follow did not exit after SIGINT") from None
        stdout = raw_out.decode()
        stderr = raw_err.decode()
        assert child.returncode == 130, (child.returncode, stdout, stderr)
        assert "continues" in (stdout + stderr)
        assert "cancel" in (stdout + stderr)
    finally:
        running: typing.Any = child.returncode
        if running is None:
            child.kill()
            await child.wait()
    checker = await ensure_server(
        paths, release=HUB_VERSION, server_command=_serve_command(paths, HUB_VERSION)
    )
    try:
        for _ in range(200):
            overview = await checker.overview()
            if any(
                o.operation_id == operation_id and o.status == "done"
                for o in overview.outcomes
            ):
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("operation did not finish done after detach")
    finally:
        await checker.close()


async def test_cli_refusal_output_forms() -> None:
    """CLI refusal output pins the human line and the JSON document."""
    import json as json_lib

    from finecode_hub import cli

    paths = _paths_at(_short_state_dir("state"))
    server_command = _serve_command(paths, HUB_VERSION)
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(
            ["cancel", "no-such-op"], paths=paths, server_command=server_command
        )
    assert code == 1
    err_text = err.getvalue().strip()
    assert err_text.startswith("unknown-operation-id: ")
    assert '"operationId": "no-such-op"' in err_text

    out2 = io.StringIO()
    err2 = io.StringIO()
    with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
        code2 = cli.main(
            ["cancel", "no-such-op", "--json"],
            paths=paths,
            server_command=server_command,
        )
    assert code2 == 1
    document = json_lib.loads(out2.getvalue())
    assert document["reason"] == "unknown-operation-id"
    assert document["concerns"] == {"operationId": "no-such-op"}
    assert isinstance(document["message"], str) and document["message"]


async def test_client_returns_typed_values() -> None:
    """Typed client results carry model values, not raw dicts."""
    from finecode_hub import model
    from finecode_hub.api_types import OperationScope
    from finecode_hub.client import ensure_server
    from finecode_hub.model import Answered

    paths = _paths_at(_short_state_dir("state"))
    server_command = _serve_command(paths, HUB_VERSION)
    client = await ensure_server(
        paths, release=HUB_VERSION, server_command=server_command
    )
    try:
        result = await client.call("status", {"product": None, "workspace": None}, {})
        assert isinstance(result, Answered)
        assert isinstance(result.result, dict)
        overview = await client.overview()
        assert isinstance(overview, model.Overview)
        assert isinstance(overview.install, model.InstallRef)
        assert overview.api_version == model.ApiVersion(1, 0)
        assert overview.release == HUB_VERSION
        operations = await client.list_operations()
        assert isinstance(operations, tuple)
        assert all(isinstance(info, model.OperationInfo) for info in operations)
        assert all(isinstance(info.scope, OperationScope) for info in operations)
        assert "status" in {info.name for info in operations}
    finally:
        await client.close()


async def test_client_refuses_result_missing_required_field() -> None:
    """A subscribe result missing a field is invalid-request, not a dict."""
    from finecode_jsonrpc import TransportLimits, start_unix_server

    from finecode_hub.client import ensure_server
    from finecode_hub.errors import HubRefusal, ReasonName

    paths = _paths_at(_short_state_dir("state"))
    paths.install_dir.mkdir(parents=True, exist_ok=True)

    async def _on_connection(transport: StreamServerTransport) -> None:
        async def _handle(message: dict[str, typing.Any]) -> None:
            request_id = message.get("id")
            method = message.get("method")
            if method == "hub/handshake":
                transport.send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "apiVersion": {"major": 1, "minor": 0},
                            "release": "9.9.9",
                            "install": {
                                "id": "x" * 16,
                                "prefix": "/x",
                                "command": "/x/bin/finecode-hub",
                                "socket": "/x/sock",
                            },
                        },
                    }
                )
            elif method == "hub/subscribe":
                transport.send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "operationId": "abc",
                            "operation": "wait",
                            "target": {"product": "p", "workspace": "w"},
                            "install": "0" * 16,
                            "release": "0.1.0",
                            "startedAt": "t",
                            "lastProgress": None,
                            "interruptedReason": None,
                        },
                    }
                )
            else:
                transport.send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32601, "message": "nope"},
                    }
                )

        transport.on_message(_handle)
        closed = asyncio.Event()

        async def _closed() -> None:
            closed.set()

        transport.on_exit(_closed)
        await closed.wait()

    handle = await start_unix_server(
        paths.socket_path,
        _on_connection,
        limits=TransportLimits(
            max_frame_bytes=1024 * 1024, max_queued_bytes=1024 * 1024
        ),
        mode=0o600,
    )
    try:
        client = await ensure_server(
            paths,
            release="9.9.9",
            server_command=[sys.executable, "-c", "import time; time.sleep(30)"],
        )
        try:
            with pytest.raises(HubRefusal) as exc_info:
                await client.subscribe("abc")
            assert exc_info.value.reason == ReasonName.INVALID_REQUEST
            assert exc_info.value.message == "Bad subscribe result from the server"
        finally:
            await client.close()
    finally:
        await handle.close()
