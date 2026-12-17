"""Registration proposals served as queries (Task 3.6)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import socket
import time
from collections.abc import AsyncGenerator
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

import pytest

from finecode_hub.errors import HubRefusal
from finecode_hub.gitsafe.runner import HubGit, NetworkBounds
from finecode_hub.paths import HubPaths, InstallIdentity, server_environment
from finecode_hub.products import records
from finecode_hub.products.definition import definition_digest, parse_definition
from tests.support import forge
from tests.support.definitions import CONTAINER_TABLE


def _load() -> tuple[ModuleType, ModuleType]:
    # Deferred so each red test fails with an ImportError on the new
    # module instead of a collection error.
    # Proposals first: its ImportError is this module's red-run failure.
    from finecode_hub.products import proposals as _proposals  # noqa: I001, PLC0415
    from finecode_hub.products import api as _api  # noqa: PLC0415

    return _api, _proposals


def _hub_and_paths(
    tmp_path: Path, log: Path, cert: Path | None, *, wrapper_name: str = "bin"
) -> tuple[Any, Any, Any]:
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


def _serve_definition(tmp_path: Path, definition: bytes) -> Path:
    """Create the primary repository holding the definition; return its dir."""
    primary = forge.init_repo(tmp_path / "primary")
    _ = forge.git(primary, "config", "user.name", "Test")
    _ = forge.git(primary, "config", "user.email", "test@example.com")
    _ = forge.git(primary, "config", "commit.gpgsign", "false")
    personal = primary / "templates" / "personal"
    personal.mkdir(parents=True)
    _ = (personal / "owner.toml").write_text("owner = true\n", encoding="utf-8")
    _ = (primary / "finecode-product.toml").write_bytes(definition)
    _ = forge.git(primary, "add", "-A")
    _ = forge.git(primary, "commit", "-q", "-m", "product")
    return primary


def _publish(tmp_path: Path, primary: Path) -> None:
    """Publish the primary work repository at its served bare path."""
    target = tmp_path / "forge" / "primary.git"
    shutil.rmtree(target, ignore_errors=True)
    _ = forge.git(tmp_path, "clone", "-q", "--bare", str(primary), str(target))


def _plain_definition(primary_url: str, second_url: str) -> bytes:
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
        "optional = true\n" + CONTAINER_TABLE
    ).encode()


def _params(url: str, layout: Path, ref: Any = None) -> dict[str, Any]:
    return {
        "source": {"kind": "fetched", "url": url, "ref": ref},
        "layoutRoot": str(layout),
        "credentials": [],
    }


def _assert_records_nothing(tmp_path: Path, layout: Path) -> None:
    state = tmp_path / "state"
    assert not (state / "products").exists()
    assert not (state / "staging").exists()
    assert not (state / "shared" / "registry.json").exists()
    assert not layout.exists()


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


async def test_propose_from_a_fetched_file_shows_every_url_and_the_commit_and_records_nothing(
    tmp_path: Path,
) -> None:
    """A fetched proposal shows the definition without recording anything.

    With no state directory and no layout root, a proposal and nothing
    else leaves no product record, no staging list, no registry entry
    and no layout behind: the confirmation is still to come.
    """
    _api, proposals = _load()

    api = _api
    root = tmp_path / "forge"
    root.mkdir()
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        primary = _serve_definition(
            tmp_path, _plain_definition(primary_url, second_url)
        )
        _publish(tmp_path, primary)
        commit = forge.git(primary, "rev-parse", "HEAD").decode("utf-8").strip()

        log = tmp_path / "git.log"
        _ = log.write_text("", encoding="utf-8")
        paths, git, home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        source, layout_root, credentials = api.parse_propose_registration(
            _params(primary_url, layout)
        )
        proposal = await proposals.propose_registration(
            paths, git, home, source, layout_root, credentials
        )
        document = api.proposal_to_json(proposal)

        assert document["commit"] == commit
        assert document["definitionDigest"] == definition_digest(
            _plain_definition(primary_url, second_url)
        )
        shown_urls = sorted(
            entry["url"] for entry in document["definition"]["repositories"]
        )
        assert shown_urls == sorted([primary_url, second_url])
        assert document["definition"]["setup"] == []
        assert [entry["repository"] for entry in document["existingStores"]] == [
            ".",
            "extensions/second",
        ]
        assert document["layoutRootExists"] is False
        _assert_records_nothing(tmp_path, layout)
        proposals_dir = paths.repositories_dir / "proposals"
        leftovers: list[Path] = (
            list(proposals_dir.iterdir()) if proposals_dir.exists() else []
        )
        assert leftovers == []


async def test_propose_from_a_changed_file_shows_the_added_command_and_url_and_runs_nothing(
    tmp_path: Path,
) -> None:
    """A file changed upstream is shown anew; nothing runs before confirming.

    A setup command, a URL and a template added upstream appear in the
    next proposal with every URL and command, while still nothing is
    recorded or run.
    """
    _api, proposals = _load()
    api = _api
    root = tmp_path / "forge"
    root.mkdir()
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        primary = _serve_definition(
            tmp_path, _plain_definition(primary_url, f"{base}/second.git")
        )
        _publish(tmp_path, primary)
        log = tmp_path / "git.log"
        _ = log.write_text("", encoding="utf-8")
        paths, git, home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"

        async def _propose() -> Any:
            source, layout_root, credentials = api.parse_propose_registration(
                _params(primary_url, layout)
            )
            return await proposals.propose_registration(
                paths, git, home, source, layout_root, credentials
            )

        first = api.proposal_to_json(await _propose())
        assert first["definition"]["setup"] == []

        changed = (
            "format = 1\n"
            'templates = ["templates/personal", "templates/extra"]\n'
            'setup = [["make", "all"]]\n'
            "\n"
            "[[repositories]]\n"
            'path = "."\n'
            f'url = "{primary_url}"\n'
            "\n"
            "[[repositories]]\n"
            'path = "extensions/second"\n'
            f'url = "{base}/other.git"\n'
            "optional = true\n" + CONTAINER_TABLE
        ).encode()
        _ = (primary / "finecode-product.toml").write_bytes(changed)
        extra = primary / "templates" / "extra"
        extra.mkdir(parents=True)
        _ = (extra / "single.toml").write_text("x = 1\n", encoding="utf-8")
        _ = forge.git(primary, "add", "-A")
        _ = forge.git(primary, "commit", "-qam", "changed")
        _publish(tmp_path, primary)

        second = api.proposal_to_json(await _propose())
        assert second["definition"]["setup"] == [["make", "all"]]
        assert sorted(
            entry["url"] for entry in second["definition"]["repositories"]
        ) == sorted([primary_url, f"{base}/other.git"])
        assert sorted(second["definition"]["templates"]) == sorted(
            ["templates/personal", "templates/extra"]
        )
        _assert_records_nothing(tmp_path, layout)


async def test_propose_from_a_host_file_fetches_no_definition(
    tmp_path: Path,
) -> None:
    """A host-file proposal lists refs but never fetches the definition.

    The owner's existing layout takes the definition from a file: the
    only git process is listing the primary URL's refs.
    """
    _api, proposals = _load()
    api = _api
    root = tmp_path / "forge"
    root.mkdir()
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        primary = _serve_definition(
            tmp_path, _plain_definition(primary_url, f"{base}/second.git")
        )
        _publish(tmp_path, primary)
        commit = forge.git(primary, "rev-parse", "HEAD").decode("utf-8").strip()

        host_file = tmp_path / "finecode-product.toml"
        _ = host_file.write_bytes(_plain_definition(primary_url, f"{base}/second.git"))
        log = tmp_path / "git.log"
        _ = log.write_text("", encoding="utf-8")
        paths, git, home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        source, layout_root, credentials = api.parse_propose_registration(
            {
                "source": {"kind": "host-file", "path": str(host_file), "ref": None},
                "layoutRoot": str(layout),
                "credentials": [],
            }
        )
        proposal = await proposals.propose_registration(
            paths, git, home, source, layout_root, credentials
        )
        document = api.proposal_to_json(proposal)

        assert document["commit"] == commit
        assert document["definition"]["repositories"][0]["url"] == primary_url
        lines = [
            line
            for line in log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert lines, "the proposal lists the primary URL's refs"
        assert all("ls-remote" in line for line in lines)
        assert not any("fetch" in line for line in lines)
        _assert_records_nothing(tmp_path, layout)


async def test_unsupported_missing_and_invalid_files_are_refused_and_record_nothing(
    tmp_path: Path,
) -> None:
    """Unusable definitions are refused naming the version, file or key."""
    _api, proposals = _load()
    api = _api

    root = tmp_path / "forge"
    root.mkdir()
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        primary = _serve_definition(
            tmp_path, _plain_definition(primary_url, f"{base}/second.git")
        )
        _publish(tmp_path, primary)
        log = tmp_path / "git.log"
        _ = log.write_text("", encoding="utf-8")
        paths, git, home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"

        async def _fetched_proposal(definition: bytes) -> Any:
            _ = (primary / "finecode-product.toml").write_bytes(definition)
            _ = forge.git(primary, "commit", "-qam", "rewrite")
            _publish(tmp_path, primary)
            source, layout_root, credentials = api.parse_propose_registration(
                _params(primary_url, layout)
            )
            return await proposals.propose_registration(
                paths, git, home, source, layout_root, credentials
            )

        with pytest.raises(HubRefusal) as format_info:
            await _fetched_proposal(
                b'format = 2\n[[repositories]]\npath = "."\n'
                b'url = "https://example.com/a.git"\n'
            )
        assert format_info.value.reason.value == "definition-format-unsupported"

        with pytest.raises(HubRefusal) as toml_info:
            await _fetched_proposal(b"format = [unclosed")
        assert toml_info.value.reason.value == "definition-invalid"

        source, layout_root, credentials = api.parse_propose_registration(
            {
                "source": {
                    "kind": "host-file",
                    "path": str(tmp_path / "absent.toml"),
                    "ref": None,
                },
                "layoutRoot": str(layout),
            }
        )
        with pytest.raises(HubRefusal) as missing_info:
            await proposals.propose_registration(
                paths, git, home, source, layout_root, credentials
            )
        assert missing_info.value.reason.value == "definition-invalid"
        _assert_records_nothing(tmp_path, layout)


async def test_url_outside_the_rule_is_refused_before_any_process(
    tmp_path: Path,
) -> None:
    """A URL outside the rule is refused before any process starts."""
    _api, proposals = _load()
    api = _api

    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    paths, git, home = _hub_and_paths(tmp_path, log, None)
    layout = tmp_path / "layout"
    marker = tmp_path / "MARKER"
    for url in [
        "ext::sh -c 'touch MARKER'",
        "file:///tmp/repo.git",
        "/local/path",
    ]:
        _ = log.write_text("", encoding="utf-8")
        with pytest.raises(HubRefusal) as exc_info:
            source, layout_root, credentials = api.parse_propose_registration(
                _params(url, layout)
            )
            await proposals.propose_registration(
                paths, git, home, source, layout_root, credentials
            )
        assert exc_info.value.reason.value == "url-refused", url
        assert exc_info.value.concerns.get("url") == url, url
        assert log.read_text(encoding="utf-8") == "", url
    assert not marker.exists()


async def test_primary_url_mismatch_is_refused(tmp_path: Path) -> None:
    """A fetched file naming another primary URL is refused."""
    _api, proposals = _load()
    api = _api

    root = tmp_path / "forge"
    root.mkdir()
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        _publish(
            tmp_path,
            _serve_definition(
                tmp_path, _plain_definition(f"{base}/other.git", f"{base}/second.git")
            ),
        )
        log = tmp_path / "git.log"
        _ = log.write_text("", encoding="utf-8")
        paths, git, home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        source, layout_root, credentials = api.parse_propose_registration(
            _params(primary_url, layout)
        )
        with pytest.raises(HubRefusal) as exc_info:
            await proposals.propose_registration(
                paths, git, home, source, layout_root, credentials
            )
        assert exc_info.value.reason.value == "definition-invalid"
        _assert_records_nothing(tmp_path, layout)


async def test_proposal_repository_is_removed_on_success_failure_and_cancel(
    tmp_path: Path,
) -> None:
    """The throwaway proposal repository never survives a proposal."""
    _api, proposals = _load()
    api = _api

    root = tmp_path / "forge"
    root.mkdir()
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        _publish(
            tmp_path,
            _serve_definition(
                tmp_path, _plain_definition(primary_url, f"{base}/second.git")
            ),
        )
        log = tmp_path / "git.log"
        _ = log.write_text("", encoding="utf-8")
        paths, git, home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"

        async def _propose() -> Any:
            source, layout_root, credentials = api.parse_propose_registration(
                _params(primary_url, layout)
            )
            return await proposals.propose_registration(
                paths, git, home, source, layout_root, credentials
            )

        proposals_dir = paths.repositories_dir / "proposals"
        await _propose()
        assert list(proposals_dir.iterdir()) == []

        stale = proposals_dir / "stale.git"
        stale.mkdir(parents=True)
        _ = (stale / "packed-refs").write_text("", encoding="utf-8")
        old = time.time() - 25 * 3600
        os.utime(stale, (old, old))
        os.utime(stale / "packed-refs", (old, old))
        await _propose()
        assert list(proposals_dir.iterdir()) == []

        with pytest.raises(HubRefusal):
            source, layout_root, credentials = api.parse_propose_registration(
                _params("ext::sh -c id", layout)
            )
            await proposals.propose_registration(
                paths, git, home, source, layout_root, credentials
            )
        assert list(proposals_dir.iterdir()) == []

        key, _public = forge.key_pair(tmp_path, "cancel-key")
        known_hosts = tmp_path / "known_hosts"
        _ = known_hosts.write_text("", encoding="utf-8")
        config = forge.write_config(
            tmp_path,
            "ssh-config",
            HostName="127.0.0.1",
            Port="1",
            User="git",
            IdentityFile=str(key),
            UserKnownHostsFile=str(known_hosts),
            IdentitiesOnly="yes",
        )

        async with _holding_server() as port:
            url = f"ssh://git@127.0.0.1:{port}/primary.git"
            source, layout_root, credentials = api.parse_propose_registration(
                {
                    "source": {"kind": "fetched", "url": url, "ref": None},
                    "layoutRoot": str(layout),
                    "credentials": [
                        {
                            "kind": "ssh-config",
                            "prefix": f"ssh://git@127.0.0.1:{port}/",
                            "value": str(config),
                        }
                    ],
                }
            )
            task = asyncio.ensure_future(
                proposals.propose_registration(
                    paths,
                    git,
                    home,
                    source,
                    layout_root,
                    credentials,
                    fetch_bounds=NetworkBounds(stall_s=30.0, total_s=120.0),
                )
            )
            deadline = time.monotonic() + 30.0
            while "fetch" not in log.read_text(encoding="utf-8"):
                assert time.monotonic() < deadline, "the fetch never started"
                await asyncio.sleep(0.1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert list(proposals_dir.iterdir()) == []


async def test_stalled_or_prompting_primary_fetch_fails_within_the_bound_naming_the_url(
    tmp_path: Path,
) -> None:
    """A stalled or prompting fetch fails within the bound naming the URL."""
    _api, proposals = _load()
    api = _api

    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    paths, git, home = _hub_and_paths(tmp_path, log, None)
    layout = tmp_path / "layout"
    bounds = NetworkBounds(stall_s=1.0, total_s=30.0)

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
        url = f"ssh://git@127.0.0.1:{port}/primary.git"
        source, layout_root, credentials = api.parse_propose_registration(
            {
                "source": {"kind": "fetched", "url": url, "ref": None},
                "layoutRoot": str(layout),
                "credentials": [
                    {
                        "kind": "ssh-config",
                        "prefix": f"ssh://git@127.0.0.1:{port}/",
                        "value": str(config),
                    }
                ],
            }
        )
        with pytest.raises(HubRefusal) as stall_info:
            await proposals.propose_registration(
                paths,
                git,
                home,
                source,
                layout_root,
                credentials,
                fetch_bounds=bounds,
            )
        assert stall_info.value.reason.value == "fetch-failed"
        assert stall_info.value.concerns.get("url") == url
        assert stall_info.value.concerns.get("repository") == "."
        assert stall_info.value.concerns.get("cause") == "stalled"

    root = tmp_path / "forge"
    root.mkdir()
    _publish(
        tmp_path,
        _serve_definition(
            tmp_path, _plain_definition("https://x/y.git", "https://x/z.git")
        ),
    )
    async with forge.https_server(root, tmp_path / "srv", public=False, good=None) as (
        base,
        cert,
    ):
        paths, git, home = _hub_and_paths(tmp_path, log, cert, wrapper_name="bin2")
        helper = forge.write_helper(tmp_path, "empty-helper", "exit 0")
        url = f"{base}/primary.git"
        source, layout_root, credentials = api.parse_propose_registration(
            {
                "source": {"kind": "fetched", "url": url, "ref": None},
                "layoutRoot": str(layout),
                "credentials": [
                    {
                        "kind": "credential-helper",
                        "prefix": f"{base}/",
                        "value": str(helper),
                    }
                ],
            }
        )
        with pytest.raises(HubRefusal) as prompt_info:
            await proposals.propose_registration(
                paths,
                git,
                home,
                source,
                layout_root,
                credentials,
                fetch_bounds=bounds,
            )
        assert prompt_info.value.reason.value == "fetch-failed"
        assert prompt_info.value.concerns.get("url") == url
        assert prompt_info.value.concerns.get("cause") == "prompt"


async def test_proposal_marks_existing_store_paths_and_their_owner(
    tmp_path: Path,
) -> None:
    """Existing store paths are shown with the product owning them."""
    _api, proposals = _load()
    api = _api

    root = tmp_path / "forge"
    root.mkdir()
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _plain_definition(primary_url, second_url)
        _publish(tmp_path, _serve_definition(tmp_path, definition))

        log = tmp_path / "git.log"
        _ = log.write_text("", encoding="utf-8")
        paths, git, home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        store = layout / ".shared" / "git" / "..git"
        store.mkdir(parents=True)

        parsed = parse_definition(definition)
        records.write_product_data(
            paths,
            "q",
            records.ProductData(
                format=1,
                product="q",
                layout_root=layout,
                source=records.Source(
                    kind=records.SourceKind.FETCHED,
                    url=primary_url,
                    path=None,
                    ref=None,
                ),
                commit="a" * 40,
                definition_digest="b" * 64,
                definition=parsed,
                credentials=(),
                templates_host_dir=None,
                stores=(
                    records.StoreRecord(
                        path=PurePosixPath("."),
                        url=parsed.repositories[0].url,
                        optional=False,
                        status=records.StoreStatus.PLACED,
                        reason=None,
                        store=store,
                        tips=None,
                    ),
                ),
                registered_at="2026-12-13T00:00:00+00:00",
                updated_at="2026-12-13T00:00:00+00:00",
            ),
        )

        host_file = tmp_path / "p.toml"
        _ = host_file.write_bytes(definition)
        source, layout_root, credentials = api.parse_propose_registration(
            {
                "source": {"kind": "host-file", "path": str(host_file), "ref": None},
                "layoutRoot": str(layout),
            }
        )
        proposal = await proposals.propose_registration(
            paths, git, home, source, layout_root, credentials
        )
        document = api.proposal_to_json(proposal)
        by_repo = {entry["repository"]: entry for entry in document["existingStores"]}
        assert by_repo["."]["ownedByProduct"] == "q"
        assert by_repo["."]["path"] == {"reported": True, "value": str(store)}
        assert by_repo["."]["state"] == "directory"
        assert by_repo["extensions/second"]["ownedByProduct"] is None
        assert by_repo["extensions/second"]["state"] == "absent"
