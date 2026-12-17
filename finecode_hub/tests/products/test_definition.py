"""The product definition file (Task 3.2)."""

from __future__ import annotations

import hashlib
from types import ModuleType

import pytest

from finecode_hub.errors import HubRefusal, ReasonName


def _load() -> ModuleType:
    # Deferred so each red test fails with an ImportError on the new
    # module instead of a collection error.
    from finecode_hub.products import definition as _definition  # noqa: PLC0415

    return _definition


def _example() -> bytes:
    return b"""\
format = 1
templates = ["templates/personal"]

[[repositories]]
path = "."
url = "git@example.com:finecode/finecode.git"

[[repositories]]
path = "extensions/fine_knowledge"
url = "git@example.com:finecode/fine_knowledge.git"
optional = true

[container]
image = "example.invalid/hub-test:1"
"""


def test_parses_the_published_example() -> None:
    """The ADR's example yields two repositories, one optional.

    The definition is the product's published contract: paths, URLs,
    optionality and templates must come through exactly as written, with
    nothing added or interpreted.
    """
    definition = _load()
    parsed = definition.parse_definition(_example())
    assert parsed.format == 1
    assert [repo.path.as_posix() for repo in parsed.repositories] == [
        ".",
        "extensions/fine_knowledge",
    ]
    assert [repo.url.text for repo in parsed.repositories] == [
        "git@example.com:finecode/finecode.git",
        "git@example.com:finecode/fine_knowledge.git",
    ]
    assert [repo.optional for repo in parsed.repositories] == [False, True]
    assert [path.as_posix() for path in parsed.templates] == ["templates/personal"]
    assert parsed.personal_files == ()
    assert parsed.setup == ()
    assert parsed.unknown_keys == ()


def test_personal_files_may_overlap_templates() -> None:
    """A personal file that is also a template is allowed.

    Both are data the Hub carries without interpreting, so an overlap
    is not an error.
    """
    definition = _load()
    parsed = definition.parse_definition(
        b"""\
format = 1
templates = ["templates/personal"]
personal_files = ["templates/personal/owner.toml"]

[[repositories]]
path = "."
url = "git@example.com:finecode/finecode.git"

[container]
image = "example.invalid/hub-test:1"
"""
    )
    assert [path.as_posix() for path in parsed.personal_files] == [
        "templates/personal/owner.toml"
    ]
    assert [path.as_posix() for path in parsed.templates] == ["templates/personal"]


def test_unsupported_format_names_both_versions() -> None:
    """A format the Hub does not read names both versions.

    The refusal tells the caller which format the file asked for and
    which one this Hub supports, so the caller knows to upgrade.
    """
    definition = _load()
    with pytest.raises(HubRefusal) as exc_info:
        _ = definition.parse_definition(
            b'format = 2\n[[repositories]]\npath = "."\nurl = "git@example.com:a/b.git"\n'
        )
    assert exc_info.value.reason == ReasonName.DEFINITION_FORMAT_UNSUPPORTED
    assert exc_info.value.concerns.get("format") == 2
    assert exc_info.value.concerns.get("supportedFormat") == 1
    assert "2" in exc_info.value.message and "1" in exc_info.value.message


