"""Network bounds kill the process group and clean up temporaries.

A stalled fetch fails stalled and an overlong one fails timed out, and no
process of the group or temporary file survives either; cancellation
propagates as cancelled, never as a run failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import shutil
import socket
import subprocess
import time
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

import asyncssh
import psutil
import pytest


def _load() -> tuple[ModuleType, ModuleType, ModuleType, ModuleType, ModuleType]:
    # Deferred so each red test fails with an ImportError on the new
    # modules instead of a single collection error.
    from finecode_hub.gitsafe import (  # noqa: PLC0415, I001
        errors as _errors,
    )
    from finecode_hub.gitsafe import (
        limits as _limits,
    )
    from finecode_hub.gitsafe import (
        repository as _repository,
    )
    from finecode_hub.gitsafe import (
        runner as _runner,
    )
    from finecode_hub.gitsafe import (
        urls as _urls,
    )

    return _errors, _limits, _repository, _runner, _urls


def _git(repo: Path, *args: str | bytes) -> bytes:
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


def _init_repo(path: Path) -> Path:
    _ = path.mkdir(parents=True, exist_ok=True)
    _ = _git(path, "init", "-q")
    _ = _git(path, "config", "user.name", "Test")
    _ = _git(path, "config", "user.email", "test@example.com")
    _ = _git(path, "config", "commit.gpgsign", "false")
    _ = _git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    return path


def _origin(path: Path) -> Path:
    repo = _init_repo(path)
    _ = (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _ = (repo / "big.bin").write_bytes(os.urandom(256 * 1024))
    _ = _git(repo, "add", "-A")
    _ = _git(repo, "commit", "-q", "-m", "first")
    _ = (repo / "a.txt").write_text("a\nsecond\n", encoding="utf-8")
    _ = _git(repo, "commit", "-qam", "second")
    return repo


def _key_pair(directory: Path, name: str) -> tuple[Path, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    private = ed25519.Ed25519PrivateKey.generate()
    private_path = directory / name
    _ = private_path.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.OpenSSH,
            serialization.NoEncryption(),
        )
    )
    _ = private_path.chmod(0o600)
    public = (
        private.public_key()
        .public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
        )
        .decode("ascii")
    )
    return private_path, public


def _write_config(directory: Path, name: str, **entries: str) -> Path:
    path = directory / name
    lines = ["Host 127.0.0.1"]
    lines.extend(f"    {key} {value}" for key, value in entries.items())
    _ = path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _wrapper(tmp_path: Path, name: str, log: str) -> Path:
    real = shutil.which("git")
    assert real is not None
    directory = tmp_path / name
    _ = directory.mkdir()
    script = directory / "git"
    _ = script.write_text(
        f'#!/bin/sh\necho "$@" >> {log}\nexec {real} "$@"\n', encoding="utf-8"
    )
    _ = script.chmod(0o755)
    return directory


def _hub(tmp_path: Path, wrapper: Path) -> tuple[Any, Any, Any]:
    _errors, limits, repository, runner, urls = _load()
    _ = _errors, repository, urls
    root = tmp_path / "repos"
    home = tmp_path / "home"
    _ = home.mkdir()
    environment = {
        "PATH": os.pathsep.join([str(wrapper), "/usr/bin", "/bin"]),
        "LANG": "C.UTF-8",
    }
    hub = runner.HubGit(repositories_root=root, environment=environment, user_home=home)
    return hub, limits, repository


@contextlib.asynccontextmanager
async def _holding_server() -> AsyncIterator[int]:
    """Accept TCP connections and hold them open without responding."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.setblocking(False)
    port = listener.getsockname()[1]
    stop = asyncio.Event()
    holders: list[socket.socket] = []

    async def _accept() -> None:
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            try:
                conn, _peer = await asyncio.wait_for(
                    loop.sock_accept(listener), timeout=0.5
                )
            except asyncio.TimeoutError:
                continue
            holders.append(conn)

    task = asyncio.ensure_future(_accept())
    try:
        yield port
    finally:
        stop.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        for holder in holders:
            try:
                holder.close()
            except OSError:
                pass
        listener.close()


