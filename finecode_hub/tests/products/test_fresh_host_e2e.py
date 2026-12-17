"""Fresh-host end to end: propose, register, reconfirm, unregister, again.

With no state directory and no layout root, the CLI proposes, confirms by
digest and registers a product over ssh and over https; a re-confirmation
retries the missing optional repository once the remote serves it, and the
product unregisters and registers again. An ssh run with only a key
reference fails `unknown-host-key` naming the host (c19 (2)).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import typing
from pathlib import Path

import pytest

from finecode_hub import __version__ as _HUB_VERSION
from finecode_hub import catalogue, cli
from finecode_hub.client import ensure_server
from finecode_hub.paths import HubPaths, InstallIdentity, server_environment
from tests.support import forge
from tests.support.definitions import CONTAINER_TABLE
from tests.support.hub_cli import ThreadedServer, cli_json, short_state_dir

_SHORT_ROOTS: list[Path] = []


@pytest.fixture(autouse=True)
def _cleanup_short_dirs() -> typing.Iterator[None]:
    yield
    for base in _SHORT_ROOTS:
        shutil.rmtree(base, ignore_errors=True)
    _SHORT_ROOTS.clear()


def _short_state_dir(name: str) -> Path:
    base = Path(tempfile.mkdtemp(prefix="hubp-"))
    _SHORT_ROOTS.append(base)
    return base / name


def _paths_at(state_dir: Path) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity.of_prefix(state_dir),
    )


async def _cli_main(
    argv: list[str], paths: HubPaths, server_command: list[str] | None
) -> int:
    """Run the CLI off the test loop so the forge keeps serving."""
    return await asyncio.to_thread(
        cli.main, argv, paths=paths, server_command=server_command
    )


async def _cli_json(
    argv: list[str], paths: HubPaths, server_command: list[str] | None
) -> tuple[int, list[typing.Any]]:
    """Run the CLI with `--json`, returning exit code and output documents."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = await _cli_main([*argv, "--json"], paths, server_command)
    return code, [json.loads(line) for line in out.getvalue().splitlines()]


def _definition(primary_url: str, second_url: str) -> bytes:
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
        "optional = true\n"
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


def _serve_second(tmp_path: Path) -> Path:
    second = forge.init_repo(tmp_path / "second")
    _ = forge.git(second, "config", "user.name", "Test")
    _ = forge.git(second, "config", "user.email", "test@example.com")
    _ = forge.git(second, "config", "commit.gpgsign", "false")
    _ = (second / "lib.txt").write_text("second\n", encoding="utf-8")
    _ = forge.git(second, "add", "-A")
    _ = forge.git(second, "commit", "-q", "-m", "second")
    return second


def _publish(tmp_path: Path, primary: Path, second: Path | None = None) -> None:
    for source, repo_name in ((primary, "primary.git"),):
        target = tmp_path / "forge" / repo_name
        shutil.rmtree(target, ignore_errors=True)
        _ = forge.git(tmp_path, "clone", "-q", "--bare", str(source), str(target))
    if second is not None:
        target = tmp_path / "forge" / "second.git"
        shutil.rmtree(target, ignore_errors=True)
        _ = forge.git(tmp_path, "clone", "-q", "--bare", str(second), str(target))


