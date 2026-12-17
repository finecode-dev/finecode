"""Credential references: parsing, checking and proposing.

A reference names where a credential is by URL prefix, never the secret.
``parse_refs`` validates the JSON form, ``check_all`` validates the files
it names with Part 2's ``check_credential``, and ``propose_refs`` offers
references from the host user's own ssh files only, never the environment.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Sequence
from pathlib import Path

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.credentials import (
    CredentialHelper,
    GitCredential,
    SshAgentSocket,
    SshConfigFile,
    SshKeyFile,
    check_credential,
)
from finecode_hub.gitsafe.credentials import CredentialRefused as _CredentialRefused
from finecode_hub.gitsafe.urls import RemoteUrl, UrlForm, parse_remote_url
from finecode_hub.gitsafe.urls import UrlRefused as _UrlRefused
from finecode_hub.products.records import (
    CredentialRef,
    CredentialRefJson,
    CredentialRefKind,
)

_FITTING: dict[UrlForm, frozenset[CredentialRefKind]] = {
    UrlForm.HTTPS: frozenset({CredentialRefKind.CREDENTIAL_HELPER}),
    UrlForm.SSH: frozenset(
        {
            CredentialRefKind.SSH_KEY,
            CredentialRefKind.SSH_AGENT_SOCKET,
            CredentialRefKind.SSH_CONFIG,
        }
    ),
    UrlForm.SCP: frozenset(
        {
            CredentialRefKind.SSH_KEY,
            CredentialRefKind.SSH_AGENT_SOCKET,
            CredentialRefKind.SSH_CONFIG,
        }
    ),
}


def _refused_prefix(prefix: str, message: str) -> HubRefusal:
    return HubRefusal(ReasonName.CREDENTIAL_REFUSED, message, url=prefix)


def parse_refs(raw: object) -> tuple[CredentialRef, ...]:
    """Parse credential references; refuse a bad prefix naming it."""
    if not isinstance(raw, (list, tuple)):
        raise HubRefusal(
            ReasonName.CREDENTIAL_REFUSED,
            "Credentials are not a list",
            url="",
        )
    refs: list[CredentialRef] = []
    for item in raw:
        if not isinstance(item, dict):
            raise HubRefusal(
                ReasonName.CREDENTIAL_REFUSED, "Credential is not a table", url=""
            )
        kind_value = item.get("kind")
        prefix = item.get("prefix")
        value = item.get("value")
        if not isinstance(prefix, str) or prefix == "":
            raise HubRefusal(
                ReasonName.CREDENTIAL_REFUSED,
                "Credential names no prefix",
                url="" if not isinstance(prefix, str) else prefix,
            )
        if not isinstance(value, str) or value == "":
            raise _refused_prefix(prefix, "Credential names no value")
        try:
            kind = CredentialRefKind(kind_value)
        except ValueError as exc:
            raise _refused_prefix(
                prefix, f"Credential kind is unknown: {kind_value!r}"
            ) from exc
        try:
            url = parse_remote_url(prefix)
        except _UrlRefused as exc:
            raise _refused_prefix(
                prefix, f"Credential prefix is not a URL: {exc.detail}"
            ) from exc
        if kind not in _FITTING[url.form]:
            raise _refused_prefix(
                prefix,
                f"Credential kind {kind.value} does not fit {url.form.value} urls",
            )
        refs.append(CredentialRef(kind=kind, prefix=prefix, value=value))
    return tuple(refs)


def to_git_credential(ref: CredentialRef) -> GitCredential:
    """The Part 2 credential one reference names."""
    if ref.kind == CredentialRefKind.SSH_KEY:
        return SshKeyFile(prefix=ref.prefix, path=Path(ref.value))
    if ref.kind == CredentialRefKind.SSH_CONFIG:
        return SshConfigFile(prefix=ref.prefix, path=Path(ref.value))
    if ref.kind == CredentialRefKind.SSH_AGENT_SOCKET:
        return SshAgentSocket(prefix=ref.prefix, path=Path(ref.value))
    return CredentialHelper(prefix=ref.prefix, helper=ref.value)


def to_git_credentials(
    refs: Sequence[CredentialRef],
) -> tuple[GitCredential, ...]:
    """The Part 2 credentials the references name."""
    return tuple(to_git_credential(ref) for ref in refs)


def check_all(
    refs: Sequence[CredentialRef], *, forbidden_roots: Sequence[Path]
) -> None:
    """Refuse a reference whose file must never reach a process.

    A missing file, a symlink, a non-regular file, or anything under a
    forbidden root is ``credential-refused`` naming the path.
    """
    for ref in refs:
        try:
            check_credential(to_git_credential(ref), forbidden_roots=forbidden_roots)
        except _CredentialRefused as exc:
            if exc.path is not None:
                raise HubRefusal(
                    ReasonName.CREDENTIAL_REFUSED,
                    f"Credential is refused: {exc.path} ({exc.detail})",
                    path=str(exc.path),
                ) from exc
            raise HubRefusal(
                ReasonName.CREDENTIAL_REFUSED,
                f"Credential is refused: {ref.prefix} ({exc.detail})",
                url=ref.prefix,
            ) from exc


def _owner_only_file(path: Path) -> bool:
    try:
        entry = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(entry.st_mode):
        return False
    if not stat.S_ISREG(entry.st_mode):
        return False
    if entry.st_uid != os.geteuid():
        return False
    return stat.S_IMODE(entry.st_mode) & 0o077 == 0


def _regular_file(path: Path) -> bool:
    try:
        entry = os.lstat(path)
    except OSError:
        return False
    return not stat.S_ISLNK(entry.st_mode) and stat.S_ISREG(entry.st_mode)


def _prefix_for(url: RemoteUrl) -> str | None:
    """The host prefix a proposed reference covers, if the form takes one."""
    if url.form == UrlForm.HTTPS:
        return None
    if url.form == UrlForm.SCP:
        return f"{url.user}@{url.host}:"
    at_host = url.host if url.user is None else f"{url.user}@{url.host}"
    if url.port is None:
        return f"ssh://{at_host}/"
    return f"ssh://{at_host}:{url.port}/"


def propose_refs(home: Path, urls: Sequence[RemoteUrl]) -> tuple[CredentialRef, ...]:
    """Propose references from the host user's own ssh files.

    The first owner-only key file and the ssh config each cover every
    ssh host prefix of the definition's URLs. The environment is never
    read and no https helper is ever proposed.
    """
    prefixes: list[str] = []
    for url in urls:
        prefix = _prefix_for(url)
        if prefix is not None and prefix not in prefixes:
            prefixes.append(prefix)
    if not prefixes:
        return ()
    ssh_dir = home / ".ssh"
    key: Path | None = None
    for name in ("id_ed25519", "id_ecdsa", "id_rsa"):
        candidate = ssh_dir / name
        if _owner_only_file(candidate):
            key = candidate
            break
    config = ssh_dir / "config"
    has_config = _regular_file(config)
    if key is None and not has_config:
        return ()
    refs: list[CredentialRef] = []
    for prefix in prefixes:
        if key is not None:
            refs.append(
                CredentialRef(
                    kind=CredentialRefKind.SSH_KEY,
                    prefix=prefix,
                    value=os.fspath(key),
                )
            )
        if has_config:
            refs.append(
                CredentialRef(
                    kind=CredentialRefKind.SSH_CONFIG,
                    prefix=prefix,
                    value=os.fspath(config),
                )
            )
    return tuple(refs)


def refs_to_json(refs: Sequence[CredentialRef]) -> list[CredentialRefJson]:
    """The JSON form of parsed references."""
    return [
        {"kind": ref.kind.value, "prefix": ref.prefix, "value": ref.value}
        for ref in refs
    ]
