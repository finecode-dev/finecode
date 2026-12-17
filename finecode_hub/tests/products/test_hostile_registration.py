"""Hostile inputs: nothing runs, every refusal names its value.

A hostile definition (a setup command, an escaping template, an `ext::`
URL, a symlinked file), a hostile layout root (a symlinked shared git
directory, forged record files, a symlinked store path) and hostile
credential references change nothing outside the listed paths: no marker
appears anywhere and every refusal names the offending value.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import typing
from pathlib import Path

import pytest

from finecode_hub.paths import HubPaths, InstallIdentity
from finecode_hub.records import read_registry
from tests.support import forge
from tests.support.hub_cli import ThreadedServer, cli_json, short_state_dir

_SHORT_ROOTS: list[Path] = []


@pytest.fixture(autouse=True)
def _cleanup_short_dirs() -> typing.Iterator[None]:
    yield
    for base in _SHORT_ROOTS:
        shutil.rmtree(base, ignore_errors=True)
    _SHORT_ROOTS.clear()


def _paths_at(state_dir: Path) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity.of_prefix(state_dir),
    )


async def _propose(
    paths: HubPaths,
    server_command: list[str] | None,
    layout: Path,
    url: str | None,
    host_file: Path | None,
    extra: list[str] | None = None,
) -> tuple[int, list[typing.Any]]:
    argv = ["propose", "--layout-root", str(layout)]
    if url is not None:
        argv.extend(["--url", url])
    else:
        assert host_file is not None
        argv.extend(["--file", str(host_file)])
    argv.extend(extra or [])
    return await cli_json(argv, paths, server_command)


def _write_definition(
    tmp_path: Path, name: str, text: bytes, *, symlink: bool = False
) -> Path:
    path = tmp_path / name
    if symlink:
        target = tmp_path / f"{name}.real"
        _ = target.write_bytes(text)
        path.symlink_to(target)
        return path
    _ = path.write_bytes(text)
    return path


async def test_hostile_definition_never_runs_and_names_its_value(
    tmp_path: Path,
) -> None:
    """A hostile definition is shown or refused, never run, never recorded."""
    # The shown case needs a real primary URL: the host-file flow lists
    # its refs after parsing. The refused cases never reach the network.
    key, public = forge.key_pair(tmp_path, "hostile-key")
    root = tmp_path / "forge"
    root.mkdir()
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
        primary = forge.init_repo(tmp_path / "primary")
        _ = forge.git(primary, "config", "user.name", "Test")
        _ = forge.git(primary, "config", "user.email", "test@example.com")
        _ = forge.git(primary, "config", "commit.gpgsign", "false")
        _ = (primary / "seed.txt").write_text("seed\n", encoding="utf-8")
        _ = forge.git(primary, "add", "-A")
        _ = forge.git(primary, "commit", "-q", "-m", "seed")
        _ = forge.git(
            tmp_path, "clone", "-q", "--bare", str(primary), str(root / "primary.git")
        )
        credential = f"ssh-config:{prefix}={config}"
        paths = _paths_at(short_state_dir(_SHORT_ROOTS, "state"))
        with ThreadedServer(paths):
            marker = tmp_path / "MARKER"
            layout = tmp_path / "layout"

            # A setup command is data: shown, never run, nothing recorded.
            demanding = _write_definition(
                tmp_path,
                "setup.toml",
                (
                    "format = 1\n"
                    'setup = [["sh", "-c", "touch MARKER"]]\n'
                    "[[repositories]]\n"
                    'path = "."\n'
                    f'url = "{prefix}{root}/primary.git"\n'
                    "[container]\n"
                    'image = "example.invalid/hub-test:1"\n'
                ).encode(),
            )
            code, documents = await _propose(
                paths, None, layout, None, demanding, ["--credential", credential]
            )
            assert code == 0
            assert documents[0]["definition"]["setup"] == [["sh", "-c", "touch MARKER"]]
            assert not marker.exists()
            assert not (tmp_path / "state" / "products").exists()
            assert not layout.exists()

            # An escaping template is refused naming the templates key.
            code, documents = await _propose(
                paths,
                None,
                layout,
                None,
                _write_definition(
                    tmp_path,
                    "escape.toml",
                    b"format = 1\n"
                    b'templates = [".."]\n'
                    b"[[repositories]]\n"
                    b'path = "."\n'
                    b'url = "https://example.com/primary.git"\n',
                ),
            )
            assert code == 1
            assert documents[0]["reason"] == "definition-invalid"
            assert not marker.exists()

            # An ext:: URL is refused naming it before any git process starts.
            hostile_url = "ext::sh -c 'touch MARKER'"
            code, documents = await _propose(paths, None, layout, hostile_url, None)
            assert code == 1
            assert documents[0]["reason"] == "url-refused"
            assert documents[0]["concerns"]["url"] == hostile_url
            assert not marker.exists()
            assert not (tmp_path / "MARKER").exists()

            # A symlinked definition file is refused naming its path.
            linked = _write_definition(
                tmp_path,
                "linked.toml",
                b"format = 1\n"
                b"[[repositories]]\n"
                b'path = "."\n'
                b'url = "https://example.com/primary.git"\n',
                symlink=True,
            )
            code, documents = await _propose(paths, None, layout, None, linked)
            assert code == 1
            assert documents[0]["reason"] == "definition-invalid"
            assert str(linked) in json.dumps(documents[0])
            assert not marker.exists()

            # A local path URL never runs a marker command either.
            code, documents = await _propose(
                paths, None, layout, "file:///tmp/repo.git", None
            )
            assert code == 1
            assert documents[0]["reason"] == "url-refused"
            assert not marker.exists()


async def test_hostile_layout_root_is_shown_or_refused_and_untouched(
    tmp_path: Path,
) -> None:
    """A hostile layout root changes nothing outside the listed paths."""
    key, public = forge.key_pair(tmp_path, "client-key")
    root = tmp_path / "forge"
    root.mkdir()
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
        primary = forge.init_repo(tmp_path / "primary")
        _ = forge.git(primary, "config", "user.name", "Test")
        _ = forge.git(primary, "config", "user.email", "test@example.com")
        _ = forge.git(primary, "config", "commit.gpgsign", "false")
        definition = (
            "format = 1\n"
            'templates = ["templates/personal"]\n'
            "\n"
            "[[repositories]]\n"
            'path = "."\n'
            f'url = "{prefix}{root}/primary.git"\n'
            "\n"
            "[[repositories]]\n"
            'path = "extensions/second"\n'
            f'url = "{prefix}{root}/second.git"\n'
            "optional = true\n"
            "[container]\n"
            'image = "example.invalid/hub-test:1"\n'
        ).encode()
        personal = primary / "templates" / "personal"
        personal.mkdir(parents=True, exist_ok=True)
        _ = (personal / "owner.toml").write_text("owner = true\n", encoding="utf-8")
        _ = (primary / "finecode-product.toml").write_bytes(definition)
        _ = forge.git(primary, "add", "-A")
        _ = forge.git(primary, "commit", "-q", "-m", "product")
        second = forge.init_repo(tmp_path / "second")
        _ = forge.git(second, "config", "user.name", "Test")
        _ = forge.git(second, "config", "user.email", "test@example.com")
        _ = forge.git(second, "config", "commit.gpgsign", "false")
        _ = (second / "lib.txt").write_text("second\n", encoding="utf-8")
        _ = forge.git(second, "add", "-A")
        _ = forge.git(second, "commit", "-q", "-m", "second")
        _ = forge.git(
            tmp_path, "clone", "-q", "--bare", str(primary), str(root / "primary.git")
        )
        _ = forge.git(
            tmp_path, "clone", "-q", "--bare", str(second), str(root / "second.git")
        )

        paths = _paths_at(short_state_dir(_SHORT_ROOTS, "state"))
        with ThreadedServer(paths):
            layout = tmp_path / "layout"
            credential = f"ssh-config:{prefix}={config}"

            # Forged record files are only shown, marked reported.
            personal_dir = layout / ".shared" / "personal" / "finecode"
            personal_dir.mkdir(parents=True)
            _ = (personal_dir / "completeness.json").write_text(
                '{"forged": true}', encoding="utf-8"
            )
            ownership_dir = layout / ".shared" / "git"
            ownership_dir.mkdir(parents=True)
            _ = (ownership_dir / "ownership.json").write_text(
                '{"forged": true}', encoding="utf-8"
            )
            code, documents = await cli_json(
                ["propose-layout", "p", "--layout-root", str(layout)], paths, None
            )
            assert code == 0
            assert documents[0]["completeness"]["reported"] is True
            assert documents[0]["ownership"]["reported"] is True

            assert "p" not in read_registry(paths.registry_path).products

            # A symlinked shared git directory leaves the target untouched.
            outside = tmp_path / "outside"
            outside.mkdir()
            marker = outside / "marker.txt"
            _ = marker.write_text("untouched\n", encoding="utf-8")
            shutil.rmtree(layout / ".shared")
            (layout / ".shared").symlink_to(outside, target_is_directory=True)
            code, documents = await cli_json(
                ["propose-layout", "p", "--layout-root", str(layout)], paths, None
            )
            assert code == 0
            assert marker.read_text(encoding="utf-8") == "untouched\n"
            assert list(outside.iterdir()) == [marker]

            # A symlinked store path is shown, then refused when confirmed.
            shutil.rmtree(layout)
            layout.mkdir()
            existing = layout / ".shared" / "git" / "extensions" / "second.git"
            existing.parent.mkdir(parents=True)
            os.symlink(outside, existing)
            code, documents = await cli_json(
                [
                    "propose",
                    "--url",
                    f"{prefix}{root}/primary.git",
                    "--layout-root",
                    str(layout),
                    "--credential",
                    credential,
                ],
                paths,
                None,
            )
            assert code == 0
            by_repo = {
                entry["repository"]: entry for entry in documents[0]["existingStores"]
            }
            assert by_repo["extensions/second"]["state"] == "symlink"
            assert marker.read_text(encoding="utf-8") == "untouched\n"

            digest = hashlib.sha256(definition).hexdigest()
            code, documents = await cli_json(
                [
                    "register",
                    "hostile",
                    "--url",
                    f"{prefix}{root}/primary.git",
                    "--layout-root",
                    str(layout),
                    "--credential",
                    credential,
                    "--use-existing-store",
                    "extensions/second",
                    "--confirm-digest",
                    digest,
                ],
                paths,
                None,
            )
            assert code == 1
            assert len(documents) == 2
            refusal = documents[1]
            assert refusal["reason"] == "store-conflict"
            assert refusal["concerns"]["repository"] == "extensions/second"
            assert marker.read_text(encoding="utf-8") == "untouched\n"


async def test_hostile_credential_reference_under_the_layout_root_is_refused(
    tmp_path: Path,
) -> None:
    """A credential reference under the layout root is refused naming it."""
    paths = _paths_at(short_state_dir(_SHORT_ROOTS, "state"))
    with ThreadedServer(paths):
        layout = tmp_path / "layout"
        planted = layout / "planted-key"
        planted.parent.mkdir(parents=True, exist_ok=True)
        _ = planted.write_text("secret\n", encoding="utf-8")
        code, documents = await cli_json(
            [
                "propose",
                "--url",
                "https://example.com/primary.git",
                "--layout-root",
                str(layout),
                "--credential",
                f"ssh-key:ssh://git@example.com/={planted}",
            ],
            paths,
            None,
        )
        assert code == 1
        assert documents[0]["reason"] == "credential-refused"
        assert documents[0]["concerns"]["path"] == str(planted)
