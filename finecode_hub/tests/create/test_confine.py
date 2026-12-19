"""Confined writes below a wrapper and the confined removal."""

from __future__ import annotations

import os
import shutil
from pathlib import Path, PurePosixPath

import pytest

from finecode_hub.create.confine import (
    ConfinedTree,
    CreateWriteFailed,
    DirIdentity,
    remove_wrapper,
)


def _identity(path: Path) -> DirIdentity:
    entry = os.stat(path)
    return DirIdentity(device=entry.st_dev, inode=entry.st_ino)


def _wrapper(tmp_path: Path) -> Path:
    wrapper = tmp_path / "wrapper"
    wrapper.mkdir()
    return wrapper


def test_writes_stay_below_the_wrapper_when_a_symlink_is_planted(
    tmp_path: Path,
) -> None:
    """A planted symlink fails the write naming the path, outside intact.

    Each planted shape — at a directory to make, at a file path, and
    as an intermediate directory — is refused, and nothing outside
    the wrapper is written.
    """
    wrapper = _wrapper(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    keep = outside / "keep"
    _ = keep.write_bytes(b"keep\n")
    _ = (wrapper / "home").symlink_to(outside, target_is_directory=True)
    with ConfinedTree.open(wrapper, _identity(wrapper)) as tree:
        with pytest.raises(CreateWriteFailed) as home_info:
            tree.make_dir(PurePosixPath("home"))
        assert home_info.value.path == wrapper / "home"
        tree.make_dir(PurePosixPath("a"))
        _ = (wrapper / "a" / "f").symlink_to(keep)
        with pytest.raises(CreateWriteFailed) as file_info:
            tree.write_file(PurePosixPath("a/f"), b"evil\n")
        assert file_info.value.path == wrapper / "a" / "f"
        _ = (wrapper / "x").symlink_to(outside, target_is_directory=True)
        with pytest.raises(CreateWriteFailed) as mid_info:
            tree.make_dir(PurePosixPath("x/y"))
        assert mid_info.value.path == wrapper / "x"
    assert keep.read_bytes() == b"keep\n"
    assert sorted(p.name for p in outside.iterdir()) == ["keep"]


def test_existing_entry_is_never_replaced(tmp_path: Path) -> None:
    """An existing entry is never overwritten or adopted silently.

    A file written twice, a pre-existing file at the path, and a
    directory the tree did not make all fail, leaving the existing
    bytes untouched.
    """
    wrapper = _wrapper(tmp_path)
    _ = (wrapper / "pre.txt").write_bytes(b"old\n")
    _ = (wrapper / "pre-dir").mkdir()
    with ConfinedTree.open(wrapper, _identity(wrapper)) as tree:
        tree.make_dir(PurePosixPath("d"))
        tree.write_file(PurePosixPath("d/f.txt"), b"new\n")
        with pytest.raises(CreateWriteFailed):
            tree.write_file(PurePosixPath("d/f.txt"), b"other\n")
        with pytest.raises(CreateWriteFailed) as pre_info:
            tree.write_file(PurePosixPath("pre.txt"), b"other\n")
        assert pre_info.value.path == wrapper / "pre.txt"
        with pytest.raises(CreateWriteFailed):
            tree.make_dir(PurePosixPath("pre-dir"))
    assert (wrapper / "d" / "f.txt").read_bytes() == b"new\n"
    assert (wrapper / "pre.txt").read_bytes() == b"old\n"


def test_remove_wrapper_deletes_nothing_outside(tmp_path: Path) -> None:
    """Confined removal deletes the wrapper's tree and nothing else.

    A symlink inside is unlinked, never entered; a wrapper replaced
    by a symlink, or by another directory, is refused and the
    replacement survives.
    """
    wrapper = _wrapper(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    keep = outside / "keep"
    _ = keep.write_bytes(b"keep\n")
    with ConfinedTree.open(wrapper, _identity(wrapper)) as tree:
        tree.make_dir(PurePosixPath("d"))
        tree.write_file(PurePosixPath("d/f.txt"), b"x\n")
        tree.make_symlink(PurePosixPath("d/link"), str(outside))
    remove_wrapper(wrapper, _identity(wrapper))
    assert not wrapper.exists()
    assert keep.read_bytes() == b"keep\n"

    wrapped = tmp_path / "wrapped"
    wrapped.mkdir()
    identity = _identity(wrapped)
    _ = shutil.rmtree(wrapped)
    _ = wrapped.symlink_to(outside, target_is_directory=True)
    with pytest.raises(CreateWriteFailed):
        remove_wrapper(wrapped, identity)
    assert keep.read_bytes() == b"keep\n"
    _ = wrapped.unlink()

    original = tmp_path / "original"
    original.mkdir()
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    _ = (replacement / "f.txt").write_bytes(b"stay\n")
    identity = _identity(original)
    _ = original.rename(tmp_path / "moved-original")
    _ = replacement.rename(wrapped)
    with pytest.raises(CreateWriteFailed):
        remove_wrapper(wrapped, identity)
    assert (wrapped / "f.txt").read_bytes() == b"stay\n"
