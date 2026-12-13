"""Stores accept packs, refs and deletes without running git on them.

Writes honour git's locks, follow no symlink, and leave a store git
accepts; a held lock, a changed ref or a missing object refuses with a
named cause instead of a partial write.
"""

from __future__ import annotations

import concurrent.futures
import os
import subprocess
import threading
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from finecode_hub.gitsafe.objects import ObjectId


def _load() -> tuple[ModuleType, ModuleType, ModuleType, ModuleType, ModuleType]:
    # Deferred so each red test fails with an ImportError on the new
    # modules instead of a single collection error.
    from finecode_hub.gitsafe import errors, limits, repository, urls, writer  # noqa: PLC0415, I001

    return errors, limits, repository, urls, writer


def _git(repo: Path, *args: str) -> bytes:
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


def _origin(tmp_path: Path) -> Path:
    repo = _init_repo(tmp_path / "origin")
    _ = (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _ = _commit_all(repo, "first")
    _ = (repo / "a.txt").write_text("a\nsecond\n", encoding="utf-8")
    _ = _commit_all(repo, "second")
    return repo


def _pack_files(origin: Path, tmp_path: Path) -> tuple[Path, Path]:
    _ = _git(origin, "repack", "-a", "-d", "-q")
    packs = sorted((origin / ".git" / "objects" / "pack").glob("*.pack"))
    assert packs
    pack = tmp_path / packs[0].name
    index = tmp_path / (packs[0].stem + ".idx")
    _ = pack.write_bytes(packs[0].read_bytes())
    _ = index.write_bytes((packs[0].parent / (packs[0].stem + ".idx")).read_bytes())
    return pack, index


def _create(urls: Any, writer: Any, path: Path) -> Any:
    url = urls.parse_remote_url("https://github.com/org/repo.git")
    return writer.StoreWriter.create(path, origin_url=url)


def _make_store(tmp_path: Path, urls: Any, writer: Any) -> Path:
    store = tmp_path / "store.git"
    _ = _create(urls, writer, store)
    return store


def test_created_store_with_pack_and_refs_passes_fsck(tmp_path: Path) -> None:
    """A created, packed and referenced store passes git's own checks.

    The layout, retention settings, refs and reflogs the writer produces
    must be a store git accepts.
    """
    _errors, limits, repository, urls, writer = _load()
    origin = _origin(tmp_path)
    pack, index = _pack_files(origin, tmp_path)
    store = tmp_path / "store.git"
    kept = _create(urls, writer, store)
    assert isinstance(kept, writer.StoreWriter)
    _ = kept.install_pack(pack, index)
    head = _git(origin, "rev-parse", "HEAD").decode().strip()
    parent = _git(origin, "rev-parse", "HEAD~1").decode().strip()
    _ = kept.update_ref(
        b"refs/heads/main", ObjectId(bytes.fromhex(head)), expected=None
    )
    _ = kept.update_ref(
        b"refs/heads/feature", ObjectId(bytes.fromhex(parent)), expected=None
    )
    assert _git(store, "fsck", "--strict").decode() == ""
    listed = _git(store, "for-each-ref", "--format=%(refname)").decode().split()
    assert listed == ["refs/heads/feature", "refs/heads/main"]
    log = store / "logs" / "refs" / "heads" / "main"
    assert head in log.read_text(encoding="utf-8")
    with repository.open_bare(
        store,
        limits=limits.Limits(),
        budget=limits.Budget(120.0),
    ) as stored:
        _ = stored.objects.read(ObjectId(bytes.fromhex(head)))


def test_create_over_existing_path_refuses(tmp_path: Path) -> None:
    """Creating over an existing path refuses without touching it."""
    _errors, _limits, _repository, urls, writer = _load()
    store = tmp_path / "store.git"
    _ = _create(urls, writer, store)
    with pytest.raises(writer.StoreWriteError) as exc_info:
        _ = _create(urls, writer, store)
    assert exc_info.value.cause == writer.StoreWriteCause.EXISTS

    marker = tmp_path / "file"
    _ = marker.write_text("x", encoding="utf-8")
    with pytest.raises(writer.StoreWriteError) as file_info:
        _ = _create(urls, writer, marker)
    assert file_info.value.cause == writer.StoreWriteCause.EXISTS
    assert marker.read_text(encoding="utf-8") == "x"


def test_held_ref_and_packed_refs_locks_refuse(tmp_path: Path) -> None:
    """A lock held by someone else is never taken or removed.

    Waiting on another writer's lock would hang the Hub, so a held lock
    refuses and stays in place.
    """
    _errors, _limits, _repository, urls, writer = _load()
    origin = _origin(tmp_path)
    store = tmp_path / "store.git"
    kept = _create(urls, writer, store)
    pack, index = _pack_files(origin, tmp_path)
    _ = kept.install_pack(pack, index)
    head = _git(origin, "rev-parse", "HEAD").decode().strip()
    held = store / "refs" / "heads" / "main.lock"
    _ = held.write_text("someone else\n", encoding="utf-8")
    with pytest.raises(writer.StoreWriteError) as exc_info:
        kept.update_ref(
            b"refs/heads/main", ObjectId(bytes.fromhex(head)), expected=None
        )
    assert exc_info.value.cause == writer.StoreWriteCause.LOCKED
    assert held.read_text(encoding="utf-8") == "someone else\n"

    packed_lock = store / "packed-refs.lock"
    _ = packed_lock.write_text("someone else\n", encoding="utf-8")
    with pytest.raises(writer.StoreWriteError) as packed_info:
        kept.delete_ref(b"refs/heads/main", expected=ObjectId(bytes.fromhex(head)))
    assert packed_info.value.cause == writer.StoreWriteCause.LOCKED
    assert packed_lock.read_text(encoding="utf-8") == "someone else\n"


def test_changed_ref_and_missing_object_refuse(tmp_path: Path) -> None:
    """A moved ref and a missing object refuse with their own causes.

    Compare-and-swap failures name the ref, and unknown objects never get
    recorded.
    """
    _errors, _limits, _repository, urls, writer = _load()
    origin = _origin(tmp_path)
    store = tmp_path / "store.git"
    kept = _create(urls, writer, store)
    pack, index = _pack_files(origin, tmp_path)
    _ = kept.install_pack(pack, index)
    head = _git(origin, "rev-parse", "HEAD").decode().strip()
    parent = _git(origin, "rev-parse", "HEAD~1").decode().strip()
    _ = kept.update_ref(
        b"refs/heads/main", ObjectId(bytes.fromhex(head)), expected=None
    )
    with pytest.raises(writer.StoreWriteError) as exc_info:
        kept.update_ref(
            b"refs/heads/main",
            ObjectId(bytes.fromhex(parent)),
            expected=ObjectId(bytes.fromhex(parent)),
        )
    assert exc_info.value.cause == writer.StoreWriteCause.CHANGED

    absent = ObjectId(bytes.fromhex("ab" + "0" * 38))
    with pytest.raises(writer.StoreWriteError) as missing_info:
        kept.update_ref(b"refs/heads/other", absent, expected=None)
    assert missing_info.value.cause == writer.StoreWriteCause.MISSING_OBJECT


def test_concurrent_git_push_leaves_one_winner(tmp_path: Path) -> None:
    """A writer racing a git push leaves a valid ref and no partial file.

    Locks serialize the two writers, so once both have finished the ref is
    valid and no lock or partial file remains.
    """
    _errors, _limits, _repository, urls, writer = _load()
    origin = _origin(tmp_path)
    store = _make_store(tmp_path, urls, writer)
    pack, index = _pack_files(origin, tmp_path)
    _ = writer.StoreWriter(store).install_pack(pack, index)
    first = _git(origin, "rev-parse", "HEAD~1").decode().strip()
    second = _git(origin, "rev-parse", "HEAD").decode().strip()
    kept = writer.StoreWriter(store)
    barrier = threading.Barrier(2, timeout=30)
    failures: list[BaseException] = []

    def _writer() -> None:
        try:
            _ = barrier.wait(timeout=30)
            kept.update_ref(
                b"refs/heads/race", ObjectId(bytes.fromhex(first)), expected=None
            )
        except writer.StoreWriteError as exc:
            if exc.cause not in (
                writer.StoreWriteCause.LOCKED,
                writer.StoreWriteCause.CHANGED,
            ):
                failures.append(exc)
        except BaseException as exc:  # noqa: BLE001 -- surfaced below
            failures.append(exc)

    def _pusher() -> None:
        try:
            _ = barrier.wait(timeout=30)
            _ = subprocess.run(
                [
                    "git",
                    "push",
                    "-q",
                    "--force",
                    str(store),
                    f"{second}:refs/heads/race",
                ],
                cwd=origin,
                env={
                    **os.environ,
                    "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_CONFIG_SYSTEM": "/dev/null",
                },
                capture_output=True,
                check=False,
                timeout=120,
            )
        except BaseException as exc:  # noqa: BLE001 -- surfaced below
            failures.append(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        first_done = pool.submit(_writer)
        second_done = pool.submit(_pusher)
        first_done.result(timeout=60)
        second_done.result(timeout=60)
    assert failures == []
    value = (store / "refs" / "heads" / "race").read_text(encoding="utf-8").strip()
    assert value in (first, second)
    assert len(bytes.fromhex(value)) == 20
    assert list(store.rglob("*.lock")) == []


def test_delete_of_packed_ref(tmp_path: Path) -> None:
    """A deleted packed ref is gone for git.

    The packed-refs rewrite drops the ref and its peel line, and the
    reflog records the delete.
    """
    _errors, _limits, _repository, urls, writer = _load()
    origin = _origin(tmp_path)
    pack, index = _pack_files(origin, tmp_path)
    store = _make_store(tmp_path, urls, writer)
    kept = writer.StoreWriter(store)
    _ = kept.install_pack(pack, index)
    head = _git(origin, "rev-parse", "HEAD").decode().strip()
    _ = kept.update_ref(
        b"refs/heads/main", ObjectId(bytes.fromhex(head)), expected=None
    )
    _ = _git(store, "pack-refs", "--all")
    assert (store / "packed-refs").exists()
    _ = kept.delete_ref(b"refs/heads/main", expected=ObjectId(bytes.fromhex(head)))
    assert _git(store, "for-each-ref").decode().strip() == ""
    assert b"refs/heads/main" not in (store / "packed-refs").read_bytes()
    log = store / "logs" / "refs" / "heads" / "main"
    assert "0" * 40 in log.read_text(encoding="utf-8")


def test_symlinked_ref_and_object_directories_refuse(tmp_path: Path) -> None:
    """Symlinked store directories are never followed on write.

    A planted symlink refuses the write, and nothing lands outside the
    store.
    """
    _errors, _limits, _repository, urls, writer = _load()
    origin = _origin(tmp_path)
    pack, index = _pack_files(origin, tmp_path)
    store = _make_store(tmp_path, urls, writer)
    head = _git(origin, "rev-parse", "HEAD").decode().strip()
    _ = writer.StoreWriter(store).install_pack(pack, index)
    outside = tmp_path / "outside"
    _ = outside.mkdir()
    heads = store / "refs" / "heads"
    _ = heads.rmdir()
    _ = heads.symlink_to(outside, target_is_directory=True)
    kept = writer.StoreWriter(store)
    with pytest.raises(writer.StoreWriteError) as exc_info:
        kept.update_ref(
            b"refs/heads/main", ObjectId(bytes.fromhex(head)), expected=None
        )
    assert exc_info.value.cause == writer.StoreWriteCause.UNSAFE_PATH
    assert list(outside.iterdir()) == []

    _ = heads.unlink()
    _ = heads.mkdir()
    pack_dir = store / "objects" / "pack"
    for child in pack_dir.iterdir():
        _ = child.unlink()
    _ = pack_dir.rmdir()
    _ = pack_dir.symlink_to(outside, target_is_directory=True)
    staged = tmp_path / "staged.pack"
    staged_index = tmp_path / "staged.idx"
    origin_packs = sorted((origin / ".git" / "objects" / "pack").glob("*.pack"))
    _ = staged.write_bytes(origin_packs[0].read_bytes())
    _ = staged_index.write_bytes(
        (origin_packs[0].parent / (origin_packs[0].stem + ".idx")).read_bytes()
    )
    with pytest.raises(writer.StoreWriteError) as pack_info:
        kept.install_pack(staged, staged_index)
    assert pack_info.value.cause == writer.StoreWriteCause.UNSAFE_PATH
    assert list(outside.iterdir()) == []


def test_invalid_ref_names_refuse(tmp_path: Path) -> None:
    """Ref names satisfy git's rules, in any encoding.

    Traversals and git's forbidden patterns refuse; a non-UTF-8 name that
    satisfies the rules is accepted.
    """
    _errors, _limits, _repository, urls, writer = _load()
    origin = _origin(tmp_path)
    store = _make_store(tmp_path, urls, writer)
    pack, index = _pack_files(origin, tmp_path)
    _ = writer.StoreWriter(store).install_pack(pack, index)
    head = _git(origin, "rev-parse", "HEAD").decode().strip()
    kept = writer.StoreWriter(store)
    bad = [
        b"../evil",
        b"refs/../evil",
        b"refs/heads//double",
        b"refs/heads/.",
        b"refs/heads/x.lock",
        b"refs/heads/a..b",
        b"refs/heads/a b",
        b"refs/heads/@{x}",
        b"@",
        b"refs/heads/trailing/",
        b"/refs/heads/leading",
    ]
    for name in bad:
        with pytest.raises(writer.StoreWriteError) as exc_info:
            kept.update_ref(name, ObjectId(bytes.fromhex(head)), expected=None)
        assert exc_info.value.cause == writer.StoreWriteCause.INVALID_REF_NAME

    weird = b"refs/heads/\xff\xfe-ok"
    _ = kept.update_ref(weird, ObjectId(bytes.fromhex(head)), expected=None)
    assert weird in _git(store, "for-each-ref", "--format=%(refname)").split()
