"""The Hub reads refs and opens clones against a stated store.

Ref names stay bytes end to end, loose refs win over packed ones, and a
clone opens only when its alternate spells the store it was given —
anything else, or a chain, refuses the clone.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
from collections.abc import Generator
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

import pytest


def _load() -> tuple[ModuleType, ModuleType, ModuleType, ModuleType]:
    # Deferred so each red test fails with an ImportError on the new
    # modules instead of a single collection error.
    from finecode_hub.gitsafe import errors, limits, refs, repository  # noqa: PLC0415, I001

    return errors, limits, refs, repository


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


def _show_ref(repo: Path) -> dict[bytes, bytes]:
    out = _git(repo, "show-ref")
    found: dict[bytes, bytes] = {}
    for line in out.split(b"\n"):
        if not line:
            continue
        sha, _, name = line.partition(b" ")
        found[name] = bytes.fromhex(sha.decode("ascii"))
    return found


def _open(
    repository: ModuleType,
    worktree: Path,
    store: Path,
    limits: ModuleType,
    budget: Any,
    mappings: Any = (),
) -> Any:
    return repository.open_clone(
        worktree, store=store, mappings=mappings, limits=limits, budget=budget
    )


def test_refs_equal_for_each_ref(tmp_path: Path) -> None:
    """Refs match git on loose, packed, shadowed and non-UTF-8 names.

    The removal check walks every ref, so a ref git sees must be a ref the
    Hub sees, with the same target, and a loose ref must win over packed.
    """
    _errors, limits, refs, repository = _load()
    origin = _init_repo(tmp_path / "origin")
    _ = (origin / "a.txt").write_text("a\n", encoding="utf-8")
    _ = _commit_all(origin, "first")
    _ = _git(origin, "branch", "feature")
    _ = _git(origin, "tag", "-a", "-m", "release", "v1")
    _ = _git(origin, "pack-refs", "--all")
    _ = (origin / "b.txt").write_text("b\n", encoding="utf-8")
    _ = _commit_all(origin, "second")
    weird = b"refs/heads/\xff\xfe-weird"
    head_sha = _git(origin, "rev-parse", "HEAD").strip()
    _ = _git(origin, b"update-ref", weird, head_sha)
    store = _make_store(tmp_path / "store.git")
    clone = _make_clone(origin, tmp_path / "clone")
    bounds = limits.Limits()
    with _open(repository, clone, store, bounds, limits.Budget(120.0)) as opened:
        found = refs.read_refs(opened)
    assert found.refs == _show_ref(clone)
    assert found.head_symref == _git(clone, "symbolic-ref", "HEAD").strip()
    assert found.head == bytes.fromhex(
        _git(clone, "rev-parse", "HEAD").decode().strip()
    )


def test_head_detached_and_unborn(tmp_path: Path) -> None:
    """Detached HEAD has no symref, and an unborn branch has no target.

    The check must tell a detached checkout from a branch tip and must not
    mistake an unborn branch for a missing repository.
    """
    _errors, limits, refs, repository = _load()
    origin = _init_repo(tmp_path / "origin")
    _ = (origin / "a.txt").write_text("a\n", encoding="utf-8")
    _ = _commit_all(origin, "first")
    store = _make_store(tmp_path / "store.git")
    clone = _make_clone(origin, tmp_path / "clone")
    bounds = limits.Limits()
    with _open(repository, clone, store, bounds, limits.Budget(120.0)) as opened:
        born = refs.read_refs(opened)
    assert born.head_symref is not None
    assert born.head is not None

    _ = _git(clone, "checkout", "-q", born.head.hex())
    with _open(repository, clone, store, bounds, limits.Budget(120.0)) as opened:
        detached = refs.read_refs(opened)
    assert detached.head_symref is None
    assert detached.head == born.head

    fresh = _init_repo(tmp_path / "fresh")
    fresh_store = _make_store(tmp_path / "fresh-store.git")
    fresh_clone = _make_clone(fresh, tmp_path / "fresh-clone")
    with _open(
        repository, fresh_clone, fresh_store, bounds, limits.Budget(120.0)
    ) as opened:
        unborn = refs.read_refs(opened)
    assert unborn.head_symref == _git(fresh, "symbolic-ref", "HEAD").strip()
    assert unborn.head is None


def test_unsupported_formats_refuse(tmp_path: Path) -> None:
    """States the reader cannot serve refuse with a named cause.

    A sha256, reftable, shallow, partial or relocated clone, and an
    unknown config extension, must refuse instead of misreading.
    """
    errors, limits, _refs, repository = _load()
    bounds = limits.Limits()
    budget = limits.Budget(120.0)

    sha_repo = tmp_path / "sha256"
    _ = _git(tmp_path, "init", "-q", "--object-format=sha256", str(sha_repo))

    reftable_repo = tmp_path / "reftable"
    _ = _git(tmp_path, "init", "-q", "--ref-format=reftable", str(reftable_repo))

    origin = _init_repo(tmp_path / "origin")
    _ = (origin / "a.txt").write_text("a\n", encoding="utf-8")
    _ = _commit_all(origin, "first")

    shallow = tmp_path / "shallow"
    _ = _git(
        tmp_path,
        "clone",
        "-q",
        "--no-local",
        "--depth",
        "1",
        str(origin),
        str(shallow),
    )

    partial = _make_clone(origin, tmp_path / "partial")
    # The local transport ignores --filter, so plant the marker a real
    # partial clone carries instead of cloning one.
    with (partial / ".git" / "config").open("a", encoding="utf-8") as handle:
        _ = handle.write("[extensions]\n\tpartialclone = origin\n")

    relocated = tmp_path / "relocated"
    _ = relocated.mkdir()
    _ = (relocated / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")

    extended = _init_repo(tmp_path / "extended")
    with (extended / ".git" / "config").open("a", encoding="utf-8") as handle:
        _ = handle.write("[extensions]\n\tfoo = bar\n")

    store = _make_store(tmp_path / "store.git")
    for worktree in (sha_repo, reftable_repo, shallow, partial, relocated, extended):
        with _refuses(errors, "UNSUPPORTED_FORMAT"):
            _ = _open(repository, worktree, store, bounds, budget)


def test_store_alternate_spellings_accepted(tmp_path: Path) -> None:
    """The store alternate opens however the boundary spells it.

    Host, relative and mapped spellings of the same store all open the
    clone; the reader reads the store it was given either way.
    """
    _errors, limits, _refs, repository = _load()
    origin = _init_repo(tmp_path / "origin")
    _ = (origin / "a.txt").write_text("a\n", encoding="utf-8")
    _ = _commit_all(origin, "first")
    store = _make_store(tmp_path / "store.git")
    bounds = limits.Limits()

    cases = [
        (
            str(store / "objects") + "\n",
            (),
        ),
        (
            os.path.relpath(store / "objects", tmp_path / "a" / ".git" / "objects")
            + "\n",
            (),
        ),
        (
            "/product/store.git/objects\n",
            (repository.PathMapping(inside=PurePosixPath("/product"), host=tmp_path),),
        ),
    ]
    for index, (spelling, mappings) in enumerate(cases):
        clone = _make_clone(origin, tmp_path / f"clone-{index}")
        info = clone / ".git" / "objects" / "info"
        _ = info.mkdir(parents=True, exist_ok=True)
        _ = (info / "alternates").write_text(spelling, encoding="utf-8")
        with _open(
            repository, clone, store, bounds, limits.Budget(120.0), mappings
        ) as opened:
            assert isinstance(opened, repository.Clone)
            assert opened.worktree == clone


def test_foreign_or_chained_alternate_refuses(tmp_path: Path) -> None:
    """An alternate that is not the given store refuses the clone.

    A foreign store must not silently extend the clone, and a store that
    itself borrows objects is a chain the reader does not follow.
    """
    errors, limits, _refs, repository = _load()
    origin = _init_repo(tmp_path / "origin")
    _ = (origin / "a.txt").write_text("a\n", encoding="utf-8")
    _ = _commit_all(origin, "first")
    other = _init_repo(tmp_path / "other")
    _ = (other / "b.txt").write_text("b\n", encoding="utf-8")
    _ = _commit_all(other, "first")
    store = _make_store(tmp_path / "store.git")
    bounds = limits.Limits()
    budget = limits.Budget(120.0)

    foreign = _make_clone(origin, tmp_path / "foreign")
    info = foreign / ".git" / "objects" / "info"
    _ = info.mkdir(parents=True, exist_ok=True)
    _ = (info / "alternates").write_text(
        str(other / ".git" / "objects") + "\n", encoding="utf-8"
    )
    with _refuses(errors, "FOREIGN_ALTERNATE"):
        _ = _open(repository, foreign, store, bounds, budget)

    chained = _make_clone(origin, tmp_path / "chained")
    chained_info = chained / ".git" / "objects" / "info"
    _ = chained_info.mkdir(parents=True, exist_ok=True)
    _ = (chained_info / "alternates").write_text(
        str(store / "objects") + "\n", encoding="utf-8"
    )
    store_info = store / "objects" / "info"
    _ = store_info.mkdir(parents=True, exist_ok=True)
    _ = (store_info / "alternates").write_text("/elsewhere/objects\n", encoding="utf-8")
    with _refuses(errors, "FOREIGN_ALTERNATE"):
        _ = _open(repository, chained, store, bounds, budget)


def test_symlinked_git_dir_refuses(tmp_path: Path) -> None:
    """A symlinked `.git` entry is never followed.

    Following it would let a crafted worktree redirect reads outside the
    clone, so the open is refused.
    """
    errors, limits, _refs, repository = _load()
    origin = _init_repo(tmp_path / "origin")
    _ = (origin / "a.txt").write_text("a\n", encoding="utf-8")
    _ = _commit_all(origin, "first")
    store = _make_store(tmp_path / "store.git")
    clone = _make_clone(origin, tmp_path / "clone")
    git_dir = clone / ".git"
    moved = clone / ".git-real"
    _ = git_dir.rename(moved)
    _ = git_dir.symlink_to(moved, target_is_directory=True)
    with _refuses(errors, "UNSAFE_PATH"):
        _ = _open(repository, clone, store, limits.Limits(), limits.Budget(120.0))
