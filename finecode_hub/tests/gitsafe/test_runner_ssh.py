"""The Hub fetches over ssh without trusting the workspace.

Every ssh process runs below the repositories root with a built
environment, a recorded credential and no user defaults; unknown hosts,
refused keys and missing repositories each fail with their own cause.
"""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

import pytest

from tests.support import forge as _forge


def _load() -> tuple[ModuleType, ...]:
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


_git = _forge.git


_init_repo = _forge.init_repo


_origin = _forge.origin


_key_pair = _forge.key_pair


_write_config = _forge.write_config


_ssh_server = _forge.ssh_server


def _hub_paths(
    tmp_path: Path, wrapper: Path
) -> tuple[Any, Path, Path, dict[str, str], Path]:
    _errors, limits, repository, runner, urls = _load()
    root = tmp_path / "repos"
    home = tmp_path / "home"
    _ = home.mkdir()
    environment = {
        "PATH": os.pathsep.join([str(wrapper), "/usr/bin", "/bin"]),
        "LANG": "C.UTF-8",
    }
    hub = runner.HubGit(repositories_root=root, environment=environment, user_home=home)
    return hub, root, home, environment, tmp_path


_wrapper = _forge.git_wrapper


async def test_recorded_key_fetches(tmp_path: Path) -> None:
    """A recorded key with known hosts fetches over ssh.

    With a recorded config carrying the identity and the host key, the
    fetch succeeds and the objects verify.
    """
    _errors, limits, repository, runner, urls = _load()
    origin = _origin(tmp_path / "origin")
    served = tmp_path / "served.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(served))
    key, public = _key_pair(tmp_path, "client-key")
    log = tmp_path / "git.log"
    wrapper = _wrapper(tmp_path, "bin", str(log))
    hub, _root, _home, _env, _tmp = _hub_paths(tmp_path, wrapper)
    async with _ssh_server(tmp_path, authorized=[public]) as (port, host_public):
        known_hosts = tmp_path / "known_hosts"
        _ = known_hosts.write_text(
            f"[127.0.0.1]:{port} {host_public}\n", encoding="utf-8"
        )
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
        remote = await hub.ls_remote(url, credentials=[credential], forbidden_roots=[])
        assert remote.head_symref == b"refs/heads/main"
        assert remote.refs[b"refs/heads/main"] == bytes.fromhex(
            _git(origin, "rev-parse", "main").decode().strip()
        )
        repo_path = await hub.init_bare(PurePosixPath("r1"))
        await hub.fetch(
            PurePosixPath("r1"),
            url,
            [b"+refs/heads/main:refs/heads/main"],
            prune=False,
            credentials=[credential],
            forbidden_roots=[],
        )
        with repository.open_bare(
            repo_path, limits=limits.Limits(), budget=limits.Budget(60.0)
        ) as stored:
            head = _git(origin, "rev-parse", "HEAD").decode().strip()
            from finecode_hub.gitsafe.objects import ObjectId

            found = stored.objects.read(ObjectId(bytes.fromhex(head)))
            assert found.kind.value == "commit"


async def test_ssh_url_without_reference_spawns_nothing(tmp_path: Path) -> None:
    """An ssh URL with no recorded reference fails before any process.

    Credential selection happens before any process starts, so nothing is
    spawned and no stray ssh or git invocation is logged.
    """
    _errors, _limits, _repository, runner, urls = _load()
    origin = _origin(tmp_path / "origin")
    served = tmp_path / "served.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(served))
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    wrapper = _wrapper(tmp_path, "bin", str(log))
    hub, _root, _home, _env, _tmp = _hub_paths(tmp_path, wrapper)
    async with _ssh_server(tmp_path, authorized=[]) as (port, _host):
        url = urls.parse_remote_url(f"ssh://git@127.0.0.1:{port}{served}")
        with pytest.raises(runner.GitRunError) as exc_info:
            await hub.ls_remote(url, credentials=[], forbidden_roots=[])
        assert exc_info.value.cause == runner.GitFailureCause.CREDENTIAL_NOT_RECORDED
        assert log.read_text(encoding="utf-8") == ""


