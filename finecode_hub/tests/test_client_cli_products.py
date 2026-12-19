"""Client methods and CLI commands for the product operations (Task 3.12).

The CLI confirms a registration by prompt or by digest and refuses
without either; with exactly one product registered its name may be
omitted. `--json` prints the API result or refusal verbatim. Client
methods return typed results and refuse malformed ones instead of
raising `KeyError`.
"""

from __future__ import annotations

import asyncio
import collections.abc
import contextlib
import hashlib
import io
import json
import shutil
import sys
import tempfile
import threading
import typing
from pathlib import Path

import pytest
from finecode_jsonrpc import (
    ConnectionClosed,
    JsonObject,
    TransportLimits,
    start_unix_server,
)
from finecode_jsonrpc.server_transport import StreamServerTransport

from finecode_hub import __version__ as HUB_VERSION
from finecode_hub import cli
from finecode_hub import client as _client_module
from finecode_hub.catalogue import release_catalogue
from finecode_hub.client import ensure_server
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.model import InstallRef
from finecode_hub.paths import HubPaths, InstallIdentity, ensure_state_dir
from finecode_hub.products import api as products_api
from finecode_hub.products.api import ConfirmedRegistration
from finecode_hub.products.records import (
    CredentialRef,
    CredentialRefKind,
    Source,
    SourceKind,
    read_product_data,
)
from finecode_hub.server import run_server
from tests.support import forge
from tests.support.definitions import CONTAINER_TABLE

_SHORT_ROOTS: list[Path] = []


@pytest.fixture(autouse=True)
def _cleanup_short_dirs() -> typing.Iterator[None]:
    yield
    for base in _SHORT_ROOTS:
        shutil.rmtree(base, ignore_errors=True)
    _SHORT_ROOTS.clear()


def _short_state_dir(name: str) -> Path:
    base = Path(tempfile.mkdtemp(prefix="hubp-"))
    _SHORT_ROOTS.append(base)
    return base / name


def _paths_at(state_dir: Path) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity.of_prefix(state_dir),
    )


class _ThreadServer:
    """A real server on its own thread; the test loop stays free for the forge.

    The CLI drives it through the socket exactly like a spawned server.
    """

    def __init__(self, paths: HubPaths) -> None:
        self._paths = paths
        self._release_catalogue = release_catalogue
        self._run_server = run_server
        self._loop = asyncio.new_event_loop()
        self._task: asyncio.Task[int] | None = None
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._run())

    async def _run(self) -> None:
        self._task = asyncio.get_running_loop().create_task(
            self._run_server(
                paths=self._paths,
                catalogue=self._release_catalogue(self._paths),
                release=HUB_VERSION,
            )
        )
        with contextlib.suppress(asyncio.CancelledError):
            await self._task

    def __enter__(self) -> HubPaths:
        ensure_state_dir(self._paths)
        self._thread.start()
        return self._paths

    def __exit__(self, *exc: object) -> None:
        task, loop = self._task, self._loop
        if task is not None:
            _ = loop.call_soon_threadsafe(task.cancel)
        self._thread.join(timeout=30.0)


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


def _serve_repositories(tmp_path: Path, definition: bytes) -> tuple[Path, Path]:
    primary = forge.init_repo(tmp_path / "primary")
    _ = forge.git(primary, "config", "user.name", "Test")
    _ = forge.git(primary, "config", "user.email", "test@example.com")
    _ = forge.git(primary, "config", "commit.gpgsign", "false")
    personal = primary / "templates" / "personal"
    personal.mkdir(parents=True, exist_ok=True)
    _ = (personal / "owner.toml").write_text("owner = true\n", encoding="utf-8")
    _ = (primary / "finecode-product.toml").write_bytes(definition)
    _ = forge.git(primary, "add", "-A")
    _ = forge.git(primary, "commit", "-q", "-m", "product")
    second = forge.init_repo(tmp_path / "second")
    _ = forge.git(second, "config", "user.name", "Test")
    _ = forge.git(second, "config", "user.email", "test@example.com")
    _ = forge.git(second, "config", "commit.gpgsign", "false")
    _ = (second / "lib.txt").write_text("second\n", encoding="utf-8")
    _ = forge.git(second, "add", "-A")
    _ = forge.git(second, "commit", "-q", "-m", "second")
    for source, repo_name in ((primary, "primary.git"), (second, "second.git")):
        target = tmp_path / "forge" / repo_name
        shutil.rmtree(target, ignore_errors=True)
        _ = forge.git(tmp_path, "clone", "-q", "--bare", str(source), str(target))
    return primary, second


