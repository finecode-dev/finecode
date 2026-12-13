"""Hostile fixtures execute nothing through the library.

A clone and a store planted with every marker vector (fsmonitor, hooks,
clean/smudge/process filters, textconv, sshCommand, insteadOf to ext::,
an ext:: remote, includes, askPass, credential helper) go through fetch,
store write, copy and the removal check without writing a marker, and no
git process the library starts names the clone or the store. A control
``git status`` on the same clone does write a marker, proving the
fixture was live.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import shutil
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any


def _load() -> tuple[ModuleType, ...]:
    from finecode_hub.gitsafe import credentials as _credentials
    from finecode_hub.gitsafe import (
        limits as _limits,
    )
    from finecode_hub.gitsafe import (
        removal as _removal,
    )
    from finecode_hub.gitsafe import (
        repository as _repository,
    )
    from finecode_hub.gitsafe import (
        runner as _runner,
    )
    from finecode_hub.gitsafe import (
        transfer as _transfer,
    )
    from finecode_hub.gitsafe import (
        urls as _urls,
    )
    from finecode_hub.gitsafe import (
        writer as _writer,
    )

    return (
        _credentials,
        _limits,
        _removal,
        _repository,
        _runner,
        _transfer,
        _urls,
        _writer,
    )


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


def _wrapper(tmp_path: Path, name: str, log: str) -> Path:
    real = shutil.which("git")
    assert real is not None
    directory = tmp_path / name
    _ = directory.mkdir()
    script = directory / "git"
    _ = script.write_text(
        "#!/bin/sh\n"
        f'echo "CWD:$PWD" >> {log}\n'
        f'echo "ARGS:$@" >> {log}\n'
        f'echo "GIT_DIR:${{GIT_DIR-unset}}" >> {log}\n'
        f'echo "GIT_WORK_TREE:${{GIT_WORK_TREE-unset}}" >> {log}\n'
        f'exec {real} "$@"\n',
        encoding="utf-8",
    )
    _ = script.chmod(0o755)
    return directory


def _marker_script(directory: Path, marker: Path) -> Path:
    script = directory / "marker.sh"
    _ = script.write_text(
        f'#!/bin/sh\necho fired >> "{marker}"\nexit 0\n', encoding="utf-8"
    )
    _ = script.chmod(0o755)
    return script


def _plant_hostile_clone(clone: Path, marker: Path, helper: Path) -> None:
    _ = _git(clone, "config", "core.fsmonitor", str(helper))
    _ = _git(clone, "config", "core.sshCommand", f"{helper} ssh")
    _ = _git(clone, "config", "core.askPass", str(helper))
    _ = _git(clone, "config", "credential.helper", f"!{helper} credential")
    _ = _git(clone, "config", "filter.hostile.clean", str(helper))
    _ = _git(clone, "config", "filter.hostile.smudge", str(helper))
    _ = _git(clone, "config", "filter.hostile.process", str(helper))
    _ = _git(clone, "config", "diff.hostile.textconv", str(helper))
    _ = _git(clone, "config", "url.ext::marker.insteadOf", "https://")
    _ = _git(clone, "config", "protocol.ext.allow", "always")
    _ = _git(clone, "remote", "add", "evil", f"ext::sh -c '{helper}'")
    for hook in ("post-checkout", "post-merge", "pre-commit", "fsmonitor-watchman"):
        path = clone / ".git" / "hooks" / hook
        _ = path.write_text(
            f'#!/bin/sh\necho hooked >> "{marker}"\nexit 0\n',
            encoding="utf-8",
        )
        _ = path.chmod(0o755)


def _plant_hostile_store(store: Path, marker: Path, helper: Path) -> None:
    """Plant vectors the store writer must never act on."""
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    for args in (
        ["config", "core.fsmonitor", str(helper)],
        ["config", "core.sshCommand", f"{helper} ssh"],
        ["config", "credential.helper", f"!{helper} credential"],
        ["config", "url.ext::marker.insteadOf", "https://"],
    ):
        completed = subprocess.run(
            ["git", *args],
            cwd=store,
            env=env,
            capture_output=True,
            check=False,
            timeout=120,
        )
        assert completed.returncode == 0, (args, completed.stderr.decode("utf-8"))
    extra = store / "extra-config"
    _ = extra.write_text(f"[core]\n\tfsmonitor = {helper}\n", encoding="utf-8")
    completed = subprocess.run(
        ["git", "config", "include.path", str(extra)],
        cwd=store,
        env=env,
        capture_output=True,
        check=False,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8")
    _ = (store / "hooks").mkdir(parents=True, exist_ok=True)
    for hook in ("post-checkout", "pre-push", "update"):
        path = store / "hooks" / hook
        _ = path.write_text(
            f'#!/bin/sh\necho hooked >> "{marker}"\nexit 0\n',
            encoding="utf-8",
        )
        _ = path.chmod(0o755)


@contextlib.asynccontextmanager
async def _ssh_server(
    root: Path, *, authorized: list[str]
) -> AsyncIterator[tuple[int, str]]:
    import asyncssh

    class _UploadPackSession(asyncssh.SSHServerSession):
        def __init__(self, serve_root: Path) -> None:
            self._root = serve_root
            self._proc: Any = None

        def connection_made(self, chan: Any) -> None:
            self._chan = chan

        def exec_requested(self, command: str | bytes) -> bool:
            if isinstance(command, bytes):
                try:
                    command = command.decode("ascii")
                except UnicodeDecodeError:
                    return False
            try:
                parts = shlex.split(command)
            except ValueError:
                return False
            if len(parts) != 2 or parts[0] != "git-upload-pack":
                return False
            real = os.path.realpath(parts[1])
            want = os.path.realpath(self._root)
            if real != want and not real.startswith(want + os.sep):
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

    key_file = root / "host-key"
    if not key_file.exists():
        host_key = asyncssh.generate_private_key("ssh-ed25519")
        _ = key_file.write_bytes(host_key.export_private_key())
    else:
        host_key = asyncssh.read_private_key(str(key_file))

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
            return channel, _UploadPackSession(root)

    server = await asyncssh.create_server(
        _Handler, "127.0.0.1", 0, server_host_keys=[host_key]
    )
    port = server.sockets[0].getsockname()[1]
    try:
        yield port, host_key.export_public_key().decode().strip()
    finally:
        server.close()
        await server.wait_closed()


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


async def test_hostile_e2e_no_marker_and_no_clone_or_store_in_git_processes(
    tmp_path: Path,
) -> None:
    """A hostile clone and store execute nothing through the library.

    Every git process the library starts works in a Hub-owned repository
    and never names the clone or the store; the removal check reports a
    clean clone. The control status run writes a marker, proving the
    fixture was live.
    """
    (
        credentials,
        limits_mod,
        removal,
        repository,
        runner,
        transfer,
        urls,
        writer,
    ) = _load()
    from finecode_hub.gitsafe.limits import Budget

    marker = tmp_path / "marker"
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    wrapper = _wrapper(tmp_path, "bin", str(log))
    helper = _marker_script(tmp_path, marker)

    upstream = tmp_path / "upstream"
    _ = upstream.mkdir()
    _ = _git(upstream, "init", "-q")
    _ = _git(upstream, "config", "user.name", "Test")
    _ = _git(upstream, "config", "user.email", "test@example.com")
    _ = _git(upstream, "config", "commit.gpgsign", "false")
    _ = _git(upstream, "symbolic-ref", "HEAD", "refs/heads/main")
    _ = (upstream / "a.txt").write_text("a\n", encoding="utf-8")
    _ = (upstream / "data.bin").write_bytes(b"\x00\x01\x02")
    _ = (upstream / ".gitattributes").write_text(
        "*.bin filter=hostile\n*.txt diff=hostile\n", encoding="utf-8"
    )
    _ = _git(upstream, "add", "-A")
    _ = _git(upstream, "commit", "-qm", "first")

    clone = tmp_path / "clone"
    _ = _git(tmp_path, "clone", "-q", str(upstream), str(clone))
    _plant_hostile_clone(clone, marker, helper)

    served = tmp_path / "served.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(upstream), str(served))

    key, public = _key_pair(tmp_path, "client-key")
    root = tmp_path / "repos"
    home = tmp_path / "home"
    _ = home.mkdir()
    environment = {
        "PATH": os.pathsep.join([str(wrapper), "/usr/bin", "/bin"]),
        "LANG": "C.UTF-8",
    }
    hub = runner.HubGit(repositories_root=root, environment=environment, user_home=home)
    _ = log.write_text("", encoding="utf-8")

    config = tmp_path / "ssh-config"
    limits = limits_mod.Limits()
    async with _ssh_server(tmp_path, authorized=[public]) as (port, host_public):
        known_hosts = tmp_path / "known_hosts"
        _ = known_hosts.write_text(
            f"[127.0.0.1]:{port} {host_public}\n", encoding="utf-8"
        )
        _ = config.write_text(
            "Host 127.0.0.1\n"
            "    HostName 127.0.0.1\n"
            "    User git\n"
            f"    IdentityFile {key}\n"
            "    IdentitiesOnly yes\n"
            f"    Port {port}\n"
            f"    UserKnownHostsFile {known_hosts}\n",
            encoding="utf-8",
        )
        credential = credentials.SshConfigFile(
            prefix=f"git@127.0.0.1:{tmp_path}/", path=config
        )
        url = urls.parse_remote_url(f"git@127.0.0.1:{served}")
        hub_repo = await hub.init_bare(PurePosixPath("hub-repo"))
        await hub.fetch(
            PurePosixPath("hub-repo"),
            url,
            [b"+refs/heads/main:refs/heads/main"],
            prune=False,
            credentials=[credential],
            forbidden_roots=[],
        )
        budget = Budget(limits.repository_time_s)
        bare = repository.open_bare(hub_repo, limits=limits, budget=budget)
        from finecode_hub.gitsafe.refs import read_refs as _read_refs

        hub_refs = _read_refs(bare)
        tips = list(hub_refs.refs.values())
        assert tips, "fetch produced no refs"

        store = tmp_path / "store"
        store_writer = writer.StoreWriter.create(store, origin_url=url)
        _plant_hostile_store(store, marker, helper)
        into = tmp_path / "pack.pack"
        packed = await hub.pack_objects(
            PurePosixPath("hub-repo"), include=tips, exclude=[], into=into
        )
        assert packed is not None
        store_writer.install_pack(packed.pack, packed.index)
        for name, oid in hub_refs.refs.items():
            store_writer.update_ref(name, oid, expected=None)

        clone_budget = Budget(limits.repository_time_s)
        opened_clone = repository.open_clone(
            clone, store=store, limits=limits, budget=clone_budget
        )
        from finecode_hub.gitsafe.refs import read_refs as _clone_refs

        clone_refs = _clone_refs(opened_clone)
        head = clone_refs.head
        assert head is not None
        _ = transfer.copy_reachable(
            opened_clone, store, [head], budget=Budget(limits.repository_time_s)
        )

        request = removal.RemovalCheckRequest(
            source=clone,
            clones=(removal.CloneSpec(path=PurePosixPath("."), store=store),),
            personal_files={},
        )
        causes = removal.check_removal(request, limits=limits)
        assert causes == ()

    assert not marker.exists() or marker.read_bytes() == b""
    logged = log.read_text(encoding="utf-8")
    assert str(clone) not in logged
    assert str(store) not in logged

    control = await asyncio.to_thread(
        subprocess.run,
        ["git", "status", "--porcelain"],
        cwd=clone,
        capture_output=True,
        check=False,
        timeout=120,
    )
    _ = control
    assert marker.exists() and marker.read_bytes() != b""