async def test_refused_key_and_missing_repository(tmp_path: Path) -> None:
    """A refused key and a missing repository fail each in their own way.

    A key the server rejects is an access refusal; a repository the
    server does not have is not found.
    """
    _errors, _limits, _repository, runner, urls = _load()
    origin = _origin(tmp_path / "origin")
    served = tmp_path / "served.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(served))
    _good, good_public = _key_pair(tmp_path, "good-key")
    bad, _bad_public = _key_pair(tmp_path, "bad-key")
    log = tmp_path / "git.log"
    wrapper = _wrapper(tmp_path, "bin", str(log))
    hub, _root, _home, _env, _tmp = _hub_paths(tmp_path, wrapper)
    async with _ssh_server(tmp_path, authorized=[good_public]) as (port, host_public):
        known_hosts = tmp_path / "known_hosts"
        _ = known_hosts.write_text(
            f"[127.0.0.1]:{port} {host_public}\n", encoding="utf-8"
        )
        config = _write_config(
            tmp_path,
            "ssh-config",
            HostName="127.0.0.1",
            Port=str(port),
            User="git",
            IdentityFile=str(bad),
            UserKnownHostsFile=str(known_hosts),
            IdentitiesOnly="yes",
        )
        from finecode_hub.gitsafe import credentials as _credentials

        refused = _credentials.SshConfigFile(
            prefix=f"git@127.0.0.1:{served.parent}/", path=config
        )
        url = urls.parse_remote_url(f"git@127.0.0.1:{served}")
        with pytest.raises(runner.GitRunError) as exc_info:
            await hub.ls_remote(url, credentials=[refused], forbidden_roots=[])
        assert exc_info.value.cause == runner.GitFailureCause.ACCESS_REFUSED

        good_config = _write_config(
            tmp_path,
            "ssh-config-good",
            HostName="127.0.0.1",
            Port=str(port),
            User="git",
            IdentityFile=str(_good),
            UserKnownHostsFile=str(known_hosts),
            IdentitiesOnly="yes",
        )
        good_credential = _credentials.SshConfigFile(
            prefix="git@127.0.0.1:", path=good_config
        )
        missing = urls.parse_remote_url(f"git@127.0.0.1:{tmp_path}/no-such-repo.git")
        with pytest.raises(runner.GitRunError) as missing_info:
            await hub.ls_remote(
                missing, credentials=[good_credential], forbidden_roots=[]
            )
        assert missing_info.value.cause == runner.GitFailureCause.NOT_FOUND


async def test_vanished_key_or_socket_refuses(tmp_path: Path) -> None:
    """A vanished key or socket refuses naming the path.

    The credential is checked before any process starts, so a missing
    file or socket fails closed with its path in the detail.
    """
    _errors, _limits, _repository, runner, urls = _load()
    origin = _origin(tmp_path / "origin")
    served = tmp_path / "served.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(served))
    key, public = _key_pair(tmp_path, "client-key")
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    wrapper = _wrapper(tmp_path, "bin", str(log))
    hub, _root, _home, _env, _tmp = _hub_paths(tmp_path, wrapper)
    _ = key.unlink()
    async with _ssh_server(tmp_path, authorized=[public]) as (port, _host):
        from finecode_hub.gitsafe import credentials as _credentials

        missing_key = _credentials.SshKeyFile(
            prefix=f"ssh://git@127.0.0.1:{port}/", path=key
        )
        url = urls.parse_remote_url(f"ssh://git@127.0.0.1:{port}{served}")
        with pytest.raises(runner.GitRunError) as exc_info:
            await hub.ls_remote(url, credentials=[missing_key], forbidden_roots=[])
        assert exc_info.value.cause == runner.GitFailureCause.CREDENTIAL_UNUSABLE
        assert str(key) in exc_info.value.detail

        vanished = tmp_path / "agent.sock"
        missing_socket = _credentials.SshAgentSocket(
            prefix=f"ssh://git@127.0.0.1:{port}/", path=vanished
        )
        with pytest.raises(runner.GitRunError) as sock_info:
            await hub.ls_remote(url, credentials=[missing_socket], forbidden_roots=[])
        assert sock_info.value.cause == runner.GitFailureCause.CREDENTIAL_UNUSABLE
        assert str(vanished) in sock_info.value.detail
        assert log.read_text(encoding="utf-8") == ""


