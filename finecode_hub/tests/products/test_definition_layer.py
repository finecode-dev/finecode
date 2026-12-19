"""The personal layer in the product definition format."""

from __future__ import annotations

import dataclasses
import typing
from pathlib import Path, PurePosixPath

import pytest
from finecode_jsonrpc import JsonObject

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.products import records
from finecode_hub.products.definition import parse_definition


def _definition(extra: str = "") -> bytes:
    return (
        "format = 1\n" + extra + '\n[[repositories]]\npath = "."\n'
        'url = "git@example.com:finecode/finecode.git"\n'
        '[[repositories]]\npath = "extensions/x"\n'
        'url = "git@example.com:finecode/x.git"\n'
        '\n[container]\nimage = "example.invalid/hub-test:1"\n'
    ).encode()


def _assert_refused(extra: str, key: str, path: str) -> None:
    with pytest.raises(HubRefusal) as exc_info:
        _ = parse_definition(_definition(extra))
    assert exc_info.value.reason == ReasonName.DEFINITION_INVALID
    assert exc_info.value.concerns.get("key") == key
    assert exc_info.value.concerns.get("path") == path


def test_home_files_parse_and_are_not_unknown() -> None:
    """Home files are part of the format, not an unknown key.

    A definition naming home files must carry them as data a create can
    write, instead of losing them as unrecognised.
    """
    parsed = parse_definition(_definition('home_files = [".claude/settings.json"]'))
    assert [p.as_posix() for p in parsed.home_files] == [".claude/settings.json"]
    assert "home_files" not in parsed.unknown_keys


def test_listed_path_shapes_are_refused_naming_the_path() -> None:
    """Malformed listed paths are refused naming the entry.

    Absolute, empty, dot, parent and .git components, repeats, a
    personal file at a repository or at the issues link, and login
    files can never be written safely into a workspace.
    """
    for path in (".git/x", "/abs", "", ".", "a/./b", "../x", "a/../b", "a/.git"):
        _assert_refused(
            f"personal_files = [{path!r}]".replace("'", '"'), "personal_files", path
        )
    _assert_refused('personal_files = [".env", ".env"]', "personal_files", ".env")
    _assert_refused(
        'personal_files = ["extensions/x"]', "personal_files", "extensions/x"
    )
    _assert_refused('personal_files = ["extensions"]', "personal_files", "extensions")
    _assert_refused('personal_files = ["issues"]', "personal_files", "issues")
    _assert_refused('personal_files = ["issues/x"]', "personal_files", "issues/x")
    for login in (
        ".claude/.credentials.json",
        ".claude.json",
        ".codex/auth.json",
        ".pi/agent/auth.json",
    ):
        _assert_refused(f'home_files = ["{login}"]', "home_files", login)
    # accepted: a file below a repository path
    parsed = parse_definition(_definition('personal_files = ["extensions/x/.env"]'))
    assert [p.as_posix() for p in parsed.personal_files] == ["extensions/x/.env"]


def test_nesting_rules_of_row_d16_g35() -> None:
    """Nested listed paths conflict; the settings files themselves pass.

    A listed directory above another listed file would make one write
    both a file and a directory, and a home file at the assistants'
    managed settings directories would collide with the Hub's writes.
    """
    _assert_refused('home_files = [".claude"]', "home_files", ".claude")
    _assert_refused(
        'home_files = [".claude/settings.json/x"]',
        "home_files",
        ".claude/settings.json/x",
    )
    _assert_refused('home_files = [".codex"]', "home_files", ".codex")
    _assert_refused(
        'home_files = [".codex/config.toml/x"]', "home_files", ".codex/config.toml/x"
    )
    _assert_refused('home_files = [".pi"]', "home_files", ".pi")
    _assert_refused('personal_files = ["a", "a/b"]', "personal_files", "a")
    _assert_refused('home_files = ["x/y", "x"]', "home_files", "x")
    parsed = parse_definition(
        _definition('home_files = [".claude/settings.json", ".pi/agent"]')
    )
    assert [p.as_posix() for p in parsed.home_files] == [
        ".claude/settings.json",
        ".pi/agent",
    ]


def test_record_round_trips_home_files_and_reads_a_record_without_it(
    tmp_path: Path,
) -> None:
    """The product record carries home files and tolerates their absence.

    Records written before home files existed must still read, with an
    empty list, so an existing registration is not lost.
    """
    definition = parse_definition(_definition('home_files = [".codex/config.toml"]'))
    record_definition = dataclasses.replace(
        definition, home_files=(PurePosixPath(".codex/config.toml"),)
    )
    data = records.ProductData(
        format=1,
        product="p",
        layout_root=tmp_path / "l",
        source=records.Source(
            kind=records.SourceKind.FETCHED,
            url="https://example.com/f.git",
            path=None,
            ref="main",
        ),
        commit="a" * 40,
        definition_digest="b" * 64,
        definition=record_definition,
        credentials=(),
        templates_host_dir=None,
        stores=(),
        registered_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )
    raw = records.product_data_to_json(data)
    assert raw["definition"].get("home_files") == [".codex/config.toml"]
    parsed = records.product_data_from_json(
        tmp_path / "p.json", typing.cast(JsonObject, raw)
    )
    assert parsed.definition.home_files == (PurePosixPath(".codex/config.toml"),)
    del raw["definition"]["home_files"]
    parsed_old = records.product_data_from_json(
        tmp_path / "p.json", typing.cast(JsonObject, raw)
    )
    assert parsed_old.definition.home_files == ()
