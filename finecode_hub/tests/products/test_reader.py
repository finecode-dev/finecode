"""Reading the definition and templates at a commit (Task 3.4)."""

from __future__ import annotations

import tempfile
from pathlib import Path, PurePosixPath
from types import ModuleType

import pytest

from finecode_hub.errors import HubRefusal, ReasonName
from tests.support import forge


def _load() -> ModuleType:
    # Deferred so each red test fails with an ImportError on the new
    # module instead of a collection error.
    from finecode_hub.products import reader as _reader  # noqa: PLC0415

    return _reader


def _commit_file(repo: Path, name: str, data: bytes) -> str:
    _ = (repo / name).write_bytes(data)
    _ = forge.git(repo, "add", "-A")
    _ = forge.git(repo, "commit", "-q", "-m", name)
    return forge.git(repo, "rev-parse", "HEAD").decode("utf-8").strip()


def _repo_with_two_commits(path: Path) -> tuple[Path, str, str]:
    repo = forge.init_repo(path)
    _ = forge.git(repo, "config", "user.name", "Test")
    _ = forge.git(repo, "config", "user.email", "test@example.com")
    _ = forge.git(repo, "config", "commit.gpgsign", "false")
    first = _commit_file(repo, "finecode-product.toml", b"format = 1\n")
    second = _commit_file(repo, "finecode-product.toml", b"format = 1\n# changed\n")
    return repo, first, second


def test_reads_the_file_at_the_commit_not_the_tip() -> None:
    """The bytes come from the named commit, not the tip.

    The registration confirms one commit; reading the file at that
    commit must give its bytes even after the remote moved on, so the
    confirmed definition is the one the user saw.
    """
    reader = _load()
    with tempfile.TemporaryDirectory() as directory:
        repo, first, second = _repo_with_two_commits(Path(directory) / "repo")
        assert first != second
        assert (
            reader.read_file_at_commit(
                repo / ".git", first, "finecode-product.toml", max_bytes=1024 * 1024
            )
            == b"format = 1\n"
        )
        assert (
            reader.read_file_at_commit(
                repo / ".git", second, "finecode-product.toml", max_bytes=1024 * 1024
            )
            == b"format = 1\n# changed\n"
        )


def test_missing_symlink_gitlink_and_oversize_are_refused_naming_the_path(
    tmp_path: Path,
) -> None:
    """Anything but a regular file at the path is refused naming it.

    A missing path, a symlink, a gitlink, a tree or an overlarge file
    can never stand in for the definition: each is refused naming the
    file, and nothing of it is read.
    """
    reader = _load()
    repo = forge.init_repo(tmp_path / "repo")
    _ = forge.git(repo, "config", "user.name", "Test")
    _ = forge.git(repo, "config", "user.email", "test@example.com")
    _ = forge.git(repo, "config", "commit.gpgsign", "false")
    _ = (repo / "finecode-product.toml").write_bytes(b"format = 1\n")
    _ = (repo / "target.txt").write_bytes(b"target\n")
    _ = forge.git(repo, "add", "-A")
    _ = (repo / "link.toml").symlink_to(repo / "finecode-product.toml")
    _ = forge.git(
        repo,
        "update-index",
        "--add",
        "--cacheinfo",
        "160000",
        "ab" * 20,
        "sub",
    )
    _ = (repo / "subdir").mkdir()
    _ = (repo / "subdir" / "inner.txt").write_bytes(b"inner\n")
    _ = forge.git(repo, "add", "-A")
    _ = forge.git(repo, "commit", "-q", "-m", "with-links")
    commit = forge.git(repo, "rev-parse", "HEAD").decode("utf-8").strip()

    for name in ("missing.toml", "link.toml", "sub", "subdir"):
        with pytest.raises(HubRefusal) as exc_info:
            _ = reader.read_file_at_commit(
                repo / ".git", commit, name, max_bytes=1024 * 1024
            )
        assert exc_info.value.reason == ReasonName.DEFINITION_INVALID, name
        assert exc_info.value.concerns.get("key") == name, name

    with pytest.raises(HubRefusal) as oversize_info:
        _ = reader.read_file_at_commit(
            repo / ".git", commit, "finecode-product.toml", max_bytes=4
        )
    assert oversize_info.value.reason == ReasonName.DEFINITION_INVALID
    assert oversize_info.value.concerns.get("key") == "finecode-product.toml"


def test_missing_template_is_refused_and_present_ones_pass(
    tmp_path: Path,
) -> None:
    """Templates are files or directories of the confirmed commit.

    A template the commit does not carry is refused naming it; a file
    and a directory template pass, so creation copies only what the
    confirmed commit published.
    """
    reader = _load()
    repo = forge.init_repo(tmp_path / "repo")
    _ = forge.git(repo, "config", "user.name", "Test")
    _ = forge.git(repo, "config", "user.email", "test@example.com")
    _ = forge.git(repo, "config", "commit.gpgsign", "false")
    _ = (repo / "templates").mkdir()
    _ = (repo / "templates" / "personal").mkdir()
    _ = (repo / "templates" / "personal" / "owner.toml").write_text("x = 1\n")
    _ = (repo / "templates" / "single.toml").write_text("y = 2\n")
    _ = forge.git(repo, "add", "-A")
    _ = forge.git(repo, "commit", "-q", "-m", "templates")
    commit = forge.git(repo, "rev-parse", "HEAD").decode("utf-8").strip()

    reader.check_templates_exist(
        repo / ".git",
        commit,
        [PurePosixPath("templates/personal"), PurePosixPath("templates/single.toml")],
    )
    with pytest.raises(HubRefusal) as exc_info:
        reader.check_templates_exist(
            repo / ".git", commit, [PurePosixPath("templates/absent")]
        )
    assert exc_info.value.reason == ReasonName.DEFINITION_INVALID
    assert exc_info.value.concerns.get("key") == "templates"
    assert "templates/absent" in exc_info.value.message
