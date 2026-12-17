"""Registration fetching and cause classification (Task 3.7)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import shutil
import socket
from collections.abc import AsyncGenerator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from finecode_jsonrpc import JsonObject

from finecode_hub.errors import HubRefusal
from finecode_hub.gitsafe.runner import GitFailureCause, HubGit, NetworkBounds
from finecode_hub.paths import HubPaths, InstallIdentity, server_environment
from finecode_hub.products import api
from tests.support import forge
from tests.support.definitions import CONTAINER_TABLE


def _load() -> ModuleType:
    # Deferred so the red test fails with an ImportError on the new
    # module instead of a collection error.
    from finecode_hub.products import pipeline as _pipeline  # noqa: PLC0415

    return _pipeline


def test_cause_table_marks_exactly_the_three_causes_missing() -> None:
    """Only access-denied, not-found and unrecorded-credential mark missing.

    An optional repository the remote denies, reports missing or demands
    an unrecorded credential for is registered as missing; every other
    failure fails the registration, so an unclassified failure can never
    silently drop a repository.
    """
    pipeline = _load()
    missing = {
        GitFailureCause.ACCESS_REFUSED,
        GitFailureCause.NOT_FOUND,
        GitFailureCause.CREDENTIAL_NOT_RECORDED,
    }
    for cause in GitFailureCause:
        assert pipeline.is_missing_cause(cause) == (cause in missing), cause.value


def _hub_and_paths(
    tmp_path: Path, log: Path, cert: Path | None = None, *, wrapper_name: str = "bin"
) -> tuple[HubPaths, HubGit, Path]:
    wrapper = forge.git_wrapper(tmp_path, wrapper_name, str(log), cert)
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    environment = dict(server_environment(paths))
    environment["PATH"] = os.pathsep.join([str(wrapper), "/usr/bin", "/bin"])
    git = HubGit(
        repositories_root=paths.repositories_dir,
        environment=environment,
        user_home=home,
    )
    return paths, git, home


def _definition(primary_url: str, second_url: str, optional: bool = True) -> bytes:
    return (
        "format = 1\n"
        'templates = ["templates/personal"]\n'
        "\n"
        "[[repositories]]\n"
        'path = "."\n'
        f'url = "{primary_url}"\n'
        "\n"
        "[[repositories]]\n"
        'path = "extensions/second"\n'
        f'url = "{second_url}"\n'
        f"optional = {'true' if optional else 'false'}\n"
        + CONTAINER_TABLE
    ).encode()


def _serve_primary(tmp_path: Path, definition: bytes) -> Path:
    primary = forge.init_repo(tmp_path / "primary")
    _ = forge.git(primary, "config", "user.name", "Test")
    _ = forge.git(primary, "config", "user.email", "test@example.com")
    _ = forge.git(primary, "config", "commit.gpgsign", "false")
    personal = primary / "templates" / "personal"
    personal.mkdir(parents=True, exist_ok=True)
    _ = (personal / "owner.toml").write_text("owner = true\n", encoding="utf-8")
    _ = (primary / "finecode-product.toml").write_bytes(definition)
    _ = forge.git(primary, "add", "-A")
    _ = forge.git(primary, "commit", "-q", "-m", "product")
    return primary


def _publish(tmp_path: Path, primary: Path) -> None:
    target = tmp_path / "forge" / "primary.git"
    shutil.rmtree(target, ignore_errors=True)
    _ = forge.git(tmp_path, "clone", "-q", "--bare", str(primary), str(target))


def _commit_of(primary: Path) -> str:
    return forge.git(primary, "rev-parse", "HEAD").decode("utf-8").strip()


def _digest_of(definition: bytes) -> str:
    return hashlib.sha256(definition).hexdigest()


async def test_denied_not_found_and_unrecorded_credential_mark_an_optional_repository_missing(
    tmp_path: Path,
) -> None:
    """A denied, missing or unrecorded optional repository is missing.

    With git's reason recorded and no store, the registration can still
    complete; the repository stays missing until a re-confirmation
    retries it.
    """
    pipeline = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with (
        forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
            base,
            cert,
        ),
        forge.https_server(
            root, tmp_path / "srv2", public=False, good=("user", "pass")
        ) as (demanding, demanding_cert),
    ):
        primary_url = f"{base}/primary.git"
        combined = tmp_path / "ca.pem"
        _ = combined.write_bytes(
            cert.read_bytes() + b"\n" + demanding_cert.read_bytes()
        )
        paths, git, _home = _hub_and_paths(tmp_path, log, combined)
        layout = tmp_path / "layout"

        async def _fetch_optional(
            second_url: str, credential: JsonObject | None = None
        ) -> Any:
            definition = _definition(primary_url, second_url)
            primary = _serve_primary(tmp_path, definition)
            _publish(tmp_path, primary)
            commit = _commit_of(primary)
            return await pipeline.fetch_product(
                paths,
                git,
                "p",
                api.parse_confirmed_registration(
                    {
                        "layoutRoot": str(layout),
                        "source": {
                            "kind": "fetched",
                            "url": primary_url,
                            "ref": None,
                        },
                        "commit": commit,
                        "definitionDigest": _digest_of(definition),
                        "credentials": ([credential] if credential is not None else []),
                    }
                ),
            )

        wrong = forge.write_helper(
            tmp_path,
            "wrong-helper",
            'echo "username=user"\necho "password=wrong"',
        )
        denied = await _fetch_optional(
            f"{demanding}/primary.git",
            {
                "kind": "credential-helper",
                "prefix": f"{demanding}/",
                "value": str(wrong),
            },
        )
        by_key = {entry.key: entry for entry in denied.repositories}
        assert by_key["primary"].missing_reason is None
        assert by_key["extensions__second"].missing_reason is not None

        absent = await _fetch_optional(f"{base}/absent.git")
        by_key = {entry.key: entry for entry in absent.repositories}
        assert by_key["primary"].missing_reason is None
        assert by_key["extensions__second"].missing_reason is not None

        unrecorded = await _fetch_optional(f"{demanding}/primary.git")
        by_key = {entry.key: entry for entry in unrecorded.repositories}
        assert by_key["primary"].missing_reason is None
        assert by_key["extensions__second"].missing_reason is not None


@contextlib.asynccontextmanager
async def _holding_server() -> AsyncGenerator[int, None]:
    """Accept TCP connections and hold them open without responding."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.setblocking(False)
    port = listener.getsockname()[1]
    stop = asyncio.Event()
    holders: list[socket.socket] = []

    async def _accept() -> None:
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            try:
                conn, _peer = await asyncio.wait_for(
                    loop.sock_accept(listener), timeout=0.5
                )
            except TimeoutError:
                continue
            holders.append(conn)

    task = asyncio.ensure_future(_accept())
    try:
        yield port
    finally:
        stop.set()
        _ = task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        for holder in holders:
            with contextlib.suppress(OSError):
                holder.close()
        listener.close()


