"""Credential references: which credential serves a URL, and whether it may.

References match by longest boundary prefix; a kind that does not fit the
URL form is refused rather than skipped. Recorded files, sockets and
helper paths are refused when missing, mistyped, symlinked or forbidden.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .urls import RemoteUrl, UrlForm


@dataclass(frozen=True)
class SshKeyFile:
    prefix: str
    path: Path


@dataclass(frozen=True)
class SshConfigFile:
    prefix: str
    path: Path


@dataclass(frozen=True)
class SshAgentSocket:
    prefix: str
    path: Path


@dataclass(frozen=True)
class CredentialHelper:
    prefix: str
    helper: str


@dataclass(frozen=True)
class RegistryTokenFile:
    registry: str
    path: Path


GitCredential = SshKeyFile | SshConfigFile | SshAgentSocket | CredentialHelper


class CredentialRefused(Exception):
    """A credential that cannot be recorded or used."""

    def __init__(self, path: Path | None, detail: str = "") -> None:
        super().__init__(f"refused credential {path}: {detail}")
        self.path = path
        self.detail = detail


_FITTING: dict[UrlForm, tuple[type, ...]] = {
    UrlForm.HTTPS: (CredentialHelper,),
    UrlForm.SSH: (SshKeyFile, SshAgentSocket, SshConfigFile),
    UrlForm.SCP: (SshKeyFile, SshAgentSocket, SshConfigFile),
}

_PRIORITY: dict[type, int] = {
    SshKeyFile: 0,
    SshAgentSocket: 1,
    SshConfigFile: 2,
    CredentialHelper: 3,
}


def _matches(text: str, prefix: str) -> bool:
    """Whether a prefix matches at a boundary: whole, / or :, or before /."""
    return text == prefix or (
        text.startswith(prefix)
        and (prefix.endswith(("/", ":")) or text[len(prefix) :].startswith("/"))
    )


def select_credential(
    url: RemoteUrl, credentials: Sequence[GitCredential]
) -> GitCredential | None:
    """Select the longest boundary-matching credential for a URL."""
    fitting = _FITTING[url.form]
    best: list[GitCredential] = []
    for credential in credentials:
        if not _matches(url.text, credential.prefix):
            continue
        if best and len(credential.prefix) < len(best[0].prefix):
            continue
        if best and len(credential.prefix) > len(best[0].prefix):
            best = []
        best.append(credential)
    fitting_best = [item for item in best if isinstance(item, fitting)]
    if fitting_best:
        fitting_best.sort(key=lambda item: _PRIORITY[type(item)])
        return fitting_best[0]
    if best:
        credential_path = getattr(best[0], "path", None)
        raise CredentialRefused(
            credential_path,
            f"{type(best[0]).__name__} does not fit {url.form.value} urls",
        )
    return None


def _walk_lstat(path: Path) -> os.stat_result:
    """lstat every component; symlinks anywhere refuse the credential."""
    absolute = Path(os.path.abspath(path))
    try:
        entry = os.lstat(absolute.anchor)
    except OSError as exc:
        raise CredentialRefused(path, f"unreadable file: {exc}") from exc
    current = Path(absolute.anchor)
    for part in absolute.relative_to(absolute.anchor).parts:
        current = current / part
        try:
            entry = os.lstat(current)
        except FileNotFoundError as exc:
            raise CredentialRefused(path, f"missing file: {exc}") from exc
        except OSError as exc:
            raise CredentialRefused(path, f"unreadable file: {exc}") from exc
        if stat.S_ISLNK(entry.st_mode):
            raise CredentialRefused(path, "symlink in credential path")
    return entry


def _check_inside(path: Path, forbidden: Sequence[Path]) -> None:
    want = os.path.realpath(path)
    for root in forbidden:
        real = os.path.realpath(root)
        if want == real or want.startswith(real + os.sep):
            raise CredentialRefused(path, f"credential under forbidden root {root}")


def _check_file(path: Path, forbidden: Sequence[Path], socket_ok: bool = False) -> None:
    entry = _walk_lstat(path)
    _check_inside(path, forbidden)
    is_regular = stat.S_ISREG(entry.st_mode)
    is_socket = stat.S_ISSOCK(entry.st_mode)
    if socket_ok and not is_socket:
        raise CredentialRefused(path, "not a socket")
    if not socket_ok and not is_regular:
        raise CredentialRefused(path, "not a regular file")
    if not os.access(path, os.R_OK):
        raise CredentialRefused(path, "unreadable file")


def check_credential(
    credential: GitCredential | RegistryTokenFile, *, forbidden_roots: Sequence[Path]
) -> None:
    """Refuse a credential reference that must never reach a process."""
    if isinstance(credential, CredentialHelper):
        if credential.helper.startswith("/"):
            first = credential.helper.split()[0]
            _check_file(Path(first), forbidden_roots)
        return
    if isinstance(credential, SshAgentSocket):
        _check_file(credential.path, forbidden_roots, socket_ok=True)
        return
    _check_file(credential.path, forbidden_roots)
