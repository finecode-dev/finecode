"""The URL rule: only https, ssh and scp-like remote URLs are accepted.

Every other scheme or helper form, local path, whitespace, empty host,
leading dash or embedded password is refused here, where the URL enters,
so no process ever starts and no store ever records an unchecked URL.
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass
from urllib.parse import urlsplit


class UrlForm(enum.StrEnum):
    HTTPS = "https"
    SSH = "ssh"
    SCP = "scp"


@dataclass(frozen=True)
class RemoteUrl:
    text: str
    form: UrlForm
    host: str
    user: str | None
    port: int | None


class UrlRefused(Exception):
    """A URL the rule does not accept."""

    def __init__(self, url: str, detail: str = "") -> None:
        super().__init__(f"refused url {url!r}: {detail}")
        self.url = url
        self.detail = detail


_SCP_PATTERN = re.compile(
    r"^(?P<user>[^@:/\s]+)@(?P<host>\[[^\]]+\]|[^@:/\s]+):(?P<path>.*)$",
    re.DOTALL,
)


def _refuse(url: str, detail: str) -> UrlRefused:
    return UrlRefused(url, detail)


def _check_name(value: str, url: str, what: str) -> str:
    if not value or value.startswith("-"):
        raise _refuse(url, f"invalid {what}")
    return value


def _parse_network_url(text: str, form: UrlForm) -> RemoteUrl:
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        raise _refuse(text, f"malformed url: {exc}") from exc
    if parts.password is not None:
        raise _refuse(text, "url carries a password")
    host = parts.hostname or ""
    if not host or host.startswith("-"):
        raise _refuse(text, "invalid host")
    user = parts.username
    if user is not None and user.startswith("-"):
        raise _refuse(text, "invalid user")
    try:
        port = parts.port
    except ValueError as exc:
        raise _refuse(text, f"invalid port: {exc}") from exc
    if port is not None and not 1 <= port <= 65535:
        raise _refuse(text, "invalid port")
    return RemoteUrl(text=text, form=form, host=host, user=user, port=port)


def _parse_scp_url(text: str) -> RemoteUrl:
    match = _SCP_PATTERN.match(text)
    if match is None:
        raise _refuse(text, "not a remote url")
    if ":" in match.group("user"):
        raise _refuse(text, "url carries a password")
    user = _check_name(match.group("user"), text, "user")
    raw_host = match.group("host")
    host = raw_host[1:-1] if raw_host.startswith("[") else raw_host
    host = _check_name(host, text, "host")
    path = match.group("path")
    if not path:
        raise _refuse(text, "missing path")
    return RemoteUrl(text=text, form=UrlForm.SCP, host=host, user=user, port=None)


def parse_remote_url(text: str) -> RemoteUrl:
    """Parse a remote URL; the only URL check."""
    if not text or any(
        char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in text
    ):
        raise _refuse(text, "url contains whitespace or control characters")
    if "://" in text:
        scheme = text.partition("://")[0].lower()
        if scheme == "https":
            return _parse_network_url(text, UrlForm.HTTPS)
        if scheme == "ssh":
            return _parse_network_url(text, UrlForm.SSH)
        raise _refuse(text, f"unsupported scheme {scheme!r}")
    return _parse_scp_url(text)
