"""Forwarder program behaviour over real loopback sockets."""

from __future__ import annotations

import contextlib
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from finecode_hub.boundaries.forwarder_program import FORWARDER_SOURCE


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def two_free_ports() -> tuple[int, int]:
    first = free_port()
    second = free_port()
    while second == first:
        second = free_port()
    return first, second


class EchoUpstream:
    def __init__(self, port: int) -> None:
        self.port = port
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._listener: socket.socket | None = None

    def start(self) -> None:
        listener = socket.socket()
        listener.settimeout(0.2)
        listener.bind(("127.0.0.1", self.port))
        listener.listen(16)
        self._listener = listener
        self._thread.start()

    def _serve(self) -> None:
        listener = self._listener
        assert listener is not None
        while not self._stop.is_set():
            try:
                conn, _addr = listener.accept()
            except TimeoutError:
                continue
            conn.settimeout(None)
            threading.Thread(target=self._echo, args=(conn,), daemon=True).start()

    @staticmethod
    def _echo(conn: socket.socket) -> None:
        with conn:
            while True:
                data = conn.recv(4096)
                if not data:
                    return
                conn.sendall(data)

    def close(self) -> None:
        self._stop.set()
        if self._listener is not None:
            self._listener.close()


def start_forwarder(route: str, *, via_source: bool = False) -> subprocess.Popen[str]:
    if via_source:
        argv = [sys.executable, "-c", FORWARDER_SOURCE, route]
    else:
        argv = [
            sys.executable,
            "-m",
            "finecode_hub.boundaries.forwarder_program",
            route,
        ]
    return subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )


def wait_listening(port: int, proc: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"forwarder exited early: {proc.returncode}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise AssertionError("forwarder did not start listening")


def roundtrip(port: int, payload: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        conn.settimeout(5)
        conn.sendall(payload)
        received = b""
        while len(received) < len(payload):
            chunk = conn.recv(4096)
            if not chunk:
                break
            received += chunk
        return received


@pytest.fixture
def procs() -> Iterator[list[subprocess.Popen[str]]]:
    started: list[subprocess.Popen[str]] = []
    yield started
    for proc in started:
        if proc.poll() is None:
            proc.kill()
            _ = proc.wait(timeout=5)


def test_bytes_pass_both_ways(procs: list[subprocess.Popen[str]]) -> None:
    """Bytes pass both ways so a workspace reaches its service unchanged."""
    upstream_port, listen = two_free_ports()
    upstream = EchoUpstream(upstream_port)
    upstream.start()
    try:
        proc = start_forwarder(f"{listen}=127.0.0.1:{upstream_port}")
        procs.append(proc)
        wait_listening(listen, proc)
        assert roundtrip(listen, b"hello-falkordb") == b"hello-falkordb"
    finally:
        upstream.close()


def test_upstream_that_starts_later_is_reached_without_restart(
    procs: list[subprocess.Popen[str]],
) -> None:
    """A forwarder started before its service reaches it once it runs."""
    upstream_port, listen = two_free_ports()
    proc = start_forwarder(f"{listen}=127.0.0.1:{upstream_port}")
    procs.append(proc)
    wait_listening(listen, proc)
    # First connection is closed while no upstream listens.
    with socket.create_connection(("127.0.0.1", listen), timeout=5) as conn:
        conn.settimeout(5)
        conn.sendall(b"early")
        with contextlib.suppress(OSError):
            assert conn.recv(4096) == b""  # a reset also proves closure
    upstream = EchoUpstream(upstream_port)
    upstream.start()
    try:
        deadline = time.monotonic() + 10
        result = b""
        while time.monotonic() < deadline and result != b"later":
            try:
                result = roundtrip(listen, b"later")
            except OSError:
                result = b""
            if result != b"later":
                time.sleep(0.05)
        assert result == b"later"
        assert proc.poll() is None
    finally:
        upstream.close()


def test_malformed_route_exits_naming_it(tmp_path: Path) -> None:
    """A malformed route fails loudly at start rather than silently."""
    result = subprocess.run(
        [sys.executable, "-m", "finecode_hub.boundaries.forwarder_program", "abc"],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
        cwd=str(tmp_path),
    )
    assert result.returncode != 0
    assert "abc" in result.stderr


def test_source_text_runs_through_python_c(procs: list[subprocess.Popen[str]]) -> None:
    """The source text embedded in a template runs standalone."""
    upstream_port, listen = two_free_ports()
    upstream = EchoUpstream(upstream_port)
    upstream.start()
    try:
        proc = start_forwarder(f"{listen}=127.0.0.1:{upstream_port}", via_source=True)
        procs.append(proc)
        wait_listening(listen, proc)
        assert roundtrip(listen, b"via-python-c") == b"via-python-c"
    finally:
        upstream.close()


def test_absent_upstream_on_one_route_leaves_the_other_forwarding(
    procs: list[subprocess.Popen[str]],
) -> None:
    """One absent upstream does not stop the other route forwarding."""
    ports: set[int] = set()
    while len(ports) < 4:
        ports.add(free_port())
    falkor_up, falkor_listen, otel_up, otel_listen = sorted(ports)
    falkor = EchoUpstream(falkor_up)
    falkor.start()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "finecode_hub.boundaries.forwarder_program",
            f"{falkor_listen}=127.0.0.1:{falkor_up}",
            f"{otel_listen}=127.0.0.1:{otel_up}",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    procs.append(proc)
    otel = EchoUpstream(otel_up)
    try:
        wait_listening(falkor_listen, proc)
        wait_listening(otel_listen, proc)
        assert roundtrip(falkor_listen, b"falkor-bytes") == b"falkor-bytes"
        otel.start()
        deadline = time.monotonic() + 10
        result = b""
        while time.monotonic() < deadline and result != b"otel-bytes":
            try:
                result = roundtrip(otel_listen, b"otel-bytes")
            except OSError:
                result = b""
            if result != b"otel-bytes":
                time.sleep(0.05)
        assert result == b"otel-bytes"
        assert proc.poll() is None
    finally:
        falkor.close()
        otel.close()
