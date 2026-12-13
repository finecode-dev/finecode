"""Clones refuse removal while work could be lost.

Content, staged, unmerged and untracked changes, stashes, in-progress
states, unreachable commits, linked worktrees and unlisted nested
repositories each refuse with a named cause; a clone that cannot be read
becomes one cause and never stops the other clones.

Every checked clone lives under the test's ``ws`` source directory, so
the source-level sweep stays silent; origins and stores live beside it.
"""

from __future__ import annotations

import contextlib
import os
import socket
import subprocess
from collections.abc import Generator
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

import pytest


def _load() -> tuple[ModuleType, ModuleType, ModuleType, ModuleType]:
    # Deferred so each red test fails with an ImportError on the new
    # modules instead of a single collection error.
    from finecode_hub.gitsafe import errors, limits, removal, repository  # noqa: PLC0415, I001

    return errors, limits, removal, repository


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


def _make_clone(origin: Path, path: Path) -> Path:
    _ = _git(path.parent, "clone", "-q", str(origin), str(path))
    return path


def _ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    _ = ws.mkdir()
    return ws


def _kinds(causes: Any) -> list[str]:
    return [cause.kind.value for cause in causes]


def _check(
    removal: ModuleType,
    limits: ModuleType,
    source: Path,
    specs: list[Any],
    personal: Any = None,
    cancelled: Any = None,
) -> Any:
    request = removal.RemovalCheckRequest(
        source=source,
        clones=tuple(specs),
        personal_files=personal or {},
    )
    if cancelled is None:
        return removal.check_removal(request, limits=limits.Limits())
    return removal.check_removal(request, limits=limits.Limits(), cancelled=cancelled)


def _spec(removal: ModuleType, path: str, store: Path) -> Any:
    return removal.CloneSpec(path=PurePosixPath(path), store=store)


def _basic_repo(path: Path) -> Path:
    repo = _init_repo(path)
    _ = (repo / "a.txt").write_text("a\n", encoding="utf-8")
    nested = repo / "sub"
    _ = nested.mkdir()
    _ = (nested / "b.txt").write_text("b\n", encoding="utf-8")
    _ = _commit_all(repo, "first")
    return repo


def test_clean_clone_with_store_alternate_has_no_cause(tmp_path: Path) -> None:
    """A clean clone reads clean even when it borrows a store.

    With nothing modified, staged, stashed or unreachable, removal has
    nothing to refuse.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    origin = _basic_repo(tmp_path / "origin")
    store = tmp_path / "store.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(store))
    clone = _make_clone(origin, ws / "clone")
    info = clone / ".git" / "objects" / "info"
    _ = info.mkdir(parents=True, exist_ok=True)
    _ = (info / "alternates").write_text(
        str(store / "objects") + "\n", encoding="utf-8"
    )
    assert _check(removal, limits, ws, [_spec(removal, "clone", store)]) == ()


def test_same_size_edit_with_clean_stat_data_is_modified(tmp_path: Path) -> None:
    """An edit that stat data would miss still refuses.

    The check compares content, never stat data, so a same-size edit with
    an untouched mtime is still a modification.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    repo = _basic_repo(ws / "repo")
    store = _make_store(tmp_path / "store.git")
    target = repo / "a.txt"
    moment = target.stat().st_mtime_ns
    _ = target.write_text("b\n", encoding="utf-8")
    _ = os.utime(target, ns=(moment, moment))
    (cause,) = _check(removal, limits, ws, [_spec(removal, "repo", store)])
    assert cause.kind.value == "modified"
    assert cause.path == b"a.txt"


