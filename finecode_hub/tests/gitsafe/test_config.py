"""The shared git-config parser keeps every value so edits can be byte-true."""

from pathlib import Path

from finecode_hub.gitsafe.config import parse_config


def test_multi_valued_keys_keep_every_value_in_order(tmp_path: Path) -> None:
    data = (
        b'[branch "main"]\n'
        b"\tvscode-merge-base = origin/main\n"
        b"\tvscode-merge-base = hub/main\n"
    )
    document = parse_config(data, tmp_path / "config")
    assert document.values(b"branch", b"main", b"vscode-merge-base") == (
        b"origin/main",
        b"hub/main",
    )
    assert document.last(b"branch", b"main", b"vscode-merge-base") == b"hub/main"


def test_spans_cover_whole_logical_lines_and_headers(tmp_path: Path) -> None:
    data = (
        b'[remote "hub"]\n\turl = /tmp/store\\\ncontinued\n[remote.hub]\n\tfetch = x\n'
    )
    document = parse_config(data, tmp_path / "config")
    assert len(document.entries) == 2
    url_entry = document.entries[0]
    assert data[url_entry.span[0] : url_entry.span[1]] == (
        b"\turl = /tmp/store\\\ncontinued\n"
    )
    assert url_entry.value == b"/tmp/storecontinued"
    dotted = [h for h in document.headers if h.dotted]
    assert len(dotted) == 1
    assert data[dotted[0].span[0] : dotted[0].span[1]] == b"[remote.hub]\n"
    assert dotted[0].section == b"remote.hub"


def test_includes_are_reported(tmp_path: Path) -> None:
    path = tmp_path / "config"
    assert parse_config(b"[include]\n\tpath = x\n", path).has_include
    assert parse_config(b'[includeIf "gitdir:x"]\n\tpath = y\n', path).has_include
    assert not parse_config(b"[core]\n\tbare = true\n", path).has_include
