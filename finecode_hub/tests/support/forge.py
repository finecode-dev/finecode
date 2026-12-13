"""Shared git forge fixtures: local ssh/https servers over loopback.

Moved here from ``tests/gitsafe/test_runner_ssh.py`` and
``tests/gitsafe/test_runner_https.py`` so product tests reuse the same
forges. The servers serve an arbitrary repository path: several product
repositories can live on one server. Everything here belongs to the
``testing`` dependency group (``asyncssh==2.*`` plus the standard
library); no product module imports this file.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import shlex
import shutil
import ssl
import subprocess
import threading
from collections.abc import AsyncIterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any


def git(repo: Path, *args: str | bytes) -> bytes:
    """Run the host git in ``repo`` with user config switched off."""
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


def init_repo(path: Path) -> Path:
    """Create a git repository with ``main`` as its unborn head."""
    _ = path.mkdir(parents=True, exist_ok=True)
    _ = git(path, "init", "-q")
    _ = git(path, "config", "user.name", "Test")
    _ = git(path, "config", "user.email", "test@example.com")
    _ = git(path, "config", "commit.gpgsign", "false")
    _ = git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    return path


def origin(path: Path) -> Path:
    """Create a two-commit repository fixture."""
    repo = init_repo(path)
    _ = (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _ = git(repo, "add", "-A")
    _ = git(repo, "commit", "-q", "-m", "first")
    _ = (repo / "a.txt").write_text("a\nsecond\n", encoding="utf-8")
    _ = git(repo, "commit", "-qam", "second")
    return repo


def key_pair(
    directory: Path, name: str, passphrase: bytes | None = None
) -> tuple[Path, str]:
    """Generate an ed25519 client key; returns its path and public text."""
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
    if passphrase is not None:
        completed = subprocess.run(
            [
                "ssh-keygen",
                "-p",
                "-N",
                passphrase.decode("ascii"),
                "-f",
                str(private_path),
            ],
            capture_output=True,
            check=False,
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr.decode("utf-8")
    public = (
        private.public_key()
        .public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
        )
        .decode("ascii")
    )
    return private_path, public


def write_config(directory: Path, name: str, **entries: str) -> Path:
    """Write an ssh config with one ``Host 127.0.0.1`` stanza."""
    path = directory / name
    lines = ["Host 127.0.0.1"]
    lines.extend(f"    {key} {value}" for key, value in entries.items())
    _ = path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def tls_pair(directory: Path) -> tuple[Path, Path]:
    """Create a self-signed key/cert pair for 127.0.0.1."""
    openssl = shutil.which("openssl")
    assert openssl is not None, "openssl is required for the https tests"
    _ = directory.mkdir(parents=True, exist_ok=True)
    key = directory / "key.pem"
    cert = directory / "cert.pem"
    completed = subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "2",
            "-nodes",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        capture_output=True,
        check=False,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8")
    return key, cert


def git_wrapper(tmp_path: Path, name: str, log: str, cert: Path | None = None) -> Path:
    """Build a ``git`` wrapper that logs its arguments, then execs git."""
    real = shutil.which("git")
    assert real is not None
    directory = tmp_path / name
    _ = directory.mkdir()
    script = directory / "git"
    if cert is None:
        extra = ""
    else:
        extra = f" -c http.sslCAInfo={cert}"
    _ = script.write_text(
        f'#!/bin/sh\necho "$@" >> {log}\nexec {real}{extra} "$@"\n',
        encoding="utf-8",
    )
    _ = script.chmod(0o755)
    return directory


def write_helper(tmp_path: Path, name: str, body: str) -> Path:
    """Write an executable credential-helper script."""
    script = tmp_path / name
    _ = script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    _ = script.chmod(0o755)
    return script


@contextlib.asynccontextmanager
async def ssh_server(
    root: Path, *, authorized: list[str]
) -> AsyncIterator[tuple[int, str]]:
    """Serve ``git-upload-pack`` for any repository path below ``root``."""
    import asyncssh

    class _UploadPackSession(asyncssh.SSHServerSession):
        """Serves one git-upload-pack invocation from a fixture repository."""

        def __init__(self, root: Path) -> None:
            self._root = root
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


serve_ssh_repository = ssh_server


class _GitHTTPHandler(BaseHTTPRequestHandler):
    server_version = "TestGitHTTP/1.0"
    root: Path = Path("/")
    good: tuple[str, str] | None = None
    public: bool = False

    def log_message(self, _format: str, *_args: Any) -> None:
        return

    def _authorized(self) -> bool:
        if self.public:
            return True
        header = self.headers.get("Authorization")
        if header is None or not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8")
        except Exception:
            return False
        if self.good is None:
            return False
        return decoded == f"{self.good[0]}:{self.good[1]}"

    def _deny(self, challenge: bool) -> None:
        if challenge:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="test"')
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            body = b"forbidden\n"
            self.send_response(403)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    @classmethod
    def _resolve(cls, name: str) -> Path | None:
        """Resolve a ``/<repo>.git`` URL path below the served root."""
        candidate = os.path.realpath(os.path.join(os.fspath(cls.root), name))
        root = os.path.realpath(cls.root)
        if candidate != root and not candidate.startswith(root + os.sep):
            return None
        if not os.path.isdir(candidate):
            return None
        return Path(candidate)

    def do_GET(self) -> None:
        if "/info/refs" not in self.path:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        name = self.path[1:].partition("/info/refs")[0]
        repo = type(self)._resolve(name)
        if repo is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if not self._authorized():
            self._deny(challenge=True)
            return
        completed = subprocess.run(
            ["git", "upload-pack", "--stateless-rpc", "--advertise-refs", str(repo)],
            capture_output=True,
            check=False,
            timeout=120,
        )
        body = b"001e# service=git-upload-pack\n0000" + completed.stdout
        self.send_response(200)
        self.send_header("Content-Type", "application/x-git-upload-pack-advertisement")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if not self.path.endswith("/git-upload-pack"):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        name = self.path[1:].partition("/git-upload-pack")[0]
        repo = type(self)._resolve(name)
        if repo is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if not self._authorized():
            self._deny(challenge=self.headers.get("Authorization") is None)
            return
        length = int(self.headers.get("Content-Length", "0"))
        incoming = self.rfile.read(length)
        completed = subprocess.run(
            ["git", "upload-pack", "--stateless-rpc", str(repo)],
            input=incoming,
            capture_output=True,
            check=False,
            timeout=120,
        )
        self.send_response(200)
        self.send_header("Content-Type", "application/x-git-upload-pack-result")
        self.send_header("Content-Length", str(len(completed.stdout)))
        self.end_headers()
        self.wfile.write(completed.stdout)


@contextlib.asynccontextmanager
async def https_server(
    root: Path,
    tmp_path: Path,
    *,
    public: bool,
    good: tuple[str, str] | None,
) -> AsyncIterator[tuple[str, Path]]:
    """Serve every repository below ``root`` over TLS; yields base URL, cert."""
    _key, cert = tls_pair(tmp_path)
    handler = type(
        "BoundHandler",
        (_GitHTTPHandler,),
        {"root": root, "good": good, "public": public},
    )
    server = HTTPServer(("127.0.0.1", 0), handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(_key))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.socket.getsockname()[1]
        yield f"https://127.0.0.1:{port}", cert
    finally:
        server.shutdown()
        thread.join(timeout=30)
        server.server_close()


serve_https_repository = https_server


@contextlib.asynccontextmanager
async def serve_repository(
    transport: str,
    root: Path,
    tmp_path: Path,
    *,
    public: bool = True,
    good: tuple[str, str] | None = None,
    authorized: list[str] | None = None,
) -> AsyncIterator[tuple[str, Path | str | None]]:
    """Serve ``root`` over ``transport`` (``"ssh"`` or ``"https"``).

    The ssh entry yields ``(port, host_public_key)``; the https entry
    yields ``(base_url, cert)``. One server holds several repositories:
    append the repository's path below ``root`` to the base.
    """
    if transport == "ssh":
        async with ssh_server(root, authorized=authorized or []) as (port, host):
            yield str(port), host
    elif transport == "https":
        async with https_server(root, tmp_path, public=public, good=good) as (
            base,
            cert,
        ):
            yield base, cert
    else:
        raise ValueError(f"unknown transport: {transport}")
