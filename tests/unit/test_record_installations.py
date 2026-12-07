"""Recording installation paths into finecode-workspace-user.toml."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "record_installations.py"


def _make_tree(tmp_path: Path, *, name: str = "ws") -> tuple[Path, Path]:
    """Minimal managed tree: returns (wrapper, source)."""
    wrapper = tmp_path / "L" / "finecode" / name
    source = wrapper / "source"
    _ = (source / ".git").mkdir(parents=True)
    layout_file = wrapper / "finecode-layout.toml"
    _ = wrapper.mkdir(parents=True, exist_ok=True)
    _ = layout_file.write_text(
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{wrapper.resolve().as_posix()}"\n',
        encoding="utf-8",
    )
    flag = source / ".git" / "finecode" / "managed-workspace.toml"
    _ = flag.parent.mkdir(parents=True, exist_ok=True)
    _ = flag.write_text(
        'format_version = 1\nlayout_file = "../finecode-layout.toml"\n',
        encoding="utf-8",
    )
    return wrapper, source


def _run(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def test_creates_file_and_appends_preserving_extras_and_comments(
    tmp_path: Path,
) -> None:
    """A missing installations table is appended without touching existing bytes."""
    _, source = _make_tree(tmp_path)
    user_file = source / "finecode-workspace-user.toml"
    original = '# comment\nextras = { pkg = ["a"] }\n'
    _ = user_file.write_text(original, encoding="utf-8")
    home = tmp_path / "installation-home"

    result = _run(
        "--source-root",
        str(source),
        "--directory",
        "/opt/finecode-installations/home/.local/bin",
        "--home",
        str(home),
        cwd=source,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "installations: recorded"
    text = user_file.read_text(encoding="utf-8")
    assert text.startswith(original)
    assert "[installations]" in text
    assert 'extras = { pkg = ["a"] }' in text


def test_equal_record_is_a_no_op(tmp_path: Path) -> None:
    """An identical record changes nothing."""
    _, source = _make_tree(tmp_path)
    home = tmp_path / "installation-home"
    args = [
        "--source-root",
        str(source),
        "--directory",
        "/opt/finecode-installations/home/.local/bin",
        "--home",
        str(home),
    ]
    first = _run(*args, cwd=source)
    assert first.returncode == 0, first.stderr
    user_file = source / "finecode-workspace-user.toml"
    before = user_file.read_bytes()

    second = _run(*args, cwd=source)

    assert second.returncode == 0, second.stderr
    assert second.stdout.strip() == "installations: unchanged"
    assert user_file.read_bytes() == before


def test_conflicting_record_refused_naming_both_and_the_way(
    tmp_path: Path,
) -> None:
    """A differing record refuses naming recorded and offered paths and the fix."""
    _, source = _make_tree(tmp_path)
    home = tmp_path / "installation-home"
    first = _run(
        "--source-root",
        str(source),
        "--directory",
        "/opt/a/bin",
        "--home",
        str(home),
        cwd=source,
    )
    assert first.returncode == 0, first.stderr

    result = _run(
        "--source-root",
        str(source),
        "--directory",
        "/opt/b/bin",
        "--home",
        str(home),
        cwd=source,
    )

    assert result.returncode == 2
    combined = result.stdout + result.stderr
    assert "installations-record-conflict" in combined
    assert "/opt/a/bin" in combined
    assert "/opt/b/bin" in combined
    assert (
        "delete the\n[installations] table" in combined.replace("\n", "\n")
        or "delete the [installations] table" in combined
    )


def test_paths_under_layout_root_or_relative_refused(tmp_path: Path) -> None:
    """Paths under the layout root or non-absolute paths refuse naming the path."""
    _, source = _make_tree(tmp_path)
    under_layout = tmp_path / "L" / "finecode" / "ws" / "home" / ".local" / "bin"
    home = tmp_path / "installation-home"

    result_layout = _run(
        "--source-root",
        str(source),
        "--directory",
        str(under_layout),
        "--home",
        str(home),
        cwd=source,
    )
    assert result_layout.returncode == 2
    assert str(under_layout) in (result_layout.stdout + result_layout.stderr)

    result_relative = _run(
        "--source-root",
        str(source),
        "--directory",
        "relative/bin",
        "--home",
        str(home),
        cwd=source,
    )
    assert result_relative.returncode == 2
    assert "relative/bin" in (result_relative.stdout + result_relative.stderr)


def test_unmanaged_source_refused(tmp_path: Path) -> None:
    """A source without a managed declaration refuses as not-managed."""
    source = tmp_path / "plain"
    source.mkdir()

    result = _run(
        "--source-root",
        str(source),
        "--directory",
        "/opt/a/bin",
        "--home",
        str(tmp_path / "installation-home"),
        cwd=source,
    )

    assert result.returncode == 2
    assert "not-managed" in (result.stdout + result.stderr)