def test_invalid_files_name_the_key() -> None:
    """Every malformed file is refused naming the key at fault.

    A file that is not TOML, misses a required key, repeats a path,
    escapes the product, lacks its primary or carries an empty setup
    command can never become a proposal.
    """
    definition = _load()

    bad_files = {
        "not-toml": (b"format = [unclosed", "finecode-product.toml"),
        "missing-repositories": (b"format = 1\n", "repositories"),
        "missing-format": (
            b'[[repositories]]\npath = "."\nurl = "git@example.com:a/b.git"\n',
            "format",
        ),
        "duplicate-path": (
            b"""\
format = 1

[[repositories]]
path = "."
url = "git@example.com:a/b.git"

[[repositories]]
path = "x"
url = "git@example.com:a/c.git"

[[repositories]]
path = "x"
url = "git@example.com:a/d.git"
""",
            "path",
        ),
        "dotdot-path": (
            b'format = 1\n[[repositories]]\npath = "../escape"\nurl = "git@example.com:a/b.git"\n',
            "path",
        ),
        "absolute-path": (
            b'format = 1\n[[repositories]]\npath = "/abs"\nurl = "git@example.com:a/b.git"\n',
            "path",
        ),
        "no-primary": (
            b'format = 1\n[[repositories]]\npath = "x"\nurl = "git@example.com:a/b.git"\n',
            "repositories",
        ),
        "two-primaries": (
            b"""\
format = 1

[[repositories]]
path = "."
url = "git@example.com:a/b.git"

[[repositories]]
path = "."
url = "git@example.com:a/c.git"
""",
            "repositories",
        ),
        "optional-primary": (
            b'format = 1\n[[repositories]]\npath = "."\nurl = "git@example.com:a/b.git"\noptional = true\n',
            "optional",
        ),
        "empty-setup-command": (
            b'format = 1\nsetup = [[]]\n[[repositories]]\npath = "."\nurl = "git@example.com:a/b.git"\n',
            "setup",
        ),
        "absolute-template": (
            b'format = 1\ntemplates = ["/abs"]\n[[repositories]]\npath = "."\nurl = "git@example.com:a/b.git"\n',
            "templates",
        ),
    }
    for name, (data, key) in bad_files.items():
        with pytest.raises(HubRefusal) as exc_info:
            _ = definition.parse_definition(data)
        assert exc_info.value.reason == ReasonName.DEFINITION_INVALID, name
        assert exc_info.value.concerns.get("key") == key, name


def test_unknown_keys_are_listed_not_acted_on() -> None:
    """Unknown keys are shown and never interpreted.

    A newer file may carry keys this Hub does not know; they ride along
    as names so the proposal can show them without acting on them.
    """
    definition = _load()
    parsed = definition.parse_definition(
        b"""\
format = 1
future_top = "seen"

[[repositories]]
path = "."
url = "git@example.com:finecode/finecode.git"
mirror = "git@example.com:mirror/finecode.git"

[container]
image = "example.invalid/hub-test:1"
"""
    )
    assert "future_top" in parsed.unknown_keys
    assert any("mirror" in key for key in parsed.unknown_keys)
    assert [repo.path.as_posix() for repo in parsed.repositories] == ["."]


def test_url_outside_the_rule_is_refused_naming_it() -> None:
    """A URL the rule rejects fails before anything else runs.

    Helpers, local paths and leading dashes never reach a process: the
    definition is refused naming the URL.
    """
    definition = _load()

    bad_urls = [
        "ext::sh -c id",
        "file:///tmp/repo.git",
        "/local/path",
        "ssh://-oProxyCommand=touch",
        "-host:path",
    ]
    for url in bad_urls:
        data = (
            b'format = 1\n[[repositories]]\npath = "."\nurl = "'
            + url.encode("utf-8")
            + b'"\n'
        )
        with pytest.raises(HubRefusal) as exc_info:
            _ = definition.parse_definition(data)
        assert exc_info.value.reason == ReasonName.URL_REFUSED, url
        assert exc_info.value.concerns.get("url") == url


def test_digest_is_sha256_of_the_bytes() -> None:
    """The digest identifies the exact bytes the user confirmed.

    Equal bytes give equal digests, and the digest is the SHA-256 hex of
    the file, so a changed file can never match a confirmation.
    """
    definition = _load()
    data = _example()
    assert definition.definition_digest(data) == hashlib.sha256(data).hexdigest()
    assert definition.definition_digest(data) == definition.definition_digest(
        data + b""
    )
    assert definition.definition_digest(data) != definition.definition_digest(
        data + b"\n"
    )