async def _e2e_over_ssh(tmp_path: Path) -> None:
    key, public = forge.key_pair(tmp_path, "client-key")
    root = tmp_path / "forge"
    root.mkdir(parents=True, exist_ok=True)
    async with forge.ssh_server(root, authorized=[public]) as (
        port,
        host_key,
    ):
        known_hosts = tmp_path / "known_hosts"
        _ = known_hosts.write_text(f"[127.0.0.1]:{port} {host_key}\n", encoding="utf-8")
        config = forge.write_config(
            tmp_path,
            "ssh-config",
            HostName="127.0.0.1",
            Port=str(port),
            User="git",
            IdentityFile=str(key),
            UserKnownHostsFile=str(known_hosts),
            IdentitiesOnly="yes",
        )
        prefix = f"ssh://git@127.0.0.1:{port}/"
        primary = _serve_primary(
            tmp_path,
            _definition(f"{prefix}{root}/primary.git", f"{prefix}{root}/absent.git"),
        )
        _publish(tmp_path, primary)
        paths = _paths_at(_short_state_dir("state"))
        server_command = [sys.executable, "-m", "finecode_hub.server"]
        layout = tmp_path / "layout"
        credential = f"ssh-config:{prefix}={config}"
        # Pin the spawned server from the test loop for the whole end to end.
        # Each CLI call below runs in a worker thread; a server spawned there is
        # liable to be killed when that worker's loop drops the subprocess
        # transport, so the first client holds the transport (and the server)
        # alive here while the CLI reuses it through `_try_connect`.
        pinned = await ensure_server(
            paths, release=_HUB_VERSION, server_command=server_command
        )
        try:
            # A key reference alone fails `unknown-host-key` naming the host.
            failing = io.StringIO()
            with contextlib.redirect_stdout(failing):
                code = await _cli_main(
                    [
                        "propose",
                        "--url",
                        f"{prefix}{root}/primary.git",
                        "--layout-root",
                        str(tmp_path / "elsewhere"),
                        "--credential",
                        f"ssh-key:{prefix}={key}",
                        "--json",
                    ],
                    paths,
                    server_command,
                )
            assert code == 1
            refusal = json.loads(failing.getvalue())
            assert refusal["reason"] == "fetch-failed"
            assert refusal["concerns"]["cause"] == "unknown-host-key"
            assert refusal["concerns"]["url"] == f"{prefix}{root}/primary.git"

            definition = _definition(
                f"{prefix}{root}/primary.git", f"{prefix}{root}/second.git"
            )
            _ = (primary / "finecode-product.toml").write_bytes(definition)
            _ = forge.git(primary, "commit", "-qam", "second")
            _publish(tmp_path, primary)

            digest = hashlib.sha256(definition).hexdigest()

            (proposal_doc,) = await _checked_json(
                paths,
                server_command,
                [
                    "propose",
                    "--url",
                    f"{prefix}{root}/primary.git",
                    "--layout-root",
                    str(layout),
                    "--credential",
                    credential,
                ],
            )
            assert proposal_doc["commit"]
            assert proposal_doc["definitionDigest"] == digest

            register_docs = await _checked_json(
                paths,
                server_command,
                [
                    "register",
                    "p",
                    "--url",
                    f"{prefix}{root}/primary.git",
                    "--layout-root",
                    str(layout),
                    "--credential",
                    credential,
                    "--confirm-digest",
                    digest,
                ],
            )
            assert len(register_docs) == 2
            assert {entry["repository"] for entry in register_docs[1]["stores"]} == {
                ".",
                "extensions/second",
            }
            await _checked_json(paths, server_command, ["range", "p", ">=0.0"])

            (status_doc,) = await _checked_json(paths, server_command, ["status"])
            by_name = {view["name"]: view for view in status_doc["products"]}
            assert by_name["p"]["ownedHere"] is True

            # The optional repository, missing until now, is retried and stored.
            second = _serve_second(tmp_path)
            _publish(tmp_path, primary, second)
            reconfirm_docs = await _checked_json(
                paths,
                server_command,
                [
                    "reconfirm",
                    "p",
                    "--url",
                    f"{prefix}{root}/primary.git",
                    "--layout-root",
                    str(layout),
                    "--credential",
                    credential,
                    "--confirm-digest",
                    digest,
                ],
            )
            assert {entry["repository"] for entry in reconfirm_docs[1]["stores"]} == {
                ".",
                "extensions/second",
            }
            assert all(
                entry["status"] == "placed" for entry in reconfirm_docs[1]["stores"]
            )

            (unregister_doc,) = await _checked_json(
                paths, server_command, ["unregister", "p"]
            )
            assert set(unregister_doc["removed"]) == {"product-record", "repositories"}

            again_docs = await _checked_json(
                paths,
                server_command,
                [
                    "register",
                    "p",
                    "--url",
                    f"{prefix}{root}/primary.git",
                    "--layout-root",
                    str(layout),
                    "--credential",
                    credential,
                    "--confirm-digest",
                    digest,
                ],
            )
            assert again_docs[1]["commit"] == register_docs[1]["commit"]
        finally:
            await pinned.close()


