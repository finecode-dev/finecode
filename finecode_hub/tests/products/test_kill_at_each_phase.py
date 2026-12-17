"""Kill at every write: registration, reconfirmation, unregistration, move.

Each operation runs in a child server that SIGKILLs itself instead of
performing the Nth write (`os.mkdir`, `os.rename`, `write_record_atomic`),
for every N until one run completes cleanly. Afterwards the product lists
wholly as before or wholly as after, no interrupted entry lingers, and the
next call is never refused for the killed operation (D8.G27).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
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
from finecode_jsonrpc.stream_client import ConnectionClosed

from finecode_hub import __version__ as _HUB_VERSION
from finecode_hub import cli
from finecode_hub.client import ensure_server
from finecode_hub.paths import HubPaths, InstallIdentity, ensure_state_dir
from finecode_hub.products.records import read_product_data
from finecode_hub.records import read_operations, read_registry
from tests.support import forge, spawn_wrapper
from tests.support.definitions import CONTAINER_TABLE

_SHORT_ROOTS: list[Path] = []
_KILL_TIMEOUT_S = 60.0
_KILL_ATTEMPTS = 60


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


def _paths_at(state_dir: Path, install_id: str) -> HubPaths:
    # The server derives the install identity from the prefix path, so each
    # install needs its own existing directory; the readable `install_id`
    # only names it. A forged id (an explicit `InstallIdentity`) would never
    # match the server's hash and the server would not start there.
    prefix = state_dir / f"install-{install_id}"
    prefix.mkdir(mode=0o700, parents=True, exist_ok=True)
    # `mkdir` masks its mode with the umask and leaves existing parents alone:
    # the state directory must be owner-only for `ensure_state_dir`.
    os.chmod(state_dir, 0o700)
    os.chmod(prefix, 0o700)
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity.of_prefix(prefix),
    )


async def _setup_registered(
    state_dir: Path,
    layout: Path,
    primary_url: str,
    credential: str,
    digest: str,
) -> HubPaths:
    """Register product p and record a permissive range, then return setup.

    The setup server is pinned from the test loop for both calls: each CLI
    call below runs in a worker thread, and a server spawned there is liable
    to be killed when that worker's loop drops the subprocess transport, so
    the held client keeps the transport (and the server) alive through the
    setup while the CLI reuses it.
    """
    setup = _paths_at(state_dir, "0" * 16)
    pinned = await ensure_server(setup, release=_HUB_VERSION, server_command=None)
    try:
        code, _ = await _cli_json(
            [
                "register",
                "p",
                "--url",
                primary_url,
                "--layout-root",
                str(layout),
                "--credential",
                credential,
                "--confirm-digest",
                digest,
            ],
            setup,
            None,
        )
        assert code == 0
        code, _ = await _cli_json(["range", "p", ">=0.0"], setup, None)
        assert code == 0
    finally:
        await pinned.close()
    # The kill loop must spawn its own killing server for every attempt: a
    # live setup server would be reused and no kill would ever happen. Kill
    # it deterministically instead of relying on idle shutdown.
    pid = pinned.server_pid
    if pid is not None:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except OSError:
                break
            await asyncio.sleep(0.1)
    return setup


def _commit_of(repo: Path) -> str:
    return forge.git(repo, "rev-parse", "HEAD").decode("utf-8").strip()


def _digest_of(definition: bytes) -> str:
    return hashlib.sha256(definition).hexdigest()


def _definition(primary_url: str) -> bytes:
    return (
        "format = 1\n"
        'templates = ["templates/personal"]\n'
        "\n"
        "[[repositories]]\n"
        'path = "."\n'
        f'url = "{primary_url}"\n'
        + CONTAINER_TABLE
    ).encode()


def _serve_primary(tmp_path: Path, definition: bytes) -> Path:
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
    return primary


async def _cli_json(
    argv: list[str], paths: HubPaths, server_command: list[str] | None
) -> tuple[int, list[typing.Any]]:
    """Run the CLI off the test loop so the forge keeps serving."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = await asyncio.to_thread(
            cli.main, [*argv, "--json"], paths=paths, server_command=server_command
        )
    return code, [json.loads(line) for line in out.getvalue().splitlines()]