class _DribbleSession(asyncssh.SSHServerSession):
    """Serves git-upload-pack, dribbling output so totals exceed stalls."""

    def __init__(self, root: Path, delay: float) -> None:
        self._root = root
        self._delay = delay
        self._proc: Any = None

    def connection_made(self, chan: Any) -> None:
        self._chan = chan

    def exec_requested(self, command: str) -> bool:
        try:
            parts = shlex.split(command)
        except ValueError:
            return False
        if len(parts) != 2 or parts[0] != "git-upload-pack":
            return False
        real = os.path.realpath(parts[1])
        root = os.path.realpath(self._root)
        if real != root and not real.startswith(root + os.sep):
            return False
        asyncio.ensure_future(self._serve(real))
        return True

    def data_received(self, data: bytes, datatype: Any) -> None:
        if self._proc is not None and self._proc.stdin is not None:
            try:
                self._proc.stdin.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def eof_received(self) -> bool:
        try:
            if self._proc is not None and self._proc.stdin is not None:
                self._proc.stdin.close()
        except BrokenPipeError:
            pass
        return True

    def connection_lost(self, _exc: Any) -> None:
        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass

    async def _serve(self, path: str) -> None:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "upload-pack",
            path,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._proc = proc
        assert proc.stdout is not None
        assert proc.stderr is not None

        async def _pump(stream: Any, write: Any) -> None:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    return
                await asyncio.sleep(self._delay)
                try:
                    write(chunk)
                except Exception:
                    return

        await asyncio.gather(
            _pump(proc.stdout, self._chan.write),
            _pump(proc.stderr, self._chan.write_stderr),
        )
        rc = await proc.wait()
        try:
            self._chan.exit(rc)
        except Exception:
            pass


@contextlib.asynccontextmanager
async def _dribbling_server(
    root: Path, *, authorized: list[str], delay: float
) -> AsyncIterator[tuple[int, str]]:
    """An in-process SSH server that dribbles upload-pack output."""
    key_file = root / "host-key"
    if key_file.exists():
        host_key = asyncssh.read_private_key(str(key_file))
    else:
        host_key = asyncssh.generate_private_key("ssh-ed25519")
        _ = key_file.write_bytes(host_key.export_private_key())

    class _Handler(asyncssh.SSHServer):
        def connection_made(self, conn: Any) -> None:
            self._connection = conn

        def begin_auth(self, username: str) -> bool:
            return True

        def public_key_auth_supported(self) -> bool:
            return True

        def validate_public_key(self, username: str, key: Any) -> bool:
            return key.export_public_key().decode().strip() in authorized

        def session_requested(self) -> Any:
            channel = self._connection.create_server_channel(encoding=None)
            return channel, _DribbleSession(root, delay)

    server = await asyncssh.create_server(
        _Handler,
        "127.0.0.1",
        0,
        server_host_keys=[host_key],
    )
    port = server.sockets[0].getsockname()[1]
    try:
        yield port, host_key.export_public_key().decode().strip()
    finally:
        server.close()
        await server.wait_closed()
        for proc in psutil.process_iter(["cmdline"]):
            try:
                cmdline = proc.info["cmdline"] or []
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if any("upload-pack" in part for part in cmdline) and any(
                str(root) in part for part in cmdline
            ):
                try:
                    proc.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass


def _no_processes(marker: str, timeout: float = 30.0) -> None:
    """Poll until no client process mentions the marker.

    The dribbling test server spawns its own ``git upload-pack`` for the
    same path; that process is not part of the fetch group, so it is
    excluded here (the server context cleans it up on exit).
    """
    deadline = time.monotonic() + timeout
    while True:
        alive = [
            proc.pid
            for proc in psutil.process_iter(["cmdline"])
            if proc.info["cmdline"]
            and any(marker in part for part in proc.info["cmdline"])
            and not any("upload-pack" in part for part in proc.info["cmdline"])
        ]
        if not alive:
            return
        assert time.monotonic() < deadline, f"processes left: {alive}"
        time.sleep(0.2)


def _no_temporaries(root: Path, before: set[str], timeout: float = 30.0) -> None:
    """Poll until the directory holds only what it held before."""
    deadline = time.monotonic() + timeout
    while True:
        after = set(os.listdir(root)) if root.exists() else set()
        if after == before:
            return
        assert time.monotonic() < deadline, f"temporaries left: {after - before}"
        time.sleep(0.2)


