"""Supplying the personal layer: host root first, then published templates."""

from __future__ import annotations

import os
import typing
from pathlib import Path

import pytest
from finecode_jsonrpc import JsonObject

from finecode_hub.create.roots import ProtectedPaths
from finecode_hub.create.supply import SuppliedLayer, supply_layer
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.limits import Budget
from finecode_hub.products.definition import (
    MAX_TEMPLATE_BYTES,
    ProductDefinition,
    parse_definition,
)
from tests.support import forge


def _repo(tmp_path: Path, name: str, files: dict[str, bytes]) -> tuple[Path, str]:
    repo = forge.init_repo(tmp_path / name)
    for relative, data in files.items():
        target = repo / relative
        _ = target.parent.mkdir(parents=True, exist_ok=True)
        _ = target.write_bytes(data)
    _ = forge.git(repo, "add", "-A")
    _ = forge.git(repo, "commit", "-q", "-m", "files")
    commit = forge.git(repo, "rev-parse", "HEAD").decode().strip()
    return repo, commit


def _definition(extra: str) -> ProductDefinition:
    return parse_definition(
        (
            "format = 1\n"
            + extra
            + '\n[[repositories]]\npath = "."\nurl = "git@example.com:finecode/finecode.git"\n'
            '[[repositories]]\npath = "extensions/missing"\nurl = "git@example.com:finecode/missing.git"\noptional = true\n'
            '\n[container]\nimage = "example.invalid/hub-test:1"\n'
        ).encode()
    )


def _protected(tmp_path: Path) -> ProtectedPaths:
    return ProtectedPaths(
        layout_root=tmp_path / "L",
        state_dir=tmp_path / "state",
        endpoints_root=tmp_path / "endpoints",
    )


def _supply(
    definition: ProductDefinition,
    host: Path | None,
    repo: Path,
    commit: str,
    tmp_path: Path,
) -> SuppliedLayer:
    return supply_layer(
        definition,
        host_dir=host,
        primary_repo=repo / ".git",
        commit=commit,
        protected=_protected(tmp_path),
        mountinfo="",
        budget=Budget(60.0),
    )


def test_host_root_first_then_templates_in_order(tmp_path: Path) -> None:
    """The host root supplies first, then each template in order.

    The first root holding an entry supplies it byte for byte; a file
    the host lacks comes from the first template that has it, and the
    personal files precede the home files in the layer.
    """
    repo, commit = _repo(
        tmp_path,
        "repo",
        {
            "templates/personal/source/.env": b"first\n",
            "templates/personal/source/finecode-user.toml": b"first-user\n",
            "templates/second/source/finecode-user.toml": b"second-user\n",
            "templates/second/source/.env": b"second\n",
        },
    )
    host = tmp_path / "host"
    _ = (host / "source").mkdir(parents=True)
    _ = (host / "source" / ".env").write_bytes(b"host\n")
    definition = _definition(
        'personal_files = [".env", "finecode-user.toml"]\ntemplates = ["templates/personal", "templates/second"]'
    )
    layer = _supply(definition, host, repo, commit, tmp_path)
    files = layer.files
    assert [(f.path.as_posix(), f.data, f.from_host) for f in files] == [
        (".env", b"host\n", True),
        ("finecode-user.toml", b"first-user\n", False),
    ]
    assert files[0].root == str(host)
    assert files[1].root == "templates/personal"


def test_unlisted_files_are_not_supplied_and_content_is_not_inspected(
    tmp_path: Path,
) -> None:
    """Only listed files are supplied, and their bytes are never inspected.

    An unlisted file in a root is never copied, and listed content
    that looks like a template or a secret passes through unchanged.
    """
    payload = b"{workspace}\nTOKEN=looks-secret-but-is-user-data\n"
    repo, commit = _repo(
        tmp_path,
        "repo",
        {
            "templates/personal/source/.env": payload,
            "templates/personal/source/unlisted.txt": b"skip\n",
        },
    )
    definition = _definition(
        'personal_files = [".env"]\ntemplates = ["templates/personal"]'
    )
    layer = _supply(definition, None, repo, commit, tmp_path)
    files = layer.files
    assert [f.path.as_posix() for f in files] == [".env"]
    assert files[0].data == payload


