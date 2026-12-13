"""Credential references match by longest boundary prefix and are checked.

A reference that does not fit the URL's form is refused rather than
skipped, and a recorded file, socket or helper path is refused when it is
missing, mistyped, symlinked or forbidden.
"""

from __future__ import annotations

import socket
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


def _load() -> tuple[ModuleType, ModuleType]:
    # Deferred so each red test fails with an ImportError on the new
    # modules instead of a single collection error.
    from finecode_hub.gitsafe import credentials, urls  # noqa: PLC0415

    return credentials, urls


def test_longest_boundary_prefix_wins(tmp_path: Path) -> None:
    """The longest boundary-matching prefix selects the credential.

    A look-alike host and a port-qualified host must not match a shorter
    prefix, so credentials cannot leak across repository boundaries.
    """
    credentials, urls = _load()
    short = credentials.SshKeyFile(prefix="git@github.com:", path=tmp_path / "a")
    long = credentials.SshKeyFile(prefix="git@github.com:org/", path=tmp_path / "b")
    other = credentials.SshKeyFile(prefix="git@github.com.evil:", path=tmp_path / "c")
    found = credentials.select_credential(
        urls.parse_remote_url("git@github.com:org/repo.git"), [short, long, other]
    )
    assert found == long
    found = credentials.select_credential(
        urls.parse_remote_url("git@github.com:other/repo.git"), [short, long, other]
    )
    assert found == short
    assert (
        credentials.select_credential(
            urls.parse_remote_url("git@github.com.evil:x.git"), [short, long]
        )
        is None
    )
    assert (
        credentials.select_credential(
            urls.parse_remote_url("ssh://github.com:8443/org/repo.git"),
            [credentials.SshKeyFile(prefix="ssh://github.com", path=tmp_path / "d")],
        )
        is None
    )


def test_kind_not_fitting_url_refuses() -> None:
    """A credential that does not fit the URL form is refused.

    A key can never serve an https URL and a helper can never serve an
    ssh URL, so the mismatch fails instead of silently falling through.
    """
    credentials, urls = _load()
    with pytest.raises(credentials.CredentialRefused):
        credentials.select_credential(
            urls.parse_remote_url("https://github.com/org/repo.git"),
            [credentials.SshKeyFile(prefix="https://github.com/org/", path=Path("k"))],
        )
    with pytest.raises(credentials.CredentialRefused):
        credentials.select_credential(
            urls.parse_remote_url("git@github.com:org/repo.git"),
            [credentials.CredentialHelper(prefix="git@github.com:", helper="manager")],
        )


def test_check_credential_refusals(tmp_path: Path) -> None:
    """Bad credential paths refuse with the path named.

    Missing files, wrong types, symlinked components and forbidden roots
    never reach a process; good files and plain helpers pass through.
    """
    credentials, _urls = _load()
    missing = credentials.SshKeyFile(prefix="x", path=tmp_path / "absent")
    with pytest.raises(credentials.CredentialRefused) as exc_info:
        credentials.check_credential(missing, forbidden_roots=[])
    assert exc_info.value.path == tmp_path / "absent"

    directory = tmp_path / "dir"
    _ = directory.mkdir()
    wrong = credentials.SshKeyFile(prefix="x", path=directory)
    with pytest.raises(credentials.CredentialRefused) as dir_info:
        credentials.check_credential(wrong, forbidden_roots=[])
    assert dir_info.value.path == directory

    plain = tmp_path / "plain"
    _ = plain.write_bytes(b"not a socket")
    not_socket = credentials.SshAgentSocket(prefix="x", path=plain)
    with pytest.raises(credentials.CredentialRefused) as sock_info:
        credentials.check_credential(not_socket, forbidden_roots=[])
    assert sock_info.value.path == plain

    real = tmp_path / "real"
    _ = real.write_bytes(b"key")
    link_dir = tmp_path / "link-dir"
    _ = link_dir.symlink_to(tmp_path, target_is_directory=True)
    via_link = credentials.SshKeyFile(prefix="x", path=link_dir / "real")
    with pytest.raises(credentials.CredentialRefused):
        credentials.check_credential(via_link, forbidden_roots=[])
    linked = tmp_path / "linked"
    _ = linked.symlink_to(real)
    via_file_link = credentials.SshKeyFile(prefix="x", path=linked)
    with pytest.raises(credentials.CredentialRefused) as link_info:
        credentials.check_credential(via_file_link, forbidden_roots=[])
    assert link_info.value.path == linked

    jail = tmp_path / "jail"
    _ = jail.mkdir()
    jailed = jail / "key"
    _ = jailed.write_bytes(b"key")
    caged = credentials.SshKeyFile(prefix="x", path=jailed)
    with pytest.raises(credentials.CredentialRefused) as jail_info:
        credentials.check_credential(caged, forbidden_roots=[jail])
    assert jail_info.value.path == jailed

    key_file = tmp_path / "key"
    _ = key_file.write_bytes(b"key")
    good = credentials.SshKeyFile(prefix="x", path=key_file)
    assert credentials.check_credential(good, forbidden_roots=[jail]) is None

    agent_path = tmp_path / "agent.sock"
    held: list[Any] = []
    try:
        agent = socket.socket(socket.AF_UNIX)
        agent.bind(str(agent_path))
        held.append(agent)
        good_socket = credentials.SshAgentSocket(prefix="x", path=agent_path)
        assert credentials.check_credential(good_socket, forbidden_roots=[]) is None
        helper = credentials.CredentialHelper(prefix="x", helper="manager")
        assert credentials.check_credential(helper, forbidden_roots=[]) is None
    finally:
        for item in held:
            item.close()