async def _checked_json(
    paths: HubPaths, server_command: list[str] | None, argv: list[str]
) -> list[typing.Any]:
    code, documents = await _cli_json(argv, paths, server_command)
    assert code == 0, argv
    assert documents, argv
    return documents


async def _e2e_over_https(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:

    root = tmp_path / "forge"
    root.mkdir()
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary = _serve_primary(
            tmp_path, _definition(f"{base}/primary.git", f"{base}/absent.git")
        )
        _publish(tmp_path, primary)
        log = tmp_path / "git.log"
        _ = log.write_text("", encoding="utf-8")
        wrapper = forge.git_wrapper(tmp_path, "https-bin", str(log), cert)
        paths = _paths_at(_short_state_dir("state"))
        base_env = server_environment(paths)
        patched = dict(base_env)
        patched["PATH"] = os.pathsep.join([str(wrapper), base_env["PATH"]])

        def _patched_environment(_paths: HubPaths) -> dict[str, str]:
            return dict(patched)

        monkeypatch.setattr(catalogue, "server_environment", _patched_environment)
        layout = tmp_path / "layout"

        definition = _definition(f"{base}/primary.git", f"{base}/second.git")
        _ = (primary / "finecode-product.toml").write_bytes(definition)
        _ = forge.git(primary, "commit", "-qam", "second")
        _publish(tmp_path, primary)

        digest = hashlib.sha256(definition).hexdigest()

        with ThreadedServer(paths):
            (proposal_doc,) = await _checked_json(
                paths,
                None,
                [
                    "propose",
                    "--url",
                    f"{base}/primary.git",
                    "--layout-root",
                    str(layout),
                ],
            )
            assert proposal_doc["definitionDigest"] == digest

            register_docs = await _checked_json(
                paths,
                None,
                [
                    "register",
                    "p",
                    "--url",
                    f"{base}/primary.git",
                    "--layout-root",
                    str(layout),
                    "--confirm-digest",
                    digest,
                ],
            )
            assert {entry["repository"] for entry in register_docs[1]["stores"]} == {
                ".",
                "extensions/second",
            }
            await _checked_json(paths, None, ["range", "p", ">=0.0"])

            (status_doc,) = await _checked_json(paths, None, ["status"])
            by_name = {view["name"]: view for view in status_doc["products"]}
            assert by_name["p"]["ownedHere"] is True

            second = _serve_second(tmp_path)
            _publish(tmp_path, primary, second)
            reconfirm_docs = await _checked_json(
                paths,
                None,
                [
                    "reconfirm",
                    "p",
                    "--url",
                    f"{base}/primary.git",
                    "--layout-root",
                    str(layout),
                    "--confirm-digest",
                    digest,
                ],
            )
            assert all(
                entry["status"] == "placed" for entry in reconfirm_docs[1]["stores"]
            )

            (unregister_doc,) = await _checked_json(paths, None, ["unregister", "p"])
            assert set(unregister_doc["removed"]) == {"product-record", "repositories"}

            again_docs = await _checked_json(
                paths,
                None,
                [
                    "register",
                    "p",
                    "--url",
                    f"{base}/primary.git",
                    "--layout-root",
                    str(layout),
                    "--confirm-digest",
                    digest,
                ],
            )
            assert again_docs[1]["commit"] == register_docs[1]["commit"]


async def test_fresh_host_e2e_over_ssh(tmp_path: Path) -> None:
    """A fresh host registers, reconfirms, unregisters and registers again."""
    await _e2e_over_ssh(tmp_path)


async def test_fresh_host_e2e_over_https(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same end to end over https with a trusted test CA."""
    await _e2e_over_https(tmp_path, monkeypatch)


async def test_every_refusal_names_only_the_registered_product(
    tmp_path: Path,
) -> None:
    """With one product registered, every refusal concerns only that product.

    No refusal names a second product: each names `p` or no product at all.
    """

    key, public = forge.key_pair(tmp_path, "scope-key")
    root = tmp_path / "forge"
    root.mkdir(parents=True, exist_ok=True)
    async with forge.ssh_server(root, authorized=[public]) as (port, host_key):
        known_hosts = tmp_path / "known_hosts"
        _ = known_hosts.write_text(f"[127.0.0.1]:{port} {host_key}\n", encoding="utf-8")
        config = forge.write_config(
            tmp_path,
            "ssh-config",
            HostName="127.0.0.1",
            Port=str(port),
            User="git",
            IdentityFile=str(key),
            UserKnownHostsFile=str(known_hosts),
            IdentitiesOnly="yes",
        )
        prefix = f"ssh://git@127.0.0.1:{port}/"
        url = f"{prefix}{root}/primary.git"
        definition = _definition(url, f"{prefix}{root}/second.git")
        primary = _serve_primary(tmp_path, definition)
        _ = forge.git(
            tmp_path, "clone", "-q", "--bare", str(primary), str(root / "primary.git")
        )
        second = _serve_second(tmp_path)
        _ = forge.git(
            tmp_path, "clone", "-q", "--bare", str(second), str(root / "second.git")
        )

        digest = hashlib.sha256(definition).hexdigest()
        paths = _paths_at(short_state_dir(_SHORT_ROOTS, "state"))
        layout = tmp_path / "layout"
        credential = f"ssh-config:{prefix}={config}"
        other_layout = tmp_path / "elsewhere"
        with ThreadedServer(paths):
            code, _ = await cli_json(
                [
                    "register",
                    "p",
                    "--url",
                    url,
                    "--layout-root",
                    str(layout),
                    "--credential",
                    credential,
                    "--confirm-digest",
                    digest,
                ],
                paths,
                None,
            )
            assert code == 0
            code, _ = await cli_json(["range", "p", ">=0.0"], paths, None)
            assert code == 0

            refusals: list[typing.Any] = []

            async def _refusal(argv: list[str]) -> typing.Any:
                code, documents = await cli_json(argv, paths, None)
                assert code == 1, argv
                # `register` prints the proposal before the refusal.
                found = [doc for doc in documents if "reason" in doc]
                assert len(found) == 1, argv
                refusals.append(found[0])
                return found[0]

            # Registering again names the registered product.
            await _refusal(
                [
                    "register",
                    "p",
                    "--url",
                    url,
                    "--layout-root",
                    str(layout),
                    "--credential",
                    credential,
                    "--confirm-digest",
                    digest,
                ]
            )
            # A hostile URL names the URL and no product.
            await _refusal(
                [
                    "propose",
                    "--url",
                    "ext::sh -c 'touch MARKER'",
                    "--layout-root",
                    str(other_layout),
                ]
            )
            # A credential under the layout root names its path.
            planted = layout / "planted-key"
            _ = planted.write_text("secret\n", encoding="utf-8")
            await _refusal(
                [
                    "credentials",
                    "p",
                    "--credential",
                    f"ssh-key:{prefix}={planted}",
                ]
            )
            # A bad specifier names its key.
            await _refusal(["range", "p", "!!!"])
            # Another layout root names both paths.
            await _refusal(["propose-layout", "p", "--layout-root", str(other_layout)])

            assert refusals, "expected at least one refusal"
            for refusal in refusals:
                text = json.dumps(refusal)
                assert '"q"' not in text, refusal
                concerns = refusal.get("concerns", {})
                if "product" in concerns:
                    assert concerns["product"] == "p", refusal


async def test_same_host_move_is_followed_by_registering_again(
    tmp_path: Path,
) -> None:
    """After a same-host move, the old path is reported and the new one registers.

    Registering at one layout root, renaming it, then proposing at the new
    path refuses with a mismatch naming both paths and writes nothing under
    the new path; unregistering and registering again at the new path
    succeeds.
    """

    key, public = forge.key_pair(tmp_path, "move-key")
    root = tmp_path / "forge"
    root.mkdir(parents=True, exist_ok=True)
    async with forge.ssh_server(root, authorized=[public]) as (port, host_key):
        known_hosts = tmp_path / "known_hosts"
        _ = known_hosts.write_text(f"[127.0.0.1]:{port} {host_key}\n", encoding="utf-8")
        config = forge.write_config(
            tmp_path,
            "ssh-config",
            HostName="127.0.0.1",
            Port=str(port),
            User="git",
            IdentityFile=str(key),
            UserKnownHostsFile=str(known_hosts),
            IdentitiesOnly="yes",
        )
        prefix = f"ssh://git@127.0.0.1:{port}/"
        url = f"{prefix}{root}/primary.git"
        definition = _definition(url, f"{prefix}{root}/second.git")
        primary = _serve_primary(tmp_path, definition)
        _ = forge.git(
            tmp_path, "clone", "-q", "--bare", str(primary), str(root / "primary.git")
        )
        second = _serve_second(tmp_path)
        _ = forge.git(
            tmp_path, "clone", "-q", "--bare", str(second), str(root / "second.git")
        )

        digest = hashlib.sha256(definition).hexdigest()
        paths = _paths_at(short_state_dir(_SHORT_ROOTS, "state"))
        old_layout = tmp_path / "old-layout"
        new_layout = tmp_path / "new-layout"
        credential = f"ssh-config:{prefix}={config}"
        with ThreadedServer(paths):
            code, _ = await cli_json(
                [
                    "register",
                    "p",
                    "--url",
                    url,
                    "--layout-root",
                    str(old_layout),
                    "--credential",
                    credential,
                    "--confirm-digest",
                    digest,
                ],
                paths,
                None,
            )
            assert code == 0
            os.rename(old_layout, new_layout)

            before = sorted(
                entry.relative_to(new_layout).as_posix()
                for entry in new_layout.rglob("*")
            )
            code, documents = await cli_json(
                ["propose-layout", "p", "--layout-root", str(new_layout)],
                paths,
                None,
            )
            assert code == 1, documents
            assert documents[0]["reason"] == "layout-root-mismatch"
            assert documents[0]["concerns"]["layoutRoot"] == str(new_layout)
            assert documents[0]["concerns"]["otherPath"] == str(old_layout)
            after = sorted(
                entry.relative_to(new_layout).as_posix()
                for entry in new_layout.rglob("*")
            )
            assert after == before

            code, _ = await cli_json(["unregister", "p"], paths, None)
            assert code == 0
            code, register_docs = await cli_json(
                [
                    "register",
                    "p",
                    "--url",
                    url,
                    "--layout-root",
                    str(new_layout),
                    "--credential",
                    credential,
                    "--use-existing-store",
                    ".",
                    "--use-existing-store",
                    "extensions/second",
                    "--confirm-digest",
                    digest,
                ],
                paths,
                None,
            )
            assert code == 0, register_docs
            by_repo = {
                entry["repository"]: entry for entry in register_docs[1]["stores"]
            }
            assert by_repo["."]["status"] == "existing"
            assert by_repo["extensions/second"]["status"] == "existing"