def _wrapper_command() -> list[str]:
    return [sys.executable, str(Path(spawn_wrapper.__file__))]


def _read_registry_names(paths: HubPaths) -> dict[str, str]:
    return {
        name: entry.owner
        for name, entry in read_registry(paths.registry_path).products.items()
    }


def _read_record(paths: HubPaths, product: str) -> dict[str, typing.Any] | None:
    record = read_product_data(paths, product)
    if record is None:
        return None
    return {
        "commit": record.commit,
        "stores": {
            entry.path.as_posix(): entry.status.value for entry in record.stores
        },
    }


def _interrupted_operations(paths: HubPaths) -> list[str]:
    return [
        str(entry.operation)
        for entry in read_operations(paths.operations_path).entries
        if getattr(entry, "status", None) == "interrupted"
    ]


async def _kill_loop(
    state_dir: Path,
    argv: list[str],
    complete: typing.Callable[[], bool],
    *,
    limit: int = _KILL_ATTEMPTS,
    install: str | None = None,
) -> None:
    """Run one CLI command under a killing server until it completes cleanly.

    Each attempt kills the child at the next write; after every attempt
    the product must read wholly as before or wholly as after, with no
    interrupted entry left behind. A refusal naming the running or an
    interrupted operation would blame the killed attempt and fails loudly.

    `install` pins every attempt to one install (the owner): operations the
    engine gates on ownership (re-confirmation, unregistration) are refused
    from any other install. Registration and ownership moves keep the
    default per-attempt install.
    """
    ensure_state_dir(_paths_at(state_dir, "0" * 16))
    for attempt in range(1, limit + 1):
        _ = (state_dir / "kill_at").write_text(str(attempt), encoding="utf-8")
        paths = _paths_at(state_dir, install or f"{attempt:016x}")
        try:
            code, documents = await asyncio.wait_for(
                _cli_json(argv, paths, _wrapper_command()), timeout=_KILL_TIMEOUT_S
            )
        except ConnectionClosed:
            # The server killed itself mid-operation: the client saw the close.
            code, documents = 1, typing.cast(list[typing.Any], [])
        assert code != 2, (argv, documents)
        for document in documents:
            if isinstance(document, dict) and document.get("reason") in (
                "operation-running",
                "operation-interrupted",
            ):
                pytest.fail(f"refused for the killed operation: {document!r}")
        assert _interrupted_operations(paths) == [], attempt
        if complete():
            (state_dir / "kill_at").unlink(missing_ok=True)
            return
    pytest.fail("the operation never completed without a kill")


@contextlib.asynccontextmanager
async def _ssh_forge(
    tmp_path: Path,
) -> typing.AsyncGenerator[dict[str, str], None]:
    """Serve one primary repository over ssh with a trusting client config."""
    key, public = forge.key_pair(tmp_path, "kill-key")
    root = tmp_path / "forge"
    root.mkdir()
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
        yield {
            "root": str(root),
            "prefix": prefix,
            "url": f"{prefix}{root}/primary.git",
            "credential": f"ssh-config:{prefix}={config}",
        }


async def test_kill_during_registration_leaves_old_or_new_and_reruns(
    tmp_path: Path,
) -> None:
    """A killed registration leaves no layout, or a wholly registered one."""
    state_dir = _short_state_dir("state")
    ensure_state_dir(_paths_at(state_dir, "0" * 16))
    layout = tmp_path / "layout"
    async with _ssh_forge(tmp_path) as forge_info:
        primary_url = forge_info["url"]
        definition = _definition(primary_url)
        _ = _serve_primary(tmp_path, definition)
        _ = forge.git(
            tmp_path,
            "clone",
            "-q",
            "--bare",
            str(tmp_path / "primary"),
            str(tmp_path / "forge" / "primary.git"),
        )
        digest = _digest_of(definition)
        argv = [
            "register",
            "p",
            "--url",
            primary_url,
            "--layout-root",
            str(layout),
            "--credential",
            forge_info["credential"],
            "--confirm-digest",
            digest,
        ]

        commit = _commit_of(tmp_path / "primary")

        def complete() -> bool:
            probe = _paths_at(state_dir, "f" * 16)
            if "p" not in _read_registry_names(probe):
                return False
            record = _read_record(probe, "p")
            return (
                record is not None
                and record["commit"] == commit
                and (layout / ".shared" / "git" / "..git").is_dir()
            )

        await _kill_loop(state_dir, argv, complete)


