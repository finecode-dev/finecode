"""Credential references: parsing, checking and proposing (Task 3.5)."""

from __future__ import annotations

import os
from pathlib import Path
from types import ModuleType

import pytest

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.urls import parse_remote_url


def _load() -> ModuleType:
    # Deferred so each red test fails with an ImportError on the new
    # module instead of a collection error.
    from finecode_hub.products import credential_refs as _refs  # noqa: PLC0415

    return _refs


def _local_key(directory: Path, name: str = "id_ed25519") -> Path:
    key = directory / name
    _ = key.write_bytes(b"private-key-bytes")
    _ = os.chmod(key, 0o600)
    return key


def test_credential_refs_under_layout_root_symlink_or_missing_are_refused_naming_the_path(
    tmp_path: Path,
) -> None:
    """A reference the Hub may not use is refused naming its path.

    A key under the layout root, a symlink, or a vanished file can
    never reach a process: the check names the path and nothing is
    spawned.
    """
    refs = _load()
    layout_root = tmp_path / "layout"
    layout_root.mkdir()
    under = _local_key(layout_root)
    outside = _local_key(tmp_path, "outside.key")
    link = tmp_path / "link.key"
    link.symlink_to(outside, target_is_directory=False)
    vanished = tmp_path / "gone.key"

    for value in (str(under), str(link), str(vanished)):
        parsed = refs.parse_refs(
            [{"kind": "ssh-key", "prefix": "git@example.com:org/", "value": value}]
        )
        with pytest.raises(HubRefusal) as exc_info:
            refs.check_all(parsed, forbidden_roots=(layout_root,))
        assert exc_info.value.reason == ReasonName.CREDENTIAL_REFUSED, value
        assert exc_info.value.concerns.get("path") == value, value


def test_kind_must_fit_the_url_form() -> None:
    """A kind that does not fit the URL form is refused naming the prefix.

    An agent socket authenticates ssh, never https: the reference is
    refused before anything reads a file or spawns a process.
    """
    refs = _load()
    prefix = "https://example.com/"
    with pytest.raises(HubRefusal) as exc_info:
        _ = refs.parse_refs(
            [{"kind": "ssh-agent-socket", "prefix": prefix, "value": "/tmp/agent.sock"}]
        )
    assert exc_info.value.reason == ReasonName.CREDENTIAL_REFUSED
    assert exc_info.value.concerns.get("url") == prefix


def test_proposal_reads_only_the_hosts_ssh_files_and_never_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Credential proposals come from the host's ssh files alone.

    The proposal names the first owner-only key and the ssh config for
    each ssh host of the definition; the environment and https helpers
    never contribute, so ambient credentials cannot leak into a
    registration.
    """
    refs = _load()

    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    key = _local_key(ssh_dir)
    config = ssh_dir / "config"
    _ = config.write_text("Host example.com\n", encoding="utf-8")
    urls = [
        parse_remote_url("git@example.com:org/repo.git"),
        parse_remote_url("https://example.org/repo.git"),
        parse_remote_url("ssh://git@example.com:2222/other.git"),
    ]
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "ambient.sock"))
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -o ProxyCommand=touch")

    proposed = refs.propose_refs(home, urls)
    by_prefix = {ref.prefix for ref in proposed}
    assert by_prefix == {"git@example.com:", "ssh://git@example.com:2222/"}
    assert {ref.kind for ref in proposed} == {
        refs.CredentialRefKind.SSH_KEY,
        refs.CredentialRefKind.SSH_CONFIG,
    }
    key_refs = [ref for ref in proposed if ref.kind == refs.CredentialRefKind.SSH_KEY]
    assert {ref.value for ref in key_refs} == {str(key)}
    assert all("helper" not in ref.kind.value for ref in proposed)
    assert all("ambient" not in ref.value for ref in proposed)

    empty = refs.propose_refs(tmp_path / "no-home", urls)
    assert empty == ()