class _TtyInput(io.StringIO):
    """A terminal stdin answering one line."""

    def isatty(self) -> bool:
        return True


def _digest_of(definition: bytes) -> str:
    return hashlib.sha256(definition).hexdigest()


class _SshForge:
    """One ssh-served forge with the client config trusting it."""

    def __init__(
        self, primary_url: str, second_url: str, prefix: str, config: Path
    ) -> None:
        self.primary_url = primary_url
        self.second_url = second_url
        self.prefix = prefix
        self.config = config
        self.flags = [
            "--credential",
            f"ssh-config:{prefix}={config}",
        ]


@contextlib.asynccontextmanager
async def _ssh_forge(
    tmp_path: Path, root: Path
) -> collections.abc.AsyncGenerator[_SshForge, None]:
    """Serve the fixture repositories over ssh with key auth and known hosts."""
    key, public = forge.key_pair(tmp_path, "client-key")
    async with forge.ssh_server(root, authorized=[public]) as (port, host_key):
        known_hosts = tmp_path / "known_hosts"
        _ = known_hosts.write_text(f"[127.0.0.1]:{port} {host_key}\n", encoding="utf-8")
        config = forge.write_config(
            tmp_path,
            "ssh-config",
            HostName="127.0.0.1",
            Port=str(port),
            User="git",
            IdentityFile=str(key),
            UserKnownHostsFile=str(known_hosts),
            IdentitiesOnly="yes",
        )
        prefix = f"ssh://git@127.0.0.1:{port}/"
        primary_url = f"{prefix}{root}/primary.git"
        second_url = f"{prefix}{root}/second.git"
        yield _SshForge(primary_url, second_url, prefix, config)


async def _cli_main(
    argv: list[str], paths: HubPaths, server_command: list[str] | None = None
) -> int:
    """Run the CLI off the test loop so the forge keeps serving."""
    return await asyncio.to_thread(
        cli.main, argv, paths=paths, server_command=server_command
    )


