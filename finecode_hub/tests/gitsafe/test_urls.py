"""Only https, ssh and scp-like remote URLs are accepted.

Any other scheme or helper form, local path, whitespace, empty host,
leading dash or embedded password is refused where the URL enters, so no
process ever starts and no store ever records an unchecked URL.
"""

from __future__ import annotations

from types import ModuleType

import pytest


def _load() -> ModuleType:
    # Deferred so each red test fails with an ImportError on the new
    # modules instead of a single collection error.
    from finecode_hub.gitsafe import urls  # noqa: PLC0415

    return urls


def test_accepted_url_forms() -> None:
    """Accepted URLs parse to their form, host, user and port.

    The runner builds ssh and git commands from these values, so each
    accepted shape must expose exactly the host, user and port it names.
    """
    (urls,) = (_load(),)
    cases = [
        ("https://github.com/org/repo.git", "https", "github.com", None, None),
        ("https://user@github.com:8443/org/repo", "https", "github.com", "user", 8443),
        ("ssh://git@github.com/org/repo.git", "ssh", "github.com", "git", None),
        ("ssh://git@github.com:2222/org/repo.git", "ssh", "github.com", "git", 2222),
        ("ssh://[2001:db8::1]:2222/org/repo.git", "ssh", "2001:db8::1", None, 2222),
        ("git@github.com:org/repo.git", "scp", "github.com", "git", None),
        ("git@[2001:db8::1]:org/repo.git", "scp", "2001:db8::1", "git", None),
    ]
    for text, form, host, user, port in cases:
        found = urls.parse_remote_url(text)
        assert found.text == text
        assert found.form.value == form
        assert found.form == urls.UrlForm(form)
        assert found.host == host
        assert found.user == user
        assert found.port == port


def test_refused_urls() -> None:
    """Anything but the accepted forms is refused with the URL named.

    Helpers, local paths, wrong schemes, whitespace, empty hosts, leading
    dashes, passwords and empty scp paths must never reach a process.
    """
    (urls,) = (_load(),)
    refused = [
        "ext::ssh -l git %S /org/repo",
        "/abs/path",
        "./relative",
        "../up",
        "repo.git",
        "host:path",
        "user@host",
        "http://github.com/org/repo",
        "git://github.com/org/repo",
        "ftp://example.com/x",
        "file:///x",
        "https://github.com/or g/repo",
        "https://github.com/\trepo",
        " git@github.com:org/repo",
        "git@github.com:org/repo\n",
        "https:///path",
        "ssh://:22/org/repo",
        "user@:path",
        "https://-evil.example/org",
        "ssh://git@-evil.example/org",
        "git@-evil.example:org/repo",
        "-git@github.com:org/repo",
        "https://user:pass@github.com/org/repo",
        "ssh://user:pass@github.com/org/repo",
        "user:pass@github.com:org/repo",
        "",
        "git@github.com:",
    ]
    for text in refused:
        with pytest.raises(urls.UrlRefused) as exc_info:
            _ = urls.parse_remote_url(text)
        assert exc_info.value.url == text