async def test_kill_during_reconfirmation_keeps_old_or_new_record(
    tmp_path: Path,
) -> None:
    """A killed re-confirmation leaves the old record or the new one."""
    state_dir = _short_state_dir("state")
    ensure_state_dir(_paths_at(state_dir, "0" * 16))
    layout = tmp_path / "layout"
    async with _ssh_forge(tmp_path) as forge_info:
        primary_url = forge_info["url"]
        definition = _definition(primary_url)
        primary = _serve_primary(tmp_path, definition)
        _ = forge.git(
            tmp_path,
            "clone",
            "-q",
            "--bare",
            str(primary),
            str(tmp_path / "forge" / "primary.git"),
        )
        digest = _digest_of(definition)
        commit = forge.git(primary, "rev-parse", "HEAD").decode("utf-8").strip()
        _ = await _setup_registered(
            state_dir, layout, primary_url, forge_info["credential"], digest
        )
        # A new commit with the same definition: old and new records differ.
        _ = forge.git(primary, "commit", "-q", "--allow-empty", "-m", "second")
        shutil.rmtree(tmp_path / "forge" / "primary.git", ignore_errors=True)
        _ = forge.git(
            tmp_path,
            "clone",
            "-q",
            "--bare",
            str(primary),
            str(tmp_path / "forge" / "primary.git"),
        )
        new_commit = _commit_of(primary)
        assert new_commit != commit
        argv = [
            "reconfirm",
            "p",
            "--url",
            primary_url,
            "--layout-root",
            str(layout),
            "--credential",
            forge_info["credential"],
            "--confirm-digest",
            digest,
        ]

        def complete() -> bool:
            probe = _paths_at(state_dir, "f" * 16)
            record = _read_record(probe, "p")
            return record is not None and record["commit"] == new_commit

        await _kill_loop(state_dir, argv, complete, install="0" * 16)


async def test_kill_during_unregistration_leaves_registered_or_gone(
    tmp_path: Path,
) -> None:
    """A killed unregistration leaves the product, or removes it wholly."""
    state_dir = _short_state_dir("state")
    ensure_state_dir(_paths_at(state_dir, "0" * 16))
    layout = tmp_path / "layout"
    async with _ssh_forge(tmp_path) as forge_info:
        primary_url = forge_info["url"]
        definition = _definition(primary_url)
        primary = _serve_primary(tmp_path, definition)
        _ = forge.git(
            tmp_path,
            "clone",
            "-q",
            "--bare",
            str(primary),
            str(tmp_path / "forge" / "primary.git"),
        )
        digest = _digest_of(definition)
        _ = await _setup_registered(
            state_dir, layout, primary_url, forge_info["credential"], digest
        )

        def complete() -> bool:
            probe = _paths_at(state_dir, "f" * 16)
            return "p" not in _read_registry_names(probe)

        await _kill_loop(state_dir, ["unregister", "p"], complete, install="0" * 16)


async def test_kill_during_move_keeps_old_or_new_owner(tmp_path: Path) -> None:
    """A killed ownership move leaves the old owner or the new one."""
    state_dir = _short_state_dir("state")
    ensure_state_dir(_paths_at(state_dir, "0" * 16))
    layout = tmp_path / "layout"
    async with _ssh_forge(tmp_path) as forge_info:
        primary_url = forge_info["url"]
        definition = _definition(primary_url)
        primary = _serve_primary(tmp_path, definition)
        _ = forge.git(
            tmp_path,
            "clone",
            "-q",
            "--bare",
            str(primary),
            str(tmp_path / "forge" / "primary.git"),
        )
        digest = _digest_of(definition)
        setup = await _setup_registered(
            state_dir, layout, primary_url, forge_info["credential"], digest
        )

        def complete() -> bool:
            probe = _paths_at(state_dir, "f" * 16)
            owner = _read_registry_names(probe).get("p")
            return owner is not None and owner != setup.install.id

        await _kill_loop(state_dir, ["move-ownership", "p"], complete)