async def test_other_failures_fail_the_registration_naming_repository_and_cause(
    tmp_path: Path,
) -> None:
    """Failures outside the missing table fail the registration.

    A stalled fetch, a prompt for a recorded reference and any failure
    of a required repository fail naming the repository and the cause,
    and record nothing.
    """
    pipeline = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    bounds = NetworkBounds(stall_s=1.0, total_s=30.0)
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        primary = _serve_primary(
            tmp_path, _definition(primary_url, f"{base}/second.git")
        )
        _publish(tmp_path, primary)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"

        async def _fetch_optional(
            second_url: str, optional: bool, credential: JsonObject | None = None
        ) -> Any:
            definition = _definition(primary_url, second_url, optional=optional)
            _ = (primary / "finecode-product.toml").write_bytes(definition)
            _ = forge.git(primary, "commit", "-qam", "rewrite")
            _publish(tmp_path, primary)
            commit = _commit_of(primary)
            return await pipeline.fetch_product(
                paths,
                git,
                "p",
                api.parse_confirmed_registration(
                    {
                        "layoutRoot": str(layout),
                        "source": {
                            "kind": "fetched",
                            "url": primary_url,
                            "ref": None,
                        },
                        "commit": commit,
                        "definitionDigest": _digest_of(definition),
                        "credentials": ([credential] if credential is not None else []),
                    }
                ),
                fetch_bounds=bounds,
            )

        key, _public = forge.key_pair(tmp_path, "stall-key")
        _ = (tmp_path / "known_hosts").write_text("", encoding="utf-8")
        config = forge.write_config(
            tmp_path,
            "ssh-config",
            HostName="127.0.0.1",
            Port="1",
            User="git",
            IdentityFile=str(key),
            UserKnownHostsFile=str(tmp_path / "known_hosts"),
            IdentitiesOnly="yes",
        )
        async with _holding_server() as port:
            url = f"ssh://git@127.0.0.1:{port}/second.git"
            with pytest.raises(HubRefusal) as stall_info:
                await _fetch_optional(
                    url,
                    True,
                    {
                        "kind": "ssh-config",
                        "prefix": f"ssh://git@127.0.0.1:{port}/",
                        "value": str(config),
                    },
                )
            assert stall_info.value.reason.value == "fetch-failed"
            assert stall_info.value.concerns.get("repository") == "extensions/second"
            assert stall_info.value.concerns.get("url") == url
            assert stall_info.value.concerns.get("cause") == "stalled"

        async with forge.https_server(
            root, tmp_path / "srv2", public=False, good=("user", "pass")
        ) as (demanding, demanding_cert):
            combined = tmp_path / "ca.pem"
            _ = combined.write_bytes(
                cert.read_bytes() + b"\n" + demanding_cert.read_bytes()
            )
            paths, git, _home = _hub_and_paths(
                tmp_path, log, combined, wrapper_name="bin2"
            )
            empty = forge.write_helper(tmp_path, "empty-helper", "exit 0")
            with pytest.raises(HubRefusal) as prompt_info:
                await _fetch_optional(
                    f"{demanding}/primary.git",
                    True,
                    {
                        "kind": "credential-helper",
                        "prefix": f"{demanding}/",
                        "value": str(empty),
                    },
                )
            assert prompt_info.value.reason.value == "fetch-failed"
            assert prompt_info.value.concerns.get("repository") == "extensions/second"
            assert prompt_info.value.concerns.get("cause") == "prompt"

            wrong = forge.write_helper(
                tmp_path,
                "wrong-helper",
                'echo "username=user"\necho "password=wrong"',
            )
            with pytest.raises(HubRefusal) as required_info:
                await _fetch_optional(
                    f"{demanding}/primary.git",
                    False,
                    {
                        "kind": "credential-helper",
                        "prefix": f"{demanding}/",
                        "value": str(wrong),
                    },
                )
            assert required_info.value.reason.value == "fetch-failed"
            assert required_info.value.concerns.get("repository") == "extensions/second"
            assert required_info.value.concerns.get("cause") == "access-refused"