async def test_cli_register_confirms_by_prompt_or_digest_and_refuses_without_either(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Registration confirms by prompt or digest, and refuses without either.

    A digest equal to the shown one registers; an answered prompt does;
    with neither a terminal nor the flag the command refuses with exit 2.
    """
    argv = [
        "register",
        "p",
        "--url",
        "https://example.com/primary.git",
        "--layout-root",
        str(tmp_path / "layout"),
        "--confirm-digest",
        "0" * 64,
    ]
    _ = cli._build_parser().parse_args(argv)

    root = tmp_path / "forge"
    root.mkdir()
    paths = _paths_at(_short_state_dir("state"))
    # A real server on its own thread: the test loop stays free for the forge.
    _server = _ThreadServer(paths)
    _ = _server.__enter__()
    server_command = None
    try:
        serve = _ssh_forge(tmp_path, root)
        forge_fixture = await serve.__aenter__()
        try:
            definition = _definition(
                forge_fixture.primary_url, forge_fixture.second_url
            )
            _ = _serve_repositories(tmp_path, definition)
            digest = _digest_of(definition)
            layout = tmp_path / "layout"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = await _cli_main(
                    [
                        "register",
                        "p",
                        "--url",
                        forge_fixture.primary_url,
                        "--layout-root",
                        str(layout),
                        *forge_fixture.flags,
                        "--confirm-digest",
                        digest,
                    ],
                    paths,
                    server_command,
                )
            assert code == 0
            record = read_product_data(paths, "p")
            assert record is not None
            assert record.commit

            other_layout = tmp_path / "layout-prompt"
            templates_host = tmp_path / "templates-host"
            templates_host.mkdir()
            monkeypatch.setattr(sys, "stdin", _TtyInput("y\n"))
            with contextlib.redirect_stdout(io.StringIO()):
                prompt_code = await _cli_main(
                    [
                        "register",
                        "q",
                        "--url",
                        forge_fixture.primary_url,
                        "--layout-root",
                        str(other_layout),
                        *forge_fixture.flags,
                        "--templates-dir",
                        str(templates_host),
                    ],
                    paths,
                    server_command,
                )
            assert prompt_code == 0
            assert read_product_data(paths, "q") is not None

            declined_layout = tmp_path / "layout-declined"
            monkeypatch.setattr(sys, "stdin", _TtyInput("\n"))
            with contextlib.redirect_stdout(io.StringIO()):
                declined = await _cli_main(
                    [
                        "register",
                        "declined",
                        "--url",
                        forge_fixture.primary_url,
                        "--layout-root",
                        str(declined_layout),
                        *forge_fixture.flags,
                    ],
                    paths,
                    server_command,
                )
            assert declined == 1
            assert read_product_data(paths, "declined") is None

            monkeypatch.setattr(sys, "stdin", io.StringIO(""))
            third_layout = tmp_path / "layout-third"
            with contextlib.redirect_stdout(io.StringIO()):
                refused = await _cli_main(
                    [
                        "register",
                        "third",
                        "--url",
                        forge_fixture.primary_url,
                        "--layout-root",
                        str(third_layout),
                        *forge_fixture.flags,
                    ],
                    paths,
                    server_command,
                )
            assert refused == 2
            assert read_product_data(paths, "third") is None
        finally:
            await serve.__aexit__(None, None, None)
    finally:
        _server.__exit__(None, None, None)


async def test_cli_one_product_may_be_omitted_and_several_require_it() -> None:
    """With exactly one product its name may be omitted; else it is required."""
    argv: list[str] = [
        "credentials",
        "--credential",
        "ssh-key:ssh://git@example.com/=x",
    ]
    _ = cli._build_parser().parse_args(argv)

    paths = _paths_at(_short_state_dir("state"))
    # A real server on its own thread: the test loop stays free for the forge.
    _server = _ThreadServer(paths)
    _ = _server.__enter__()
    server_command = None

    def _write_registry(names: list[str]) -> None:
        products: dict[str, dict[str, object]] = {
            name: {
                "owner": "0" * 16,
                "supported_hub_versions": ">=0.0",
                "extra": {},
            }
            for name in names
        }
        paths.shared_dir.mkdir(parents=True, exist_ok=True)
        _ = paths.registry_path.write_text(
            json.dumps(
                {
                    "format": 1,
                    "installs": {},
                    "products": products,
                }
            ),
            encoding="utf-8",
        )

    server_command = None
    try:
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            assert (
                await _cli_main(
                    ["propose-layout", "--layout-root", "/x"],
                    paths,
                    server_command,
                )
                == 2
            )
        assert "no product is registered" in err.getvalue()

        _write_registry(["p"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert (
                await _cli_main(
                    ["propose-layout", "--layout-root", "/x"], paths, server_command
                )
                == 0
            )
        assert "product p" in out.getvalue()

        _write_registry(["p", "q"])
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            assert (
                await _cli_main(
                    ["propose-layout", "--layout-root", "/x"],
                    paths,
                    server_command,
                )
                == 2
            )
        message = err.getvalue()
        assert "p" in message and "q" in message

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert (
                await _cli_main(
                    ["propose-layout", "q", "--layout-root", "/x"],
                    paths,
                    server_command,
                )
                == 0
            )
    finally:
        _server.__exit__(None, None, None)


async def test_cli_json_prints_the_api_result_or_refusal_verbatim_for_each_command(
    tmp_path: Path,
) -> None:
    """Every command's `--json` prints the API result or refusal verbatim."""
    argv: list[str] = [
        "propose",
        "--url",
        "https://example.com/primary.git",
        "--layout-root",
        "/x",
    ]
    _ = cli._build_parser().parse_args(argv)

    root = tmp_path / "forge"
    root.mkdir()
    paths = _paths_at(_short_state_dir("state"))
    # A real server on its own thread: the test loop stays free for the forge.
    _server = _ThreadServer(paths)
    _ = _server.__enter__()
    server_command = None
    try:
        serve = _ssh_forge(tmp_path, root)
        forge_fixture = await serve.__aenter__()
        try:
            definition = _definition(
                forge_fixture.primary_url, forge_fixture.second_url
            )
            _ = _serve_repositories(tmp_path, definition)
            digest = _digest_of(definition)
            layout = tmp_path / "layout"
            client = await ensure_server(paths, release=HUB_VERSION)
            try:
                credentials = (
                    CredentialRef(
                        kind=CredentialRefKind.SSH_CONFIG,
                        prefix=forge_fixture.prefix,
                        value=str(forge_fixture.config),
                    ),
                )
                expected_proposal = await client.propose_registration(
                    Source(
                        kind=SourceKind.FETCHED,
                        url=forge_fixture.primary_url,
                        path=None,
                        ref=None,
                    ),
                    str(layout),
                    credentials,
                )
            finally:
                await client.close()

            async def _run_json(argv: list[str]) -> typing.Any:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = await _cli_main(argv, paths, server_command)
                assert code == 0, argv
                return [json.loads(line) for line in out.getvalue().splitlines()]

            (proposal_doc,) = await _run_json(
                [
                    "propose",
                    "--url",
                    forge_fixture.primary_url,
                    "--layout-root",
                    str(layout),
                    *forge_fixture.flags,
                    "--json",
                ]
            )
            assert proposal_doc == expected_proposal

            register_docs = await _run_json(
                [
                    "register",
                    "p",
                    "--url",
                    forge_fixture.primary_url,
                    "--layout-root",
                    str(layout),
                    *forge_fixture.flags,
                    "--confirm-digest",
                    digest,
                    "--json",
                ]
            )
            assert len(register_docs) == 2
            assert register_docs[0] == expected_proposal
            assert register_docs[1]["commit"] == expected_proposal["commit"]
            assert {entry["repository"] for entry in register_docs[1]["stores"]} == {
                ".",
                "extensions/second",
            }

            (layout_doc,) = await _run_json(
                ["propose-layout", "p", "--layout-root", str(layout), "--json"]
            )
            assert layout_doc["product"] == "p"
            assert "wrappersWithoutRecord" in layout_doc

            assert await _run_json(["range", "p", ">=0.0", "--json"]) == [{}]
            reconfirm_docs = await _run_json(
                [
                    "reconfirm",
                    "p",
                    "--url",
                    forge_fixture.primary_url,
                    "--layout-root",
                    str(layout),
                    *forge_fixture.flags,
                    "--confirm-digest",
                    digest,
                    "--json",
                ]
            )
            assert reconfirm_docs[1]["commit"] == expected_proposal["commit"]

            assert await _run_json(
                ["credentials", "p", *forge_fixture.flags, "--json"]
            ) == [{}]
            assert await _run_json(["move-ownership", "p", "--json"]) == [{}]
            (unregister_doc,) = await _run_json(["unregister", "p", "--json"])
            assert set(unregister_doc["removed"]) == {"product-record", "repositories"}

            failing = io.StringIO()
            with contextlib.redirect_stdout(failing):
                code = await _cli_main(
                    [
                        "credentials",
                        "p",
                        "--credential",
                        "ssh-key:ssh://git@example.com/=x",
                        "--json",
                    ],
                    paths,
                    server_command,
                )
            assert code == 1
            refusal = json.loads(failing.getvalue())
            assert refusal["reason"] == "unknown-product"

            client = await ensure_server(paths, release=HUB_VERSION)
            try:
                with pytest.raises(Exception) as direct_info:
                    await client.set_credentials("p", [])
            finally:
                await client.close()
            assert isinstance(direct_info.value, HubRefusal)
            assert json.loads(failing.getvalue()) == direct_info.value.to_wire()
        finally:
            await serve.__aexit__(None, None, None)
    finally:
        _server.__exit__(None, None, None)


async def test_client_methods_parse_typed_results() -> None:
    """Client methods return typed results and refuse malformed ones."""
    _ = _client_module.HubClient.propose_registration

    paths = _paths_at(_short_state_dir("state"))
    paths.install_dir.mkdir(parents=True, exist_ok=True)

    proposal: products_api.ProposalJson = {
        "source": {"kind": "fetched", "url": "https://example.com/p.git", "ref": None},
        "commit": "c" * 40,
        "definition": {
            "format": 1,
            "repositories": [
                {"path": ".", "url": "https://example.com/p.git", "optional": False}
            ],
            "personal_files": [],
            "templates": [],
            "setup": [],
            "unknownKeys": [],
        },
        "definitionDigest": "d" * 64,
        "unknownKeys": [],
        "credentials": [],
        "existingStores": [],
        "layoutRootExists": False,
    }
    finished: JsonObject = {
        "operationId": "op1",
        "outcome": {
            "operationId": "op1",
            "operation": "register_product",
            "target": {"product": "p", "workspace": None},
            "status": "done",
            "reason": None,
            "concerns": {},
            "result": {
                "layoutRoot": "/L",
                "commit": "c" * 40,
                "stores": [],
            },
            "startedAt": "t",
            "endedAt": "t",
        },
    }

    async def _on_connection(transport: StreamServerTransport) -> None:
        async def _handle(message: dict[str, typing.Any]) -> None:
            request_id = message.get("id")
            method = message.get("method")
            params = message.get("params")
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
            elif method == "hub/call":
                assert isinstance(params, dict)
                inner = params.get("params", {})
                assert isinstance(inner, dict)
                if params.get("operation") == "propose_registration":
                    result = dict(proposal)
                    if inner.get("layoutRoot") == "/broken":
                        del result["commit"]
                    transport.send(
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "result": {"kind": "answered", "result": result},
                        }
                    )
                elif params.get("operation") == "register_product":
                    transport.send(
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "result": {"kind": "started", "operationId": "op1"},
                        }
                    )
                    transport.send(
                        {"jsonrpc": "2.0", "method": "hub/finished", "params": finished}
                    )
                else:
                    transport.send(
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "error": {"code": -32601, "message": "nope"},
                        }
                    )
            elif method == "hub/subscribe":
                transport.send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "operationId": "op1",
                            "operation": "register_product",
                            "target": {"product": "p", "workspace": None},
                            "install": "x" * 16,
                            "release": "9.9.9",
                            "status": "running",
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
            source = Source(
                kind=SourceKind.FETCHED,
                url="https://example.com/p.git",
                path=None,
                ref=None,
            )
            shown = await client.propose_registration(source, "/L", [])
            assert shown["definitionDigest"] == "d" * 64

            with pytest.raises(HubRefusal) as missing_info:
                await client.propose_registration(source, "/broken", [])
            assert missing_info.value.reason == ReasonName.INVALID_REQUEST

            confirmed = ConfirmedRegistration(
                layout_root="/L",
                source=source,
                commit="c" * 40,
                definition_digest="d" * 64,
                credentials=(),
                templates_host_dir=None,
                existing_stores=(),
            )
            outcome = await client.register_product("p", confirmed)
            assert outcome["commit"] == "c" * 40
            assert outcome["layoutRoot"] == "/L"
        finally:
            await client.close()
    finally:
        await handle.close()