async def test_encrypted_key_and_unknown_host_fail_at_once(tmp_path: Path) -> None:
    """An encrypted key prompts, and an unknown host key refuses.

    The passphrase prompt is captured with its text, and a host key the
    client does not know fails without a prompt.
    """
    _errors, _limits, _repository, runner, urls = _load()
    origin = _origin(tmp_path / "origin")
    served = tmp_path / "served.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(served))
    key, public = _key_pair(tmp_path, "locked-key", passphrase=b"secret")
    log = tmp_path / "git.log"
    wrapper = _wrapper(tmp_path, "bin", str(log))
    hub, _root, _home, _env, _tmp = _hub_paths(tmp_path, wrapper)
    async with _ssh_server(tmp_path, authorized=[public]) as (port, host_public):
        known_hosts = tmp_path / "known_hosts"
        _ = known_hosts.write_text(
            f"[127.0.0.1]:{port} {host_public}\n", encoding="utf-8"
        )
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

        locked = _credentials.SshConfigFile(
            prefix=f"ssh://git@127.0.0.1:{port}/", path=config
        )
        url = urls.parse_remote_url(f"ssh://git@127.0.0.1:{port}{served}")
        with pytest.raises(runner.GitRunError) as exc_info:
            await hub.ls_remote(url, credentials=[locked], forbidden_roots=[])
        assert exc_info.value.cause == runner.GitFailureCause.PROMPT
        assert "passphrase" in exc_info.value.detail.lower()

        unknown_hosts = tmp_path / "unknown_hosts"
        _ = unknown_hosts.write_text("", encoding="utf-8")
        plain_key, _plain_public = _key_pair(tmp_path, "plain-key")
        unknown_config = _write_config(
            tmp_path,
            "ssh-config-unknown",
            HostName="127.0.0.1",
            Port=str(port),
            User="git",
            IdentityFile=str(plain_key),
            UserKnownHostsFile=str(unknown_hosts),
            IdentitiesOnly="yes",
        )
        unknown = _credentials.SshConfigFile(
            prefix=f"ssh://git@127.0.0.1:{port}/", path=unknown_config
        )
        with pytest.raises(runner.GitRunError) as unknown_info:
            await hub.ls_remote(
                urls.parse_remote_url(f"ssh://git@127.0.0.1:{port}{served}"),
                credentials=[unknown],
                forbidden_roots=[],
            )
        assert unknown_info.value.cause == runner.GitFailureCause.UNKNOWN_HOST_KEY


async def test_user_defaults_are_never_offered(tmp_path: Path) -> None:
    """Unrecorded user defaults are never offered to the server.

    A key file, SSH_AUTH_SOCK and ~/.netrc that are present but
    unrecorded must not be used; the fetch still fails as unrecorded.
    """
    _errors, _limits, _repository, runner, urls = _load()
    origin = _origin(tmp_path / "origin")
    served = tmp_path / "served.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(served))
    key, public = _key_pair(tmp_path, "ambient-key")
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    wrapper = _wrapper(tmp_path, "bin", str(log))
    hub, _root, home, _env, _tmp = _hub_paths(tmp_path, wrapper)
    ssh_dir = home / ".ssh"
    _ = ssh_dir.mkdir()
    ambient = ssh_dir / "id_ed25519"
    _ = ambient.write_bytes(key.read_bytes())
    _ = ambient.chmod(0o600)
    _ = (home / ".netrc").write_text(
        "machine example.com login user password pass\n", encoding="utf-8"
    )
    async with _ssh_server(tmp_path, authorized=[public]) as (port, _host):
        url = urls.parse_remote_url(f"ssh://git@127.0.0.1:{port}{served}")
        old_sock = os.environ.get("SSH_AUTH_SOCK")
        os.environ["SSH_AUTH_SOCK"] = str(tmp_path / "ambient.sock")
        try:
            with pytest.raises(runner.GitRunError) as exc_info:
                await hub.ls_remote(url, credentials=[], forbidden_roots=[])
        finally:
            if old_sock is None:
                del os.environ["SSH_AUTH_SOCK"]
            else:
                os.environ["SSH_AUTH_SOCK"] = old_sock
        assert exc_info.value.cause == runner.GitFailureCause.CREDENTIAL_NOT_RECORDED
        assert log.read_text(encoding="utf-8") == ""