def test_filter_or_eol_only_difference_is_modified(tmp_path: Path) -> None:
    """Filter or line-ending differences refuse without running filters.

    The Hub never runs clean/smudge filters or line-ending conversion, so
    any byte difference from the blob is a modification.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    repo = _init_repo(ws / "repo")
    _ = (repo / ".gitattributes").write_text(
        "*.txt filter=test-absent text eol=crlf\n", encoding="utf-8"
    )
    _ = (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _ = _commit_all(repo, "first")
    _ = (repo / "a.txt").write_bytes(b"a\r\n")
    store = _make_store(tmp_path / "store.git")
    (cause,) = _check(removal, limits, ws, [_spec(removal, "repo", store)])
    assert cause.kind.value == "modified"
    assert cause.path == b"a.txt"


def test_unsupported_or_over_limit_clone_names_cause(tmp_path: Path) -> None:
    """Unreadable states name the clone and the reason.

    Every unsupported format refuses with the clone's name, and an
    exhausted budget fails closed the same way.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    store = _make_store(tmp_path / "store.git")
    cases = (
        ("sha", ["init", "-q", "--object-format=sha256"]),
        ("reftable", ["init", "-q", "--ref-format=reftable"]),
    )
    specs = []
    for name, args in cases:
        _ = _git(ws, *args, str(ws / name))
        specs.append(_spec(removal, name, store))
    origin = _basic_repo(tmp_path / "origin")
    shallow = _make_clone(origin, ws / "shallow")
    _ = (shallow / ".git" / "shallow").write_text("dummy\n", encoding="utf-8")
    specs.append(_spec(removal, "shallow", store))
    partial = _make_clone(origin, ws / "partial")
    with (partial / ".git" / "config").open("a", encoding="utf-8") as handle:
        _ = handle.write("[extensions]\n\tpartialclone = origin\n")
    specs.append(_spec(removal, "partial", store))
    relocated = ws / "relocated"
    _ = relocated.mkdir()
    _ = (relocated / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
    specs.append(_spec(removal, "relocated", store))
    extended = _basic_repo(ws / "extended")
    with (extended / ".git" / "config").open("a", encoding="utf-8") as handle:
        _ = handle.write("[extensions]\n\tfoo = bar\n")
    specs.append(_spec(removal, "extended", store))
    _ = _basic_repo(ws / "big")
    specs.append(_spec(removal, "big", store))
    tiny = limits.Limits(max_object_bytes=8)
    request = removal.RemovalCheckRequest(
        source=ws,
        clones=tuple(specs),
        personal_files={},
    )
    causes = removal.check_removal(request, limits=tiny)
    by_repo = {cause.repository.as_posix(): cause.kind.value for cause in causes}
    assert by_repo == {
        "sha": "unsupported-format",
        "reftable": "unsupported-format",
        "shallow": "unsupported-format",
        "partial": "unsupported-format",
        "relocated": "unsupported-format",
        "extended": "unsupported-format",
        "big": "limit-exceeded",
    }


def test_flagged_index_entry_edit_is_modified(tmp_path: Path) -> None:
    """Assume-unchanged and skip-worktree bits never hide an edit.

    Index flags are not exposed and never suppress the content comparison,
    so a flagged entry with different bytes is still a modification.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    store = _make_store(tmp_path / "store.git")
    specs = []
    for flag in ("--assume-unchanged", "--skip-worktree"):
        repo = _basic_repo(ws / f"repo-{flag[2:5]}")
        _ = (repo / "a.txt").write_text("changed\n", encoding="utf-8")
        _ = _git(repo, "update-index", flag, "a.txt")
        specs.append(_spec(removal, f"repo-{flag[2:5]}", store))
    causes = _check(removal, limits, ws, specs)
    by_repo: dict[str, list[str]] = {}
    for cause in causes:
        by_repo.setdefault(cause.repository.as_posix(), []).append(cause.path)
    assert by_repo == {"repo-ass": [b"a.txt"], "repo-ski": [b"a.txt"]}
    assert all(kind == "modified" for kind in _kinds(causes))


def test_edit_with_removed_index_entry_is_modified(tmp_path: Path) -> None:
    """Dropping an entry from the index does not hide a worktree edit.

    The content comparison runs against the HEAD tree, so an edit stays
    visible even when its index entry is gone.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    repo = _basic_repo(ws / "repo")
    store = _make_store(tmp_path / "store.git")
    _ = _git(repo, "rm", "--cached", "-q", "a.txt")
    _ = (repo / "a.txt").write_text("changed\n", encoding="utf-8")
    (cause,) = _check(removal, limits, ws, [_spec(removal, "repo", store)])
    assert cause.kind.value == "modified"
    assert cause.path == b"a.txt"


def test_staged_blob_differing_from_head_is_staged(tmp_path: Path) -> None:
    """A staged blob that differs from HEAD refuses.

    Staging is a change of its own, independent of the worktree copy.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    repo = _basic_repo(ws / "repo")
    store = _make_store(tmp_path / "store.git")
    _ = (repo / "a.txt").write_text("staged\n", encoding="utf-8")
    _ = _git(repo, "add", "a.txt")
    causes = _check(removal, limits, ws, [_spec(removal, "repo", store)])
    assert {cause.kind.value for cause in causes} == {"modified", "staged"}
    assert {cause.path for cause in causes} == {b"a.txt"}


def test_absent_tracked_file_is_no_cause(tmp_path: Path) -> None:
    """A deleted tracked file alone refuses nothing.

    Absence is not a modification the check reports.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    repo = _basic_repo(ws / "repo")
    store = _make_store(tmp_path / "store.git")
    _ = (repo / "a.txt").unlink()
    assert _check(removal, limits, ws, [_spec(removal, "repo", store)]) == ()


def test_mode_and_type_changes_are_modified(tmp_path: Path) -> None:
    """Executable-bit, symlink-target and file-directory swaps refuse.

    Type, executable bit and content are compared without conversion, so
    each swap is a modification of the recorded path.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    repo = _init_repo(ws / "repo")
    script = repo / "run.sh"
    _ = script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    _ = script.chmod(0o755)
    _ = (repo / "target.txt").write_text("target\n", encoding="utf-8")
    _ = (repo / "link").symlink_to("target.txt")
    _ = (repo / "plain.txt").write_text("plain\n", encoding="utf-8")
    nest = repo / "nest"
    _ = nest.mkdir()
    _ = (nest / "inner.txt").write_text("inner\n", encoding="utf-8")
    _ = _commit_all(repo, "first")
    store = _make_store(tmp_path / "store.git")

    _ = script.chmod(0o644)
    (cause,) = _check(removal, limits, ws, [_spec(removal, "repo", store)])
    assert cause.kind.value == "modified"
    assert cause.path == b"run.sh"

    _ = script.chmod(0o755)
    _ = (repo / "link").unlink()
    _ = (repo / "link").symlink_to("plain.txt")
    (cause,) = _check(removal, limits, ws, [_spec(removal, "repo", store)])
    assert cause.kind.value == "modified"
    assert cause.path == b"link"

    _ = (repo / "link").unlink()
    _ = (repo / "link").symlink_to("target.txt")
    _ = (repo / "plain.txt").unlink()
    _ = (repo / "plain.txt").mkdir()
    _ = (repo / "plain.txt" / "file.txt").write_text("x\n", encoding="utf-8")
    (cause,) = _check(removal, limits, ws, [_spec(removal, "repo", store)])
    assert cause.kind.value == "modified"

    _ = (repo / "plain.txt" / "file.txt").unlink()
    _ = (repo / "plain.txt").rmdir()
    _ = (repo / "plain.txt").write_text("plain\n", encoding="utf-8")
    _ = (repo / "nest" / "inner.txt").unlink()
    _ = (repo / "nest").rmdir()
    _ = (repo / "nest").write_text("file now\n", encoding="utf-8")
    (cause,) = _check(removal, limits, ws, [_spec(removal, "repo", store)])
    assert cause.kind.value == "modified"


def test_untracked_and_ignored_files_are_untracked(tmp_path: Path) -> None:
    """Untracked and git-ignored files refuse alike.

    Ignore rules are never read, so an ignored file is still work that
    removal would lose. Untracked sockets and FIFOs stay silent.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    repo = _basic_repo(ws / "repo")
    store = _make_store(tmp_path / "store.git")
    _ = (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    _ = _git(repo, "add", ".gitignore")
    _ = _git(repo, "commit", "-q", "-m", "ignore")
    _ = (repo / "new.txt").write_text("new\n", encoding="utf-8")
    _ = (repo / "debug.log").write_text("ignored\n", encoding="utf-8")
    weird = repo / os.fsdecode(b"\xff\xfe-weird")
    _ = weird.write_text("weird\n", encoding="utf-8")
    _ = os.mkfifo(repo / "pipe.fifo")
    held: list[Any] = []
    try:
        sock = socket.socket(socket.AF_UNIX)
        sock.bind(str(repo / "sock"))
        held.append(sock)
        causes = _check(removal, limits, ws, [_spec(removal, "repo", store)])
    finally:
        for item in held:
            item.close()
    paths = {cause.path for cause in causes if cause.kind.value == "untracked"}
    assert paths == {b"new.txt", b"debug.log", b"\xff\xfe-weird"}
    assert _kinds(causes) == ["untracked"] * 3


def test_regenerable_paths_are_no_cause(tmp_path: Path) -> None:
    """Regenerable paths refuse nothing.

    Caches, top-level environment directories, build outputs and
    node_modules beside a lockfile are today's regenerable list,
    unchanged; node_modules without a lockfile is still untracked work.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    repo = _basic_repo(ws / "repo")
    store = _make_store(tmp_path / "store.git")
    cache = repo / "__pycache__"
    _ = cache.mkdir()
    _ = (cache / "mod.pyc").write_bytes(b"fake")
    _ = (repo / "mod.pyc").write_bytes(b"fake")
    _ = (repo / ".pytest_cache").mkdir()
    _ = (repo / ".ruff_cache").mkdir()
    _ = (repo / ".mypy_cache").mkdir()
    _ = (repo / ".venvs").mkdir()
    _ = (repo / "venvs").mkdir()
    _ = (repo / "build").mkdir()
    _ = (repo / "pkg.egg-info").mkdir()
    modules = repo / "node_modules"
    _ = modules.mkdir()
    _ = (repo / "package-lock.json").write_text("{}\n", encoding="utf-8")
    _ = _git(repo, "add", "package-lock.json")
    _ = _git(repo, "commit", "-q", "-m", "lockfile")
    _ = (modules / "dep.js").write_text("x\n", encoding="utf-8")
    bare = _basic_repo(ws / "bare")
    bare_store = _make_store(tmp_path / "bare-store.git")
    bare_modules = bare / "node_modules"
    _ = bare_modules.mkdir()
    _ = (bare_modules / "dep.js").write_text("x\n", encoding="utf-8")
    causes = _check(
        removal,
        limits,
        ws,
        [_spec(removal, "repo", store), _spec(removal, "bare", bare_store)],
    )
    assert causes == (
        removal.LossCause(
            PurePosixPath("bare"),
            removal.LossKind.UNTRACKED,
            b"node_modules/dep.js",
            "untracked node_modules/dep.js",
        ),
    )


def test_personal_file_matching_template_is_no_cause(tmp_path: Path) -> None:
    """Personal files matching their template refuse nothing.

    A listed path is excused only when the worktree content and a
    differing staged blob both equal the template.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    repo = _basic_repo(ws / "repo")
    store = _make_store(tmp_path / "store.git")
    template = b"[user]\n"
    _ = (repo / "settings.ini").write_text("[user]\n", encoding="utf-8")
    _ = _git(repo, "add", "settings.ini")
    _ = _commit_all(repo, "second")
    personal = {PurePosixPath("settings.ini"): template}
    assert _check(removal, limits, ws, [_spec(removal, "repo", store)], personal) == ()

    _ = (repo / "settings.ini").write_text("[other]\n", encoding="utf-8")
    (cause,) = _check(removal, limits, ws, [_spec(removal, "repo", store)], personal)
    assert cause.kind.value == "modified"

    _ = (repo / "settings.ini").write_text("[staged]\n", encoding="utf-8")
    _ = _git(repo, "add", "settings.ini")
    causes = _check(removal, limits, ws, [_spec(removal, "repo", store)], personal)
    assert "staged" in _kinds(causes)


def test_stash_unmerged_and_in_progress_causes(tmp_path: Path) -> None:
    """Stash entries, unmerged paths and merge state each refuse.

    One stash entry, one conflicted path and one merge in progress each
    produce their own cause.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    stashed = _basic_repo(ws / "stashed")
    stash_store = _make_store(tmp_path / "stash-store.git")
    _ = (stashed / "a.txt").write_text("stashed\n", encoding="utf-8")
    _ = _git(stashed, "stash")
    (cause,) = _check(removal, limits, ws, [_spec(removal, "stashed", stash_store)])
    assert cause.kind.value == "stash"

    conflicted = _init_repo(ws / "conflicted")
    _ = (conflicted / "a.txt").write_text("base\n", encoding="utf-8")
    _ = _commit_all(conflicted, "first")
    _ = _git(conflicted, "branch", "side")
    _ = (conflicted / "a.txt").write_text("main\n", encoding="utf-8")
    _ = _commit_all(conflicted, "second")
    _ = _git(conflicted, "checkout", "-q", "side")
    _ = (conflicted / "a.txt").write_text("side\n", encoding="utf-8")
    _ = _commit_all(conflicted, "third")
    _ = _git(conflicted, "checkout", "-q", "main")
    merged = subprocess.run(
        ["git", "merge", "side"],
        cwd=conflicted,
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
    conflict_store = _make_store(tmp_path / "conflict-store.git")
    causes = _check(removal, limits, ws, [_spec(removal, "conflicted", conflict_store)])
    kinds = _kinds(causes)
    assert "unmerged" in kinds
    assert "in-progress" in kinds


def test_reflog_only_commit_is_unreachable(tmp_path: Path) -> None:
    """A commit reachable only from a reflog refuses.

    Reflogs do not count as reachability, so a reset-away commit is work
    removal would lose.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    repo = _basic_repo(ws / "repo")
    store = _make_store(tmp_path / "store.git")
    _ = (repo / "a.txt").write_text("gone\n", encoding="utf-8")
    _ = _commit_all(repo, "second")
    gone_sha = _git(repo, "rev-parse", "HEAD").decode().strip()
    _ = _git(repo, "reset", "--hard", "-q", "HEAD~1")
    (cause,) = _check(removal, limits, ws, [_spec(removal, "repo", store)])
    assert cause.kind.value == "unreachable-commit"
    assert gone_sha in cause.detail


def test_store_only_commit_is_no_cause(tmp_path: Path) -> None:
    """Commits that exist only in the store refuse nothing.

    Removal loses work in the clone, so a store-only commit is not the
    clone's loss.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    origin = _basic_repo(tmp_path / "origin")
    store = tmp_path / "store.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(store))
    extra = _make_clone(store, tmp_path / "extra")
    _ = _git(extra, "config", "user.name", "Test")
    _ = _git(extra, "config", "user.email", "test@example.com")
    _ = _git(extra, "config", "commit.gpgsign", "false")
    _ = _git(extra, "config", "user.name", "Test")
    _ = _git(extra, "config", "user.email", "test@example.com")
    _ = (extra / "extra.txt").write_text("extra\n", encoding="utf-8")
    _ = _commit_all(extra, "extra")
    _ = _git(extra, "push", "-q", "origin", "HEAD:main")
    clone = _make_clone(origin, ws / "clone")
    info = clone / ".git" / "objects" / "info"
    _ = info.mkdir(parents=True, exist_ok=True)
    _ = (info / "alternates").write_text(
        str(store / "objects") + "\n", encoding="utf-8"
    )
    assert _check(removal, limits, ws, [_spec(removal, "clone", store)]) == ()


def test_linked_worktree_cases(tmp_path: Path) -> None:
    """Linked worktrees refuse unless gone, and guard files are ignored.

    A linked worktree outside the clone, one still present inside, and one
    that cannot be mapped each refuse; a removed one and a guard file do
    not.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    repo = _basic_repo(ws / "repo")
    store = _make_store(tmp_path / "store.git")
    _ = _git(repo, "branch", "outside-branch")
    _ = _git(repo, "branch", "inside-branch")

    outside = tmp_path / "outside-wt"
    _ = _git(repo, "worktree", "add", "-q", "--detach", str(outside))
    (cause,) = _check(removal, limits, ws, [_spec(removal, "repo", store)])
    assert cause.kind.value == "linked-worktree"
    _ = _git(repo, "worktree", "remove", "--force", str(outside))

    _ = _git(repo, "worktree", "add", "-q", "wt-inside", "inside-branch")
    (cause,) = _check(removal, limits, ws, [_spec(removal, "repo", store)])
    assert cause.kind.value == "linked-worktree"
    _ = _git(repo, "worktree", "remove", "--force", "wt-inside")

    admin = repo / ".git" / "worktrees" / "gone"
    _ = admin.mkdir(parents=True)
    _ = (admin / "gitdir").write_text(
        str(repo / "wt-gone" / ".git") + "\n", encoding="utf-8"
    )
    assert _check(removal, limits, ws, [_spec(removal, "repo", store)]) == ()

    _ = (admin / "gitdir").write_text("wt-relative/.git\n", encoding="utf-8")
    (cause,) = _check(removal, limits, ws, [_spec(removal, "repo", store)])
    assert cause.kind.value == "linked-worktree"

    _ = (admin / "gitdir").unlink()
    _ = admin.rmdir()
    guard = repo / ".git" / "worktrees" / "guard"
    _ = guard.write_text("guard\n", encoding="utf-8")
    assert _check(removal, limits, ws, [_spec(removal, "repo", store)]) == ()


def test_unlisted_nested_repository_is_a_cause(tmp_path: Path) -> None:
    """An unlisted nested repository refuses, even under regenerable paths.

    Any directory holding a `.git` entry that is not a listed clone is a
    nested repository, wherever it hides.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    repo = _basic_repo(ws / "repo")
    store = _make_store(tmp_path / "store.git")
    nested = repo / "nested"
    _ = _git(repo, "init", "-q", str(nested))
    modules = repo / "node_modules"
    _ = modules.mkdir()
    hidden = modules / "hidden"
    _ = _git(repo, "init", "-q", str(hidden))
    causes = _check(removal, limits, ws, [_spec(removal, "repo", store)])
    assert _kinds(causes) == ["unregistered-nested-repository"] * 2
    assert {cause.path for cause in causes} == {
        b"nested",
        b"node_modules/hidden",
    }


def test_damaged_clone_gives_cause_and_others_are_checked(tmp_path: Path) -> None:
    """A damaged clone becomes one cause while the others still report.

    A truncated index, a flipped pack and a symlinked `.git` each refuse
    with a named cause, and a healthy clone still reports its own state.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    store = _make_store(tmp_path / "store.git")
    _ = _basic_repo(ws / "healthy")
    truncated = _basic_repo(ws / "truncated")
    flipped = _basic_repo(ws / "flipped")
    linked = _basic_repo(ws / "linked")
    _ = _git(flipped, "repack", "-a", "-d", "-q")

    index_path = truncated / ".git" / "index"
    _ = index_path.write_bytes(index_path.read_bytes()[:50])

    packs = sorted((flipped / ".git" / "objects" / "pack").glob("*.pack"))
    assert packs
    _ = packs[0].chmod(0o644)
    raw = packs[0].read_bytes()
    _ = packs[0].write_bytes(
        raw[: len(raw) // 2]
        + bytes([raw[len(raw) // 2] ^ 0xFF])
        + raw[len(raw) // 2 + 1 :]
    )

    git_dir = linked / ".git"
    moved = linked / ".git-real"
    _ = git_dir.rename(moved)
    _ = git_dir.symlink_to(moved, target_is_directory=True)

    specs = [
        _spec(removal, "healthy", store),
        _spec(removal, "truncated", store),
        _spec(removal, "flipped", store),
        _spec(removal, "linked", store),
    ]
    causes = _check(removal, limits, ws, specs)
    by_repo: dict[str, list[str]] = {}
    for cause in causes:
        by_repo.setdefault(cause.repository.as_posix(), []).append(cause.kind.value)
    assert by_repo.get("healthy", []) == []
    assert by_repo["truncated"] == ["unreadable-repository"]
    assert by_repo["flipped"] == ["unreadable-repository"]
    assert by_repo["linked"] == ["unreadable-repository"]


def test_cancel_raises(tmp_path: Path) -> None:
    """Cancellation raises instead of becoming a cause.

    A stopped check reports nothing, so it must never be mistaken for a
    clean repository.
    """
    errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    _ = _basic_repo(ws / "repo")
    store = _make_store(tmp_path / "store.git")
    with _refuses(errors, "CANCELLED"):
        _check(
            removal,
            limits,
            ws,
            [_spec(removal, "repo", store)],
            cancelled=lambda: True,
        )


def test_keyboard_interrupt_is_not_a_cause(tmp_path: Path) -> None:
    """An interrupt during the check propagates unchanged.

    Turning cancellation into a cause would report lost work for a check
    that was merely stopped.
    """
    _errors, limits, removal, _repository = _load()
    ws = _ws(tmp_path)
    _ = _basic_repo(ws / "repo")
    store = _make_store(tmp_path / "store.git")

    def _interrupted() -> bool:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _check(
            removal,
            limits,
            ws,
            [_spec(removal, "repo", store)],
            cancelled=_interrupted,
        )