async def test_stalled_and_overlong_fetch_kill_the_group(tmp_path: Path) -> None:
    """A stall fails stalled and an overlong fetch fails timed out.

    On either, the whole process group is killed and no temporary
    remains; the test polls for both with a timeout as the safety net.
    """
    _errors, limits, repository, runner, urls = _load()
    origin = _origin(tmp_path / "origin")
    served = tmp_path / "served.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(served))
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    wrapper = _wrapper(tmp_path, "bin", str(log))
    hub, _limits, _repository = _hub(tmp_path, wrapper)
    key, _public = _key_pair(tmp_path, "stall-key")
    from finecode_hub.gitsafe.runner import NetworkBounds

    root = tmp_path / "repos"
    async with _holding_server() as port:
        known_hosts = tmp_path / "known_hosts"
        _ = known_hosts.write_text("", encoding="utf-8")
        config = _write_config(
            tmp_path,
            "ssh-config",
            HostName="127.0.0.1",
            Port=str(port),
            User="git",
            IdentityFile=str(key),
            UserKnownHostsFile=str(known_hosts),
            IdentitiesOnly="yes",
        )
        from finecode_hub.gitsafe import credentials as _credentials

        credential = _credentials.SshConfigFile(
            prefix=f"git@127.0.0.1:{served.parent}/", path=config
        )
        url = urls.parse_remote_url(f"git@127.0.0.1:{served}")
        _ = await hub.init_bare(PurePosixPath("r-stall"))
        before = set(os.listdir(root)) if root.exists() else set()
        with pytest.raises(runner.GitRunError) as exc_info:
            await hub.fetch(
                PurePosixPath("r-stall"),
                url,
                [b"+refs/heads/main:refs/heads/main"],
                prune=False,
                credentials=[credential],
                forbidden_roots=(),
                bounds=NetworkBounds(stall_s=2.0, total_s=None),
            )
        assert exc_info.value.cause == runner.GitFailureCause.STALLED
        _no_processes(str(served))
        _no_temporaries(root, before)

    key, public = _key_pair(tmp_path, "overlong-key")
    async with _dribbling_server(served, authorized=[public], delay=2.0) as (
        slow_port,
        host_public,
    ):
        known_hosts = tmp_path / "known_hosts"
        _ = known_hosts.write_text(
            f"[127.0.0.1]:{slow_port} {host_public}\n", encoding="utf-8"
        )
        config = _write_config(
            tmp_path,
            "ssh-config",
            HostName="127.0.0.1",
            Port=str(slow_port),
            User="git",
            IdentityFile=str(key),
            UserKnownHostsFile=str(known_hosts),
            IdentitiesOnly="yes",
        )
        from finecode_hub.gitsafe import credentials as _credentials

        credential = _credentials.SshConfigFile(
            prefix=f"git@127.0.0.1:{served.parent}/", path=config
        )
        url = urls.parse_remote_url(f"git@127.0.0.1:{served}")
        _ = await hub.init_bare(PurePosixPath("r-slow"))
        before = set(os.listdir(root)) if root.exists() else set()
        with pytest.raises(runner.GitRunError) as overlong_info:
            await hub.fetch(
                PurePosixPath("r-slow"),
                url,
                [b"+refs/heads/main:refs/heads/main"],
                prune=False,
                credentials=[credential],
                forbidden_roots=[],
                bounds=NetworkBounds(stall_s=30.0, total_s=3.0),
            )
        assert overlong_info.value.cause == runner.GitFailureCause.TIMED_OUT
        _no_processes(str(served))
        _no_temporaries(root, before)


async def test_cancellation_kills_the_group(tmp_path: Path) -> None:
    """Cancelling a fetch raises CancelledError and cleans up.

    Cancellation is never turned into a run failure, and the group and
    temporaries are still removed.
    """
    _errors, limits, repository, runner, urls = _load()
    origin = _origin(tmp_path / "origin")
    served = tmp_path / "served.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(served))
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    wrapper = _wrapper(tmp_path, "bin", str(log))
    hub, _limits, _repository = _hub(tmp_path, wrapper)
    _ = _limits
    key, _public = _key_pair(tmp_path, "cancel-key")
    root = tmp_path / "repos"
    async with _holding_server() as port:
        known_hosts = tmp_path / "known_hosts_cancel"
        _ = known_hosts.write_text("", encoding="utf-8")
        config = _write_config(
            tmp_path,
            "ssh-config-cancel",
            HostName="127.0.0.1",
            Port=str(port),
            User="git",
            IdentityFile=str(key),
            UserKnownHostsFile=str(known_hosts),
            IdentitiesOnly="yes",
        )
        from finecode_hub.gitsafe import credentials as _credentials

        credential = _credentials.SshConfigFile(
            prefix=f"git@127.0.0.1:{served.parent}/", path=config
        )
        url = urls.parse_remote_url(f"git@127.0.0.1:{served}")
        _ = await hub.init_bare(PurePosixPath("r-cancel"))
        before = set(os.listdir(root)) if root.exists() else set()
        task = asyncio.ensure_future(
            hub.fetch(
                PurePosixPath("r-cancel"),
                url,
                [b"+refs/heads/main:refs/heads/main"],
                prune=False,
                credentials=[credential],
                forbidden_roots=[],
            )
        )
        deadline = time.monotonic() + 30.0
        while True:
            found = any(
                str(served) in part
                for proc in psutil.process_iter(["cmdline"])
                if proc.info["cmdline"]
                for part in proc.info["cmdline"]
            )
            if found:
                break
            assert time.monotonic() < deadline, "fetch never started"
            await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        _no_processes(str(served))
        _no_temporaries(root, before)


