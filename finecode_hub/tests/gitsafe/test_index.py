"""The Hub reads the index without running git on the clone.

Versions 2, 3 and 4 parse to the same entries git reports, with stages
and the intent-to-add bit intact; anything else — split or sparse
indexes, unknown modes, a checksum mismatch — refuses with a named cause.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import struct
import subprocess
from collections.abc import Generator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


def _load() -> tuple[ModuleType, ModuleType, ModuleType, ModuleType]:
    # Deferred so each red test fails with an ImportError on the new
    # modules instead of a single collection error.
    from finecode_hub.gitsafe import errors, index, limits, repository  # noqa: PLC0415, I001

    return errors, index, limits, repository


@contextlib.contextmanager
def _refuses(errors: ModuleType, name: str) -> Generator[None, None, None]:
    """Assert the body fails with the named refusal cause."""
    with pytest.raises(errors.GitSafetyError) as exc_info:
        yield
    assert exc_info.value.cause == errors.ReadRefusalCause[name]


def _git(repo: Path, *args: str | bytes) -> bytes:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        check=False,
        timeout=120,
    )
    assert completed.returncode == 0, (args, completed.stderr.decode("utf-8"))
    return completed.stdout


def _init_repo(path: Path) -> Path:
    _ = path.mkdir(parents=True, exist_ok=True)
    _ = _git(path, "init", "-q")
    _ = _git(path, "config", "user.name", "Test")
    _ = _git(path, "config", "user.email", "test@example.com")
    _ = _git(path, "config", "commit.gpgsign", "false")
    _ = _git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    return path


def _commit_all(repo: Path, message: str) -> None:
    _ = _git(repo, "add", "-A")
    _ = _git(repo, "commit", "-q", "-m", message)


def _make_store(path: Path) -> Path:
    _ = _git(path.parent, "init", "-q", "--bare", str(path))
    return path


def _version_of(repo: Path) -> Any:
    raw = (repo / ".git" / "index").read_bytes()
    return struct.unpack(">L", raw[4:8])[0]


def _fixture_repo(path: Path, version: int, with_intent: bool) -> Path:
    """A repo with normal, conflicted and intent-to-add entries at a version."""
    repo = _init_repo(path)
    _ = (repo / "a.txt").write_text("a\n", encoding="utf-8")
    nested = repo / "sub"
    _ = nested.mkdir()
    _ = (nested / "b.txt").write_text("b\n", encoding="utf-8")
    _ = (repo / "conflict.txt").write_text("base\n", encoding="utf-8")
    _ = _commit_all(repo, "first")
    _ = _git(repo, "branch", "side")
    _ = (repo / "conflict.txt").write_text("main\n", encoding="utf-8")
    _ = _commit_all(repo, "second")
    _ = _git(repo, "checkout", "-q", "side")
    _ = (repo / "conflict.txt").write_text("side\n", encoding="utf-8")
    _ = _commit_all(repo, "third")
    _ = _git(repo, "checkout", "-q", "main")
    _ = (repo / ".git" / "index").unlink(missing_ok=True)
    if version == 4:
        _ = _git(repo, "-c", "index.version=4", "reset", "-q")
    else:
        _ = _git(repo, "reset", "-q")
    merged = subprocess.run(
        ["git", "merge", "side"],
        cwd=repo,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
        },
        capture_output=True,
        check=False,
        timeout=120,
    )
    assert merged.returncode == 1, merged.stderr.decode("utf-8")
    if with_intent:
        _ = (repo / "ita.txt").write_text("intent\n", encoding="utf-8")
        _ = _git(repo, "add", "-N", "ita.txt")
    assert _version_of(repo) == version, version
    return repo


def _ls_files(repo: Path) -> list[tuple[bytes, bytes, int, bytes]]:
    out = _git(repo, "ls-files", "--stage", "-z")
    found = []
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, name = record.split(b"\t")
        mode_text, sha_text, stage_text = meta.split(b" ")
        found.append((mode_text, sha_text, int(stage_text), name))
    return found


def _is_intent(repo: Path, name: bytes) -> bool:
    out = _git(repo, "ls-files", "--debug", "--", os.fsdecode(name))
    for line in out.decode("utf-8").splitlines():
        if "flags:" in line:
            flags = line.split("flags:")[1].strip()
            return int(flags, 16) & 0x20000000 != 0
    raise AssertionError(f"no flags for {name!r}")


def test_entries_equal_ls_files_for_versions_2_3_4(tmp_path: Path) -> None:
    """Index entries equal git's own listing at versions 2, 3 and 4.

    The removal check compares worktree files against these entries, so a
    mode, target, stage or intent bit git sees must be one the Hub sees.
    """
    _errors, index, limits, repository = _load()
    for version, with_intent in ((2, False), (3, True), (4, True)):
        repo = _fixture_repo(tmp_path / f"repo-{version}", version, with_intent)
        store = _make_store(tmp_path / f"store-{version}.git")
        bounds = limits.Limits()
        with repository.open_clone(
            repo,
            store=store,
            limits=bounds,
            budget=limits.Budget(120.0),
        ) as opened:
            found = index.read_index(opened)
        expected = _ls_files(repo)
        assert len(found) == len(expected)
        for entry, (mode_text, sha_text, stage, name) in zip(
            found, expected, strict=True
        ):
            assert entry.mode == index.FileMode(int(mode_text, 8))
            assert entry.oid == bytes.fromhex(sha_text.decode("ascii"))
            assert entry.stage == index.Stage(stage)
            assert isinstance(entry.stage, index.Stage)
            assert entry.path == name
            assert entry.intent_to_add == _is_intent(repo, name)


def test_split_and_sparse_index_refuse(tmp_path: Path) -> None:
    """Split and sparse indexes refuse instead of misreading.

    A linked or directory-info extension means entries live outside this
    file, so the index cannot be trusted on its own.
    """
    errors, index, limits, repository = _load()
    repo = _fixture_repo(tmp_path / "repo", 2, False)
    store = _make_store(tmp_path / "store.git")
    bounds = limits.Limits()
    raw = (repo / ".git" / "index").read_bytes()

    def _with_extension(signature: bytes, payload: bytes) -> None:
        body = raw[:-20]
        block = signature + struct.pack(">L", len(payload)) + payload
        trailer = hashlib.sha1(body + block).digest()
        _ = (repo / ".git" / "index").write_bytes(body + block + trailer)

    _with_extension(b"link", b"../shared-index")
    with (
        repository.open_clone(
            repo, store=store, limits=bounds, budget=limits.Budget(120.0)
        ) as opened,
        _refuses(errors, "UNSUPPORTED_FORMAT"),
    ):
        _ = index.read_index(opened)

    _with_extension(b"sdir", b"")
    with (
        repository.open_clone(
            repo, store=store, limits=bounds, budget=limits.Budget(120.0)
        ) as opened,
        _refuses(errors, "UNSUPPORTED_FORMAT"),
    ):
        _ = index.read_index(opened)

    _with_extension(b"TREE", b"")
    with repository.open_clone(
        repo, store=store, limits=bounds, budget=limits.Budget(120.0)
    ) as opened:
        found = index.read_index(opened)
    assert len(found) == len(_ls_files(repo))


def test_checksum_mismatch_refuses_and_zero_is_accepted(tmp_path: Path) -> None:
    """A damaged index refuses, while an all-zero checksum reads on.

    The checksum tells damage apart from a torn write; a torn write still
    exposes the entries it managed to record.
    """
    errors, index, limits, repository = _load()
    repo = _fixture_repo(tmp_path / "repo", 2, False)
    store = _make_store(tmp_path / "store.git")
    bounds = limits.Limits()
    raw = (repo / ".git" / "index").read_bytes()

    flipped = raw[:100] + bytes([raw[100] ^ 0xFF]) + raw[101:]
    _ = (repo / ".git" / "index").write_bytes(flipped)
    with (
        repository.open_clone(
            repo, store=store, limits=bounds, budget=limits.Budget(120.0)
        ) as opened,
        _refuses(errors, "CORRUPT"),
    ):
        _ = index.read_index(opened)

    _ = (repo / ".git" / "index").write_bytes(raw[:-20] + bytes(20))
    with repository.open_clone(
        repo, store=store, limits=bounds, budget=limits.Budget(120.0)
    ) as opened:
        found = index.read_index(opened)
    assert len(found) == len(_ls_files(repo))


def test_unknown_mode_is_corrupt(tmp_path: Path) -> None:
    """Entries with modes git never writes refuse the index.

    A mode outside git's set means the file is damaged or forged, and the
    executable bit it claims cannot be trusted.
    """
    errors, index, limits, repository = _load()
    repo = _fixture_repo(tmp_path / "repo", 2, False)
    store = _make_store(tmp_path / "store.git")
    bounds = limits.Limits()
    raw = bytearray((repo / ".git" / "index").read_bytes())

    raw[36:40] = struct.pack(">L", 0o100600)
    _ = (repo / ".git" / "index").write_bytes(bytes(raw[:-20]) + bytes(20))
    with (
        repository.open_clone(
            repo, store=store, limits=bounds, budget=limits.Budget(120.0)
        ) as opened,
        _refuses(errors, "CORRUPT"),
    ):
        _ = index.read_index(opened)

    raw[36:40] = struct.pack(">L", 0o040000)
    _ = (repo / ".git" / "index").write_bytes(bytes(raw[:-20]) + bytes(20))
    with (
        repository.open_clone(
            repo, store=store, limits=bounds, budget=limits.Budget(120.0)
        ) as opened,
        _refuses(errors, "CORRUPT"),
    ):
        _ = index.read_index(opened)


def test_missing_index_has_no_entries(tmp_path: Path) -> None:
    """A worktree without an index simply has no entries.

    No index file means nothing was ever staged, not a damaged repository.
    """
    _errors, index, limits, repository = _load()
    repo = _init_repo(tmp_path / "repo")
    store = _make_store(tmp_path / "store.git")
    bounds = limits.Limits()
    with repository.open_clone(
        repo, store=store, limits=bounds, budget=limits.Budget(120.0)
    ) as opened:
        assert index.read_index(opened) == ()