async def test_confirmed_commit_gone_from_the_remote_is_proposal_stale(
    tmp_path: Path,
) -> None:
    """A confirmed commit missing from the remote is proposal-stale."""
    pipeline = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        first = _definition(primary_url, f"{base}/second.git")
        primary = _serve_primary(tmp_path, first)
        _publish(tmp_path, primary)
        commit = _commit_of(primary)
        digest = _digest_of(first)

        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = api.parse_confirmed_registration(
            {
                "layoutRoot": str(layout),
                "source": {"kind": "fetched", "url": primary_url, "ref": None},
                "commit": commit,
                "definitionDigest": digest,
                "credentials": [],
            }
        )
        fetched = await pipeline.fetch_product(paths, git, "p", confirmed)
        assert fetched.repositories[0].missing_reason is None

        shutil.rmtree(tmp_path / "primary")
        shutil.rmtree(root / "primary.git")
        other = _serve_primary(tmp_path, first)
        _ = (other / "unique.txt").write_text(f"{tmp_path}\n", encoding="utf-8")
        _ = forge.git(other, "add", "-A")
        _ = forge.git(other, "commit", "-q", "--amend", "--no-edit")
        _ = (other / "extra.txt").write_text("changed history\n", encoding="utf-8")
        _ = forge.git(other, "add", "-A")
        _ = forge.git(other, "commit", "-qam", "rewritten")
        _publish(tmp_path, other)

        with pytest.raises(HubRefusal) as exc_info:
            await pipeline.fetch_product(paths, git, "p-gone", confirmed)
        assert exc_info.value.reason.value == "proposal-stale"
        assert exc_info.value.concerns.get("url") == primary_url
        assert commit in exc_info.value.message


async def test_definition_changed_since_the_proposal_is_proposal_stale(
    tmp_path: Path,
) -> None:
    """A definition changed upstream no longer matches the confirmation."""
    pipeline = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        first = _definition(primary_url, f"{base}/second.git")
        primary = _serve_primary(tmp_path, first)
        _publish(tmp_path, primary)
        commit = _commit_of(primary)
        digest = _digest_of(first)

        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = api.parse_confirmed_registration(
            {
                "layoutRoot": str(layout),
                "source": {"kind": "fetched", "url": primary_url, "ref": None},
                "commit": commit,
                "definitionDigest": digest,
                "credentials": [],
            }
        )

        changed = _definition(primary_url, f"{base}/other.git")
        _ = (primary / "finecode-product.toml").write_bytes(changed)
        _ = forge.git(primary, "commit", "-qam", "changed")
        _publish(tmp_path, primary)

        with pytest.raises(HubRefusal) as exc_info:
            await pipeline.fetch_product(paths, git, "p", confirmed)
        assert exc_info.value.reason.value == "proposal-stale"
        assert exc_info.value.concerns.get("url") == primary_url


async def test_templates_come_from_the_confirmed_commit_not_a_later_fetch(
    tmp_path: Path,
) -> None:
    """Templates are read at the confirmed commit, never a later fetch."""
    pipeline = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        first = _definition(primary_url, f"{base}/second.git")
        primary = _serve_primary(tmp_path, first)
        _publish(tmp_path, primary)
        commit = _commit_of(primary)
        digest = _digest_of(first)

        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = api.parse_confirmed_registration(
            {
                "layoutRoot": str(layout),
                "source": {"kind": "fetched", "url": primary_url, "ref": None},
                "commit": commit,
                "definitionDigest": digest,
                "credentials": [],
            }
        )
        fetched = await pipeline.fetch_product(paths, git, "p", confirmed)
        assert [repo.key for repo in fetched.repositories] == [
            "primary",
            "extensions__second",
        ]
        assert fetched.definition.templates[0].as_posix() == "templates/personal"

        personal = primary / "templates" / "personal"
        _ = (personal / "owner.toml").write_text("owner = false\n", encoding="utf-8")
        _ = forge.git(primary, "commit", "-qam", "templates-changed")
        _publish(tmp_path, primary)

        again = await pipeline.fetch_product(paths, git, "p", confirmed)
        assert again.definition.templates[0].as_posix() == "templates/personal"