async def test_repository_outside_root_raises(tmp_path: Path) -> None:
    """A repository outside the root raises before any process starts.

    Nothing is spawned, so the wrapper log stays empty.
    """
    _errors, limits, repository, runner, urls = _load()
    origin = _origin(tmp_path / "origin")
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    wrapper = _wrapper(tmp_path, "bin", str(log))
    hub, _limits, _repository = _hub(tmp_path, wrapper)
    _ = _limits, _repository, origin
    url = urls.parse_remote_url("https://github.com/org/repo.git")
    with pytest.raises(ValueError):
        await hub.fetch(
            PurePosixPath("../escape"),
            url,
            [b"+refs/heads/main:refs/heads/main"],
            prune=False,
            credentials=[],
            forbidden_roots=[],
        )
    assert log.read_text(encoding="utf-8") == ""


async def test_pack_objects_is_self_contained_or_none(tmp_path: Path) -> None:
    """Packing produces a self-contained pack, or nothing at all.

    The pack verifies with git's own index check, excluded ids the
    repository lacks are ignored, and an empty selection packs nothing.
    """
    _errors, limits, repository, runner, urls = _load()
    origin = _origin(tmp_path / "origin")
    from finecode_hub.gitsafe.objects import ObjectId

    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    wrapper = _wrapper(tmp_path, "bin", str(log))
    hub, _limits, _repository = _hub(tmp_path, wrapper)
    _ = _limits, _repository, urls
    repo_path = await hub.init_bare(PurePosixPath("pack"))
    head = _git(origin, "rev-parse", "HEAD").decode().strip()
    parent = _git(origin, "rev-parse", "HEAD~1").decode().strip()
    from finecode_hub.gitsafe import transfer as _transfer  # noqa: PLC0415

    with repository.open_bare(
        origin / ".git", limits=limits.Limits(), budget=limits.Budget(60.0)
    ) as source:
        with repository.open_bare(
            repo_path, limits=limits.Limits(), budget=limits.Budget(60.0)
        ) as destination:
            _ = _transfer.copy_reachable(
                source,
                destination.git_dir,
                [ObjectId(bytes.fromhex(head))],
                budget=limits.Budget(60.0),
            )
    packed = await hub.pack_objects(
        PurePosixPath("pack"),
        include=[ObjectId(bytes.fromhex(head))],
        exclude=[
            ObjectId(bytes.fromhex(parent)),
            ObjectId(bytes.fromhex("ab" + "0" * 38)),
        ],
        into=tmp_path / "out.pack",
    )
    assert packed is not None
    assert packed.pack == tmp_path / "out.pack"
    _ = _git(tmp_path, "index-pack", "--verify", str(packed.pack))
    unpacked = tmp_path / "unpacked.git"
    _ = _git(tmp_path, "init", "-q", "--bare", str(unpacked))
    _ = shutil.copy(packed.pack, unpacked / "objects" / "pack" / "pack-test.pack")
    _ = shutil.copy(packed.index, unpacked / "objects" / "pack" / "pack-test.idx")
    assert _git(unpacked, "cat-file", "-t", head).decode().strip() == "commit"
    missing = subprocess.run(
        ["git", "cat-file", "-e", parent],
        cwd=unpacked,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
        },
        capture_output=True,
        check=False,
        timeout=120,
    )
    assert missing.returncode != 0
    assert (
        await hub.pack_objects(
            PurePosixPath("pack"), include=[], exclude=[], into=tmp_path / "empty.pack"
        )
        is None
    )
