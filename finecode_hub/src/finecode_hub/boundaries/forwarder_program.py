"""Stdlib-only TCP forwarder run inside the forwarder container."""

from __future__ import annotations

import contextlib
import socket
import sys
import threading
from pathlib import Path
from typing import Final


def _source_text() -> str:
    try:
        return Path(__file__).read_text(encoding="utf-8")
    except NameError:
        return ""


FORWARDER_SOURCE: Final[str] = _source_text()


def _parse_route(route: str) -> tuple[int, str, int]:
    listen_text, sep, upstream = route.partition("=")
    host, sep2, port_text = upstream.partition(":")
    if not sep or not sep2 or not listen_text or not host:
        raise ValueError(route)
    try:
        listen_port = int(listen_text)
        upstream_port = int(port_text)
    except ValueError:
        raise ValueError(route) from None
    if not (0 < listen_port < 65536 and 0 < upstream_port < 65536):
        raise ValueError(route)
    return listen_port, host, upstream_port


def _pipe(source: socket.socket, destination: socket.socket) -> None:
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            destination.sendall(data)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            destination.shutdown(socket.SHUT_WR)


def _handle(client: socket.socket, host: str, port: int) -> None:
    try:
        upstream = socket.create_connection((host, port), timeout=10)
    except OSError:
        client.close()
        return
    thread = threading.Thread(target=_pipe, args=(client, upstream), daemon=True)
    thread.start()
    _pipe(upstream, client)
    thread.join(timeout=10)
    client.close()
    upstream.close()


def _serve(family: int, address: tuple[object, ...], host: str, port: int) -> None:
    listener = socket.socket(family, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind(address)
        listener.listen(128)
    except OSError:
        listener.close()
        return
    while True:
        try:
            client, _addr = listener.accept()
        except OSError:
            return
        threading.Thread(target=_handle, args=(client, host, port), daemon=True).start()


def main(argv: list[str]) -> int:
    routes: list[tuple[int, str, int]] = []
    for route in argv:
        try:
            routes.append(_parse_route(route))
        except ValueError:
            _ = sys.stderr.write(f"malformed route: {route}\n")
            return 2
    if not routes:
        _ = sys.stderr.write("malformed route: \n")
        return 2
    threads: list[threading.Thread] = []
    for listen_port, host, port in routes:
        for family, address in (
            (socket.AF_INET, ("0.0.0.0", listen_port)),
            (socket.AF_INET6, ("::", listen_port)),
        ):
            thread = threading.Thread(
                target=_serve, args=(family, address, host, port), daemon=True
            )
            thread.start()
            threads.append(thread)
    for thread in threads:
        thread.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
