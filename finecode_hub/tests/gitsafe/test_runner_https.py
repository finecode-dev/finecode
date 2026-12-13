"""The Hub fetches over https without trusting the workspace.

Every https process runs below the repositories root with a built
environment and no user config or netrc; helpers run only when recorded,
and demanded credentials without a reference fail as unrecorded.
"""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

import pytest

from tests.support import forge as _forge


def _load() -> tuple[ModuleType, ModuleType, ModuleType, ModuleType, ModuleType]:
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


_tls_pair = _forge.tls_pair


_https_server = _forge.https_server


_wrapper = _forge.git_wrapper


def _hub(tmp_path: Path, wrapper: Path) -> tuple[Any, Any, Any]:
    _errors, limits, repository, runner, urls = _load()
    _ = _errors, repository, urls
    root = tmp_path / "repos"
    home = tmp_path / "home"
    _ = home.mkdir()
    environment = {
        "PATH": os.pathsep.join([str(wrapper), "/usr/bin", "/bin"]),
        "LANG": "C.UTF-8",
    }
    hub = runner.HubGit(repositories_root=root, environment=environment, user_home=home)
    return hub, limits, repository


_helper = _forge.write_helper


async def test_public_fetch_without_reference(tmp_path: Path) -> None:
    """A public repository fetches with every helper switched off.

    With no recorded credential and no user config in reach, a public
    fetch succeeds and the objects verify.
    """
    _errors, limits, repository, runner, urls = _load()
    origin = _origin(tmp_path / "origin")
    served = tmp_path / "served.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(served))
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with _https_server(tmp_path, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        base = f"{base}/served.git"
        wrapper = _wrapper(tmp_path, "bin", str(log), cert)
        hub, _limits, _repository = _hub(tmp_path, wrapper)
        url = urls.parse_remote_url(base)
        remote = await hub.ls_remote(url, credentials=[], forbidden_roots=[])
        assert remote.head_symref == b"refs/heads/main"
        assert log.read_text(encoding="utf-8") != ""
        repo_path = await hub.init_bare(PurePosixPath("r1"))
        await hub.fetch(
            PurePosixPath("r1"),
            url,
            [b"+refs/heads/main:refs/heads/main"],
            prune=False,
            credentials=[],
            forbidden_roots=[],
        )
        with repository.open_bare(
            repo_path, limits=limits.Limits(), budget=limits.Budget(60.0)
        ) as stored:
            head = _git(origin, "rev-parse", "HEAD").decode().strip()
            from finecode_hub.gitsafe.objects import ObjectId

            found = stored.objects.read(ObjectId(bytes.fromhex(head)))
            assert found.kind.value == "commit"


async def test_helper_credential_fetches(tmp_path: Path) -> None:
    """A recorded helper credential fetches a demanding repository.

    The helper runs with the Hub's home, and its credentials unlock the
    fetch.
    """
    _errors, limits, repository, runner, urls = _load()
    origin = _origin(tmp_path / "origin")
    served = tmp_path / "served.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(served))
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    helper = _helper(
        tmp_path, "good-helper", 'echo "username=testuser"\necho "password=testpass"'
    )
    async with _https_server(
        tmp_path, tmp_path / "srv", public=False, good=("testuser", "testpass")
    ) as (base, cert):
        base = f"{base}/served.git"
        wrapper = _wrapper(tmp_path, "bin", str(log), cert)
        hub, _limits, _repository = _hub(tmp_path, wrapper)
        from finecode_hub.gitsafe import credentials as _credentials

        credential = _credentials.CredentialHelper(prefix=base, helper=str(helper))
        url = urls.parse_remote_url(base)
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

            assert stored.objects.kind(ObjectId(bytes.fromhex(head))) is not None


async def test_demanded_credential_without_reference(tmp_path: Path) -> None:
    """A demanded credential with no reference fails as unrecorded.

    The username prompt proves the fetch reached for credentials, and the
    user's netrc is never consulted.
    """
    _errors, limits, repository, runner, urls = _load()
    origin = _origin(tmp_path / "origin")
    served = tmp_path / "served.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(served))
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    poisoned = tmp_path / "poison-home"
    _ = poisoned.mkdir()
    _ = (poisoned / ".netrc").write_text(
        "machine 127.0.0.1 login testuser password testpass\n", encoding="utf-8"
    )
    async with _https_server(tmp_path, tmp_path / "srv", public=False, good=None) as (
        base,
        cert,
    ):
        base = f"{base}/served.git"
        wrapper = _wrapper(tmp_path, "bin", str(log), cert)
        hub, _limits, _repository = _hub(tmp_path, wrapper)
        url = urls.parse_remote_url(base)
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(poisoned)
        try:
            _ = await hub.init_bare(PurePosixPath("r1"))
            with pytest.raises(runner.GitRunError) as exc_info:
                await hub.fetch(
                    PurePosixPath("r1"),
                    url,
                    [b"+refs/heads/main:refs/heads/main"],
                    prune=False,
                    credentials=[],
                    forbidden_roots=[],
                )
        finally:
            if old_home is None:
                del os.environ["HOME"]
            else:
                os.environ["HOME"] = old_home
        assert exc_info.value.cause == runner.GitFailureCause.CREDENTIAL_NOT_RECORDED


async def test_empty_and_wrong_helper(tmp_path: Path) -> None:
    """An empty helper prompts; a wrong helper is refused access.

    An empty helper leaves git asking, which the prompt captures, while
    wrong credentials fail the request without a prompt.
    """
    _errors, limits, repository, runner, urls = _load()
    origin = _origin(tmp_path / "origin")
    served = tmp_path / "served.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(served))
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    empty = _helper(tmp_path, "empty-helper", "exit 0")
    wrong = _helper(
        tmp_path, "wrong-helper", 'echo "username=testuser"\necho "password=wrong"'
    )
    async with _https_server(
        tmp_path, tmp_path / "srv", public=False, good=("testuser", "testpass")
    ) as (base, cert):
        base = f"{base}/served.git"
        wrapper = _wrapper(tmp_path, "bin", str(log), cert)
        hub, _limits, _repository = _hub(tmp_path, wrapper)
        from finecode_hub.gitsafe import credentials as _credentials

        url = urls.parse_remote_url(base)
        empty_credential = _credentials.CredentialHelper(prefix=base, helper=str(empty))
        _ = await hub.init_bare(PurePosixPath("r1"))
        with pytest.raises(runner.GitRunError) as exc_info:
            await hub.fetch(
                PurePosixPath("r1"),
                url,
                [b"+refs/heads/main:refs/heads/main"],
                prune=False,
                credentials=[empty_credential],
                forbidden_roots=[],
            )
        assert exc_info.value.cause == runner.GitFailureCause.PROMPT
        assert "username" in exc_info.value.detail.lower()

        wrong_credential = _credentials.CredentialHelper(prefix=base, helper=str(wrong))
        _ = await hub.init_bare(PurePosixPath("r2"))
        with pytest.raises(runner.GitRunError) as wrong_info:
            await hub.fetch(
                PurePosixPath("r2"),
                url,
                [b"+refs/heads/main:refs/heads/main"],
                prune=False,
                credentials=[wrong_credential],
                forbidden_roots=[],
            )
        assert wrong_info.value.cause == runner.GitFailureCause.ACCESS_REFUSED
