"""The Hub reads git objects without running git on the clone or store.

Every object the library returns must hash to its name, match what git
itself reports, and refuse forged, over-limit or unreadable state with a
named cause instead of an escaped exception. A damaged copy must never
hide an intact one.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import os
import struct
import subprocess
import zlib
from collections.abc import Generator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


def _load() -> tuple[ModuleType, ModuleType, ModuleType, ModuleType]:
    # Deferred so each red test fails with ModuleNotFoundError on
    # finecode_hub.gitsafe instead of a single collection error.
    from finecode_hub.gitsafe import errors, limits, objects, repository  # noqa: PLC0415, I001

    return errors, limits, objects, repository


@contextlib.contextmanager
def _refuses(errors: ModuleType, name: str) -> Generator[None, None, None]:
    """Assert the body fails with the named refusal cause."""
    with pytest.raises(errors.GitSafetyError) as exc_info:
        yield
    assert exc_info.value.cause == errors.ReadRefusalCause[name]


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
    path.mkdir(parents=True, exist_ok=True)
    _ = _git(path, "init", "-q")
    _ = _git(path, "config", "user.name", "Test")
    _ = _git(path, "config", "user.email", "test@example.com")
    _ = _git(path, "config", "commit.gpgsign", "false")
    return path


def _commit_all(repo: Path, message: str) -> None:
    _ = _git(repo, "add", "-A")
    _ = _git(repo, "commit", "-q", "-m", message)


def _fixture_repo(
    path: Path,
) -> tuple[ModuleType, ModuleType, ModuleType, ModuleType, Path, Any, Any]:
    """A repo with loose objects, a packed delta chain and all basic types."""
    errors, limits, objects, repository = _load()
    repo = _init_repo(path)
    _ = (repo / "README.md").write_text("hello\n", encoding="utf-8")
    big = "".join(f"value = {index}\n" for index in range(400))
    _ = (repo / "data.txt").write_text(big, encoding="utf-8")
    script = repo / "run.sh"
    _ = script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    script.chmod(0o755)
    (repo / "link").symlink_to("README.md")
    nested = repo / "sub"
    nested.mkdir()
    _ = (nested / "nested.txt").write_text("nested\n", encoding="utf-8")
    _commit_all(repo, "first")
    _ = (repo / "data.txt").write_text(big + "extra = 1\n", encoding="utf-8")
    _commit_all(repo, "second")
    _ = _git(repo, "tag", "-a", "-m", "release", "v1")
    _ = _git(repo, "repack", "-a", "-d", "-q")
    _ = (repo / "loose.txt").write_text("stays loose\n", encoding="utf-8")
    _commit_all(repo, "third")
    bounds = limits.Limits()
    opened = repository.open_bare(
        repo / ".git", limits=bounds, budget=limits.Budget(120.0)
    )
    return errors, limits, objects, repository, repo, bounds, opened


def _all_objects(repo: Path) -> list[tuple[bytes, str, int]]:
    out = _git(
        repo,
        "cat-file",
        "--batch-all-objects",
        "--batch-check=%(objectname) %(objecttype) %(objectsize)",
    )
    entries = []
    for line in out.decode("utf-8").splitlines():
        oid_hex, kind, size = line.split()
        entries.append((bytes.fromhex(oid_hex), kind, int(size)))
    return entries


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _pack_object_header(kind: int, size: int) -> bytes:
    out = bytearray()
    first = (kind << 4) | (size & 0x0F)
    size >>= 4
    if size:
        first |= 0x80
    out.append(first)
    while size:
        byte = size & 0x7F
        size >>= 7
        if size:
            byte |= 0x80
        out.append(byte)
    return bytes(out)


def _write_chain_pack(pack_dir: Path, generations: int) -> list[bytes]:
    """A pack with a base blob and a reference-delta chain; returns raw oids."""
    base = b"base:" + b"." * 100
    payloads = [base]
    for index in range(1, generations + 1):
        payloads.append(payloads[-1] + bytes([48 + index]))
    oids = [
        hashlib.sha1(b"blob %d\0" % len(payload) + payload).digest()
        for payload in payloads
    ]
    encoded = b"PACK" + struct.pack(">LL", 2, len(payloads))
    offsets: list[int] = []
    slices: list[tuple[bytes, bytes]] = []
    for depth, payload in enumerate(payloads):
        if depth == 0:
            header = _pack_object_header(3, len(payload))
            stored = header + zlib.compress(payload)
        else:
            previous = payloads[depth - 1]
            delta = _encode_varint(len(previous))
            delta += _encode_varint(len(payload))
            delta += bytes([0x90, len(previous) & 0xFF, 0x01]) + payload[-1:]
            header = _pack_object_header(7, len(delta))
            stored = header + oids[depth - 1] + zlib.compress(delta)
        offsets.append(len(encoded))
        encoded += stored
        slices.append((oids[depth], stored))
    trailer = hashlib.sha1(encoded).digest()
    encoded += trailer
    _ = (pack_dir / "pack-chain.pack").write_bytes(encoded)
    order = sorted(range(len(oids)), key=lambda i: oids[i])
    counts = [0] * 256
    for oid in oids:
        counts[oid[0]] += 1
    fanout = bytearray()
    total = 0
    for byte in range(256):
        total += counts[byte]
        fanout += struct.pack(">L", total)
    index = bytearray(b"\xfftOc\x00\x00\x00\x02")
    index += bytes(fanout)
    for rank in order:
        index += oids[rank]
    for depth in order:
        index += struct.pack(">L", zlib.crc32(slices[depth][1]) & 0xFFFFFFFF)
    for depth in order:
        index += struct.pack(">L", offsets[depth])
    index += trailer
    index += hashlib.sha1(bytes(index)).digest()
    _ = (pack_dir / "pack-chain.idx").write_bytes(bytes(index))
    return oids


def test_reads_loose_packed_and_delta_objects_like_git(tmp_path: Path) -> None:
    """Every stored object matches git's own reading of the same repository.

    A reader that disagrees with git about an object's type or bytes would
    misjudge worktree state, so each object is compared with ``git cat-file``.
    """
    _errors, _limits, objects, _repository, repo, _bounds, opened = _fixture_repo(
        tmp_path / "repo"
    )
    with opened:
        for oid, kind, _size in _all_objects(repo):
            found = opened.objects.read(objects.ObjectId(oid))
            assert found.kind.value == kind
            assert found.data == _git(repo, "cat-file", kind, oid.hex())


def test_tree_commit_and_tag_parse_like_git(tmp_path: Path) -> None:
    """Trees, commits and tags expose the same structure git reports.

    The removal check walks trees and follows commit parents, so entry
    modes, names, links and targets must equal ``git ls-tree`` and
    ``git cat-file -p`` on the same objects.
    """
    errors, _limits, objects, _repository, repo, _bounds, opened = _fixture_repo(
        tmp_path / "repo"
    )
    with opened:
        head_tree = _git(repo, "rev-parse", "HEAD^{tree}").decode().strip()
        raw_tree = _git(repo, "cat-file", "tree", head_tree)
        entries = objects.parse_tree(raw_tree)
        listed = _git(repo, "ls-tree", head_tree).decode().splitlines()
        assert len(entries) == len(listed)
        for entry, line in zip(entries, listed, strict=True):
            meta, name = line.split("\t")
            mode_text, _kind_text, oid_hex = meta.split()
            assert entry.mode == objects.FileMode(int(mode_text, 8))
            assert entry.name == name.encode("utf-8")
            assert entry.oid == bytes.fromhex(oid_hex)
        raw_commit = _git(repo, "cat-file", "commit", "HEAD")
        links = objects.parse_commit(raw_commit)
        assert links.tree == bytes.fromhex(head_tree)
        parents = (
            _git(repo, "rev-list", "--parents", "-n", "1", "HEAD").decode().split()[1:]
        )
        assert [item.hex() for item in links.parents] == parents
        raw_tag = _git(repo, "cat-file", "tag", "v1")
        target = objects.parse_tag(raw_tag)
        tag_lines = raw_tag.split(b"\n")
        assert target.oid == bytes.fromhex(tag_lines[0].split(b" ")[1].decode())
        assert target.kind.value == tag_lines[1].split(b" ")[1].decode()

        legacy = objects.parse_tree(b"100664 file.txt\0" + bytes(20))
        assert legacy[0].mode == objects.FileMode.REGULAR
        with _refuses(errors, "CORRUPT"):
            _ = objects.parse_tree(b"100777 file.txt\0" + bytes(20))


def test_forged_loose_object_alone_is_corrupt(tmp_path: Path) -> None:
    """A loose file whose bytes do not hash to its name is refused.

    Accepting it would let a planted file masquerade as repository content.
    """
    errors, limits, objects, repository = _load()
    repo = _init_repo(tmp_path / "repo")
    _ = (repo / "a.txt").write_text("content a\n", encoding="utf-8")
    _commit_all(repo, "first")
    oid_hex = _git(repo, "rev-parse", "HEAD:a.txt").decode().strip()
    blob = repo / ".git" / "objects" / oid_hex[:2] / oid_hex[2:]
    forged_hex = "ab" + "0" * 38
    forged = repo / ".git" / "objects" / "ab" / ("0" * 38)
    forged.parent.mkdir(exist_ok=True)
    _ = forged.write_bytes(blob.read_bytes())
    bounds = limits.Limits()
    with (
        repository.open_bare(
            repo / ".git", limits=bounds, budget=limits.Budget(120.0)
        ) as opened,
        _refuses(errors, "CORRUPT"),
    ):
        _ = opened.objects.read(objects.ObjectId(bytes.fromhex(forged_hex)))


def test_forged_copy_is_bypassed_by_a_true_one(tmp_path: Path) -> None:
    """A forged loose file does not hide an intact packed copy of the object.

    The lookup must be served by the copy that verifies, not fail because
    one copy is damaged.
    """
    _errors, limits, objects, repository = _load()
    repo = _init_repo(tmp_path / "repo")
    _ = (repo / "a.txt").write_text("content a\n", encoding="utf-8")
    _commit_all(repo, "first")
    oid_hex = _git(repo, "rev-parse", "HEAD:a.txt").decode().strip()
    _ = _git(repo, "repack", "-a", "-d", "-q")
    blob = repo / ".git" / "objects" / oid_hex[:2] / oid_hex[2:]
    blob.parent.mkdir(parents=True, exist_ok=True)
    _ = blob.write_bytes(zlib.compress(b"blob 9\0forged!!!"))
    bounds = limits.Limits()
    with repository.open_bare(
        repo / ".git", limits=bounds, budget=limits.Budget(120.0)
    ) as opened:
        found = opened.objects.read(objects.ObjectId(bytes.fromhex(oid_hex)))
        assert found.data == b"content a\n"


def test_object_over_size_limit_refuses(tmp_path: Path) -> None:
    """Objects larger than the limit, including lying headers, are refused.

    An unbounded read would let a crafted repository exhaust the Hub's
    memory, so both the declared and the actual size are bounded.
    """
    errors, limits, objects, repository = _load()
    repo = _init_repo(tmp_path / "repo")
    _ = (repo / "big.txt").write_text("x" * 100 + "\n", encoding="utf-8")
    _commit_all(repo, "first")
    oid_hex = _git(repo, "rev-parse", "HEAD:big.txt").decode().strip()
    tiny = limits.Limits(max_object_bytes=16)
    with (
        repository.open_bare(
            repo / ".git", limits=tiny, budget=limits.Budget(120.0)
        ) as opened,
        _refuses(errors, "LIMIT_EXCEEDED"),
    ):
        _ = opened.objects.read(objects.ObjectId(bytes.fromhex(oid_hex)))

    lying = b"blob 1000000\0hi"
    lying_oid = hashlib.sha1(lying).digest()
    loose = repo / ".git" / "objects" / lying_oid.hex()[:2]
    loose.mkdir(exist_ok=True)
    _ = (loose / lying_oid.hex()[2:]).write_bytes(zlib.compress(lying))
    with (
        repository.open_bare(
            repo / ".git", limits=tiny, budget=limits.Budget(120.0)
        ) as opened,
        _refuses(errors, "LIMIT_EXCEEDED"),
    ):
        _ = opened.objects.read(objects.ObjectId(lying_oid))


def test_delta_chain_over_depth_refuses(tmp_path: Path) -> None:
    """A delta chain deeper than the limit is refused instead of recursing.

    Unbounded delta resolution would let a crafted pack exhaust the Hub's
    stack or time, so the chain depth is bounded.
    """
    errors, limits, objects, repository = _load()
    repo = tmp_path / "bare"
    _ = _git(tmp_path, "init", "-q", "--bare", str(repo))
    oids = _write_chain_pack(repo / "objects" / "pack", 5)
    expected_tip = b"base:" + b"." * 100 + b"12345"
    assert _git(repo, "cat-file", "-p", oids[-1].hex()) == expected_tip
    shallow = limits.Limits(max_delta_depth=2)
    with repository.open_bare(
        repo, limits=shallow, budget=limits.Budget(120.0)
    ) as opened:
        with _refuses(errors, "LIMIT_EXCEEDED"):
            _ = opened.objects.read(objects.ObjectId(oids[-1]))
        near = opened.objects.read(objects.ObjectId(oids[2]))
        assert near.data == b"base:" + b"." * 100 + b"12"


def test_truncated_or_bit_flipped_pack_gives_cause(tmp_path: Path) -> None:
    """A damaged pack fails lookups with a named cause, never an exception.

    A truncated or flipped pack must surface as a refusal the caller can
    attribute, not a traceback from inside the parser.
    """
    errors, limits, objects, repository = _load()
    repo = _init_repo(tmp_path / "repo")
    _ = (repo / "a.txt").write_text("content a\n", encoding="utf-8")
    _commit_all(repo, "first")
    _ = _git(repo, "repack", "-a", "-d", "-q")
    oid_hex = _git(repo, "rev-parse", "HEAD:a.txt").decode().strip()
    packs = sorted((repo / ".git" / "objects" / "pack").glob("*.pack"))
    assert packs
    intact = packs[0].read_bytes()
    packs[0].chmod(0o644)
    _ = packs[0].write_bytes(intact[: len(intact) // 2])
    bounds = limits.Limits()
    with (
        repository.open_bare(
            repo / ".git", limits=bounds, budget=limits.Budget(120.0)
        ) as opened,
        _refuses(errors, "CORRUPT"),
    ):
        _ = opened.objects.read(objects.ObjectId(bytes.fromhex(oid_hex)))
    flipped = (
        intact[: len(intact) // 3]
        + bytes([intact[len(intact) // 3] ^ 0xFF])
        + intact[len(intact) // 3 + 1 :]
    )
    packs[0].chmod(0o644)
    _ = packs[0].write_bytes(flipped)
    with (
        repository.open_bare(
            repo / ".git", limits=bounds, budget=limits.Budget(120.0)
        ) as opened,
        _refuses(errors, "CORRUPT"),
    ):
        _ = opened.objects.read(objects.ObjectId(bytes.fromhex(oid_hex)))


def test_damaged_pack_does_not_stop_other_objects(tmp_path: Path) -> None:
    """Objects served by intact copies still read when one pack is damaged.

    One damaged pack must not make the whole store unreadable.
    """
    errors, limits, objects, repository = _load()
    repo = _init_repo(tmp_path / "repo")
    _ = (repo / "a.txt").write_text("content a\n", encoding="utf-8")
    _ = (repo / "b.txt").write_text("content b\n", encoding="utf-8")
    _commit_all(repo, "first")
    _ = _git(repo, "repack", "-a", "-d", "-q")
    oid_a = _git(repo, "rev-parse", "HEAD:a.txt").decode().strip()
    oid_b = _git(repo, "rev-parse", "HEAD:b.txt").decode().strip()
    loose_parent = repo / ".git" / "objects" / oid_a[:2]
    loose_parent.mkdir(exist_ok=True)
    _ = (loose_parent / oid_a[2:]).write_bytes(zlib.compress(b"blob 10\0content a\n"))
    packs = sorted((repo / ".git" / "objects" / "pack").glob("*.pack"))
    packs[0].chmod(0o644)
    _ = packs[0].write_bytes(packs[0].read_bytes()[:10])
    bounds = limits.Limits()
    with repository.open_bare(
        repo / ".git", limits=bounds, budget=limits.Budget(120.0)
    ) as opened:
        assert (
            opened.objects.read(objects.ObjectId(bytes.fromhex(oid_a))).data
            == b"content a\n"
        )
        with _refuses(errors, "CORRUPT"):
            _ = opened.objects.read(objects.ObjectId(bytes.fromhex(oid_b)))


def test_symlinked_object_directory_refuses(tmp_path: Path) -> None:
    """A symlink planted inside the object store is never followed.

    Following it would let a crafted repository redirect reads outside the
    store, so the lookup is refused.
    """
    errors, limits, objects, repository = _load()
    repo = _init_repo(tmp_path / "repo")
    _ = (repo / "a.txt").write_text("content a\n", encoding="utf-8")
    _commit_all(repo, "first")
    oid_hex = _git(repo, "rev-parse", "HEAD:a.txt").decode().strip()
    fanout = repo / ".git" / "objects" / oid_hex[:2]
    spare = tmp_path / "spare"
    spare.mkdir()
    for child in fanout.iterdir():
        _ = child.rename(spare / child.name)
    fanout.rmdir()
    fanout.symlink_to(spare, target_is_directory=True)
    bounds = limits.Limits()
    with (
        repository.open_bare(
            repo / ".git", limits=bounds, budget=limits.Budget(120.0)
        ) as opened,
        _refuses(errors, "UNSAFE_PATH"),
    ):
        _ = opened.objects.read(objects.ObjectId(bytes.fromhex(oid_hex)))


def test_fifo_object_refuses_without_blocking(tmp_path: Path) -> None:
    """A FIFO planted at an object path is refused without ever blocking.

    Opening it for reading would hang the Hub, so the file type is checked
    before anything is opened.
    """
    errors, limits, objects, repository = _load()
    repo = _init_repo(tmp_path / "repo")
    _ = (repo / "a.txt").write_text("content a\n", encoding="utf-8")
    _commit_all(repo, "first")
    oid_hex = _git(repo, "rev-parse", "HEAD:a.txt").decode().strip()
    loose = repo / ".git" / "objects" / oid_hex[:2] / oid_hex[2:]
    loose.unlink()
    os.mkfifo(loose)
    bounds = limits.Limits()
    with repository.open_bare(
        repo / ".git", limits=bounds, budget=limits.Budget(120.0)
    ) as opened:
        needle = objects.ObjectId(bytes.fromhex(oid_hex))
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(opened.objects.read, needle)
            try:
                _ = future.result(timeout=30)
            except errors.GitSafetyError as failure:
                assert failure.cause == errors.ReadRefusalCause.UNSAFE_PATH
            else:
                raise AssertionError("expected UNSAFE_PATH")


def test_bare_alternate_is_not_followed(tmp_path: Path) -> None:
    """A planted alternate never extends what the bare reader can see.

    Following it would let one store expose another store's objects to
    every workspace of the product, so only the store itself is read.
    """
    _errors, limits, objects, repository = _load()
    origin = _init_repo(tmp_path / "origin")
    _ = (origin / "secret.txt").write_text("secret\n", encoding="utf-8")
    _commit_all(origin, "first")
    secret_hex = _git(origin, "rev-parse", "HEAD:secret.txt").decode().strip()
    store = tmp_path / "store.git"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(store))
    other = tmp_path / "other.git"
    _ = _git(tmp_path, "init", "-q", "--bare", str(other))
    info = other / "objects" / "info"
    info.mkdir(parents=True, exist_ok=True)
    _ = (info / "alternates").write_text(
        str(store / "objects") + "\n", encoding="utf-8"
    )
    bounds = limits.Limits()
    with repository.open_bare(
        other, limits=bounds, budget=limits.Budget(120.0)
    ) as opened:
        assert opened.objects.kind(objects.ObjectId(bytes.fromhex(secret_hex))) is None


def test_spent_budget_refuses(tmp_path: Path) -> None:
    """An exhausted or cancelled budget stops reads with a named cause.

    Without a bound, one slow store would hold the check past its deadline,
    so reads fail closed when the budget is spent.
    """
    errors, limits, _objects, repository = _load()
    repo = _init_repo(tmp_path / "repo")
    _ = (repo / "a.txt").write_text("content a\n", encoding="utf-8")
    _commit_all(repo, "first")
    bounds = limits.Limits()
    with _refuses(errors, "LIMIT_EXCEEDED"):
        _ = repository.open_bare(
            repo / ".git", limits=bounds, budget=limits.Budget(0.0)
        )
    with _refuses(errors, "CANCELLED"):
        _ = repository.open_bare(
            repo / ".git",
            limits=bounds,
            budget=limits.Budget(120.0, cancelled=lambda: True),
        )