def test_unsupplied_cases_name_the_file_and_cause(tmp_path: Path) -> None:
    """Each unsupplied shape refuses naming file, list and cause.

    No root, a symlink, a directory, a fifo, an unreadable or
    over-bound file, or unmergeable settings refuse at the first root
    holding an entry; a later root is never used instead.
    """
    definition = _definition(
        'personal_files = [".env"]\ntemplates = ["templates/personal"]'
    )

    def refused(
        host: Path | None,
        repo: Path,
        commit: str,
        definition: ProductDefinition = definition,
    ) -> HubRefusal:
        with pytest.raises(HubRefusal) as exc_info:
            _ = _supply(definition, host, repo, commit, tmp_path)
        assert exc_info.value.reason is ReasonName.FILE_UNSUPPLIED
        return exc_info.value

    repo, commit = _repo(tmp_path, "r1", {"templates/personal/source/other": b"x\n"})
    refusal = refused(None, repo, commit)
    assert refusal.concerns.get("fileList") == "personal_files"
    assert refusal.concerns.get("path") == ".env"
    assert refusal.concerns.get("cause") == "no-root"
    assert "root" not in refusal.concerns

    repo, commit = _repo(
        tmp_path, "r2", {"templates/personal/source/.env": b"template\n"}
    )
    host = tmp_path / "h2"
    _ = (host / "source").mkdir(parents=True)
    _ = (host / "source" / ".env").symlink_to(host / "source" / "target")
    refusal = refused(host, repo, commit)
    assert refusal.concerns.get("cause") == "symlink"
    assert refusal.concerns.get("root") == str(host)

    host = tmp_path / "h3"
    _ = (host / "source" / ".env").mkdir(parents=True)
    refusal = refused(host, repo, commit)
    assert refusal.concerns.get("cause") == "not-regular-file"

    host = tmp_path / "h4"
    _ = (host / "source").mkdir(parents=True)
    _ = os.mkfifo(host / "source" / ".env")
    refusal = refused(host, repo, commit)
    assert refusal.concerns.get("cause") == "not-regular-file"

    host = tmp_path / "h5"
    _ = (host / "source").mkdir(parents=True)
    target = host / "source" / ".env"
    _ = target.write_bytes(b"x\n")
    _ = target.chmod(0o000)
    refusal = refused(host, repo, commit)
    assert refusal.concerns.get("cause") == "unreadable"
    _ = target.chmod(0o644)

    host = tmp_path / "h6"
    _ = (host / "source").mkdir(parents=True)
    _ = (host / "source" / ".env").write_bytes(b"x" * (MAX_TEMPLATE_BYTES + 1))
    refusal = refused(host, repo, commit)
    assert refusal.concerns.get("cause") == "too-large"
    assert refusal.concerns.get("limit") == MAX_TEMPLATE_BYTES

    host = tmp_path / "h7"
    _ = (host / "home" / ".claude").mkdir(parents=True)
    _ = (host / "home" / ".claude" / "settings.json").write_bytes(b"[1]\n")
    home_definition = _definition(
        'home_files = [".claude/settings.json"]\ntemplates = ["templates/personal"]'
    )
    refusal = refused(host, repo, commit, home_definition)
    assert refusal.concerns.get("fileList") == "home_files"
    assert refusal.concerns.get("path") == ".claude/settings.json"
    assert refusal.concerns.get("cause") == "not-mergeable"

    host = tmp_path / "h8"
    _ = (host / "home" / ".codex").mkdir(parents=True)
    _ = (host / "home" / ".codex" / "config.toml").write_bytes(b"not = [toml\n")
    codex_definition = _definition(
        'home_files = [".codex/config.toml"]\ntemplates = ["templates/personal"]'
    )
    refusal = refused(host, repo, commit, codex_definition)
    assert refusal.concerns.get("cause") == "not-mergeable"


def test_personal_file_under_a_missing_repository_is_still_checked(
    tmp_path: Path,
) -> None:
    """A listed file under a missing repository is still checked.

    An optional repository with no store does not excuse its files:
    when no root supplies them the layer refuses naming the file.
    """
    repo, commit = _repo(tmp_path, "repo", {"templates/personal/source/.keep": b"x\n"})
    definition = _definition(
        'personal_files = ["extensions/missing/.env"]\ntemplates = ["templates/personal"]'
    )
    with pytest.raises(HubRefusal) as exc_info:
        _ = _supply(definition, None, repo, commit, tmp_path)
    assert exc_info.value.reason is ReasonName.FILE_UNSUPPLIED
    assert exc_info.value.concerns.get("path") == "extensions/missing/.env"


def test_file_unsupplied_reason_round_trips() -> None:
    """The file-unsupplied refusal survives the wire unchanged.

    The client must show the same list, root, path, cause and limit
    the Hub refused with, so the operator can supply the file.
    """
    refusal = HubRefusal(
        ReasonName.FILE_UNSUPPLIED,
        "bad",
        fileList="personal_files",
        root="/host",
        path=".env",
        cause="symlink",
        limit=7,
    )
    parsed = HubRefusal.from_wire(typing.cast(JsonObject, refusal.to_wire()))
    assert parsed is not None
    assert parsed.reason is ReasonName.FILE_UNSUPPLIED
    assert parsed.concerns.get("fileList") == "personal_files"
    assert parsed.concerns.get("root") == "/host"
    assert parsed.concerns.get("path") == ".env"
    assert parsed.concerns.get("cause") == "symlink"
    assert parsed.concerns.get("limit") == 7