async def test_waiting_for_an_outcome_ends_when_the_server_connection_closes() -> None:
    """A server that dies mid-operation ends the wait; it never hangs."""
    closed = asyncio.Event()

    class _Connection:
        def on_notification(self, *_args: object) -> None:
            return None

        async def wait_closed(self) -> str:
            await closed.wait()
            return "eof"

    client = _client_module.HubClient(
        typing.cast(typing.Any, _Connection()),
        install=InstallRef(id="a" * 16, prefix=None, command=None, socket=None),
        release=HUB_VERSION,
    )
    waiting = asyncio.ensure_future(client.wait_finished("op-1"))
    closed.set()
    with pytest.raises(ConnectionClosed):
        await asyncio.wait_for(waiting, timeout=10)


def test_proposal_shows_image_user_capabilities_and_each_command(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The human proposal shows the container settings one by one."""
    from finecode_hub.cli import _print_proposal_human

    proposal: products_api.ProposalJson = {
        "source": {"kind": "host-file", "path": "/p.toml", "ref": None},
        "commit": "c" * 40,
        "definition": {
            "format": 1,
            "repositories": [
                {"path": ".", "url": "git@example.com:a/b.git", "optional": False}
            ],
            "personal_files": [],
            "templates": [],
            "setup": [],
            "unknownKeys": [],
            "container": {
                "image": "img:1",
                "user": "vscode",
                "capabilities": ["SYS_PTRACE"],
                "prepare": [["sh", "a b"]],
                "start": [["run", "now"]],
            },
        },
        "definitionDigest": "d" * 64,
        "unknownKeys": [],
        "credentials": [],
        "existingStores": [],
        "layoutRootExists": False,
    }
    _print_proposal_human(proposal)
    out = capsys.readouterr().out
    assert "image: img:1" in out
    assert "user: vscode" in out
    assert "capability: SYS_PTRACE" in out
    assert "prepare: sh 'a b'" in out
    assert "start: run now" in out


def test_proposal_human_output_names_each_listed_file_and_template(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The human proposal names each personal file, home file and template."""
    proposal: products_api.ProposalJson = {
        "source": {"kind": "host-file", "path": "/p.toml", "ref": None},
        "commit": "c" * 40,
        "definition": {
            "format": 1,
            "repositories": [
                {"path": ".", "url": "git@example.com:a/b.git", "optional": False}
            ],
            "personal_files": [".env"],
            "home_files": [".claude/settings.json"],
            "templates": ["templates/personal"],
            "setup": [],
            "unknownKeys": [],
            "container": {
                "image": "img:1",
                "user": None,
                "capabilities": [],
                "prepare": [],
                "start": [],
            },
        },
        "definitionDigest": "d" * 64,
        "unknownKeys": [],
        "credentials": [],
        "existingStores": [],
        "layoutRootExists": False,
    }
    cli._print_proposal_human(proposal)
    out = capsys.readouterr().out
    assert "personal file: .env" in out
    assert "home file: .claude/settings.json" in out
    assert "template: templates/personal" in out
