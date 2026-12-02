from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest


def _make_fake_env(root: Path) -> Path:
    if sys.platform == "win32":
        activate = root / "Scripts" / "activate.bat"
    else:
        activate = root / "bin" / "activate"
    activate.parent.mkdir(parents=True, exist_ok=True)
    activate.write_text(f"VIRTUAL_ENV={root}\n", encoding="utf-8")
    lib = root / "lib"
    lib.mkdir(parents=True, exist_ok=True)
    (lib / "file.txt").write_text("payload\n", encoding="utf-8")
    cache = lib / "__pycache__"
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "x.pyc").write_bytes(b"pyc")
    (lib / "y.pyc").write_bytes(b"pyc")
    target = Path("file.txt")
    try:
        (lib / "link").symlink_to(target)
    except OSError:
        pass
    return root


def _activate_path(root: Path) -> Path:
    if sys.platform == "win32":
        return root / "Scripts" / "activate.bat"
    return root / "bin" / "activate"


def test_copy_venv_copies_tree_without_bytecode(tmp_path: Path) -> None:
    from tests.venv_copies import copy_venv

    src = _make_fake_env(tmp_path / "src")
    dst = tmp_path / "dst"
    copy_venv(src, dst)
    assert (dst / "lib" / "file.txt").exists()
    link = dst / "lib" / "link"
    assert link.is_symlink()
    assert os.readlink(link) == "file.txt"
    assert not (dst / "lib" / "__pycache__").exists()
    assert list(dst.rglob("*.pyc")) == []


def test_copy_venv_records_new_path_in_activate(tmp_path: Path) -> None:
    from tests.venv_copies import copy_venv

    src = _make_fake_env(tmp_path / "src")
    dst = tmp_path / "dst"
    copy_venv(src, dst)
    content = _activate_path(dst).read_text(encoding="utf-8")
    assert str(dst) in content
    assert str(src) not in content
    assert str(src) in _activate_path(src).read_text(encoding="utf-8")


def test_copy_venv_for_test_without_scope_raises(tmp_path: Path) -> None:
    from tests.venv_copies import copy_venv_for_test

    src = _make_fake_env(tmp_path / "src")
    dst = tmp_path / "dst"
    with pytest.raises(RuntimeError, match="per_test_venv_copies"):
        copy_venv_for_test(src, dst)
    assert not dst.exists()


def test_scope_removes_copies_on_normal_exit(tmp_path: Path) -> None:
    from tests.venv_copies import copy_venv_for_test, per_test_venv_copies

    src = _make_fake_env(tmp_path / "src")
    sibling = tmp_path / "sibling.txt"
    sibling.write_text("keep\n", encoding="utf-8")
    parent = tmp_path / "copies"
    parent.mkdir()
    with per_test_venv_copies():
        first = copy_venv_for_test(src, parent / "a")
        second = copy_venv_for_test(src, parent / "b")
        assert first.exists() and second.exists()
    assert not (parent / "a").exists()
    assert not (parent / "b").exists()
    assert sibling.exists()
    assert parent.exists()


def test_scope_removes_copies_when_body_raises(tmp_path: Path) -> None:
    from tests.venv_copies import copy_venv_for_test, per_test_venv_copies

    src = _make_fake_env(tmp_path / "src")
    dst = tmp_path / "dst"
    with pytest.raises(ValueError, match="boom"):
        with per_test_venv_copies():
            copy_venv_for_test(src, dst)
            raise ValueError("boom")
    assert not dst.exists()


def test_copy_venv_for_test_refuses_beyond_max(tmp_path: Path) -> None:
    from tests.venv_copies import (
        MAX_VENV_COPIES_PER_TEST,
        copy_venv_for_test,
        per_test_venv_copies,
    )

    src = _make_fake_env(tmp_path / "src")
    with per_test_venv_copies():
        for index in range(MAX_VENV_COPIES_PER_TEST):
            copy_venv_for_test(src, tmp_path / f"copy-{index}")
        refused = tmp_path / "copy-refused"
        with pytest.raises(RuntimeError, match="MAX_VENV_COPIES_PER_TEST"):
            copy_venv_for_test(src, refused)
        assert not refused.exists()


def test_nested_scope_raises(tmp_path: Path) -> None:
    from tests.venv_copies import per_test_venv_copies

    with per_test_venv_copies():
        with pytest.raises(RuntimeError):
            with per_test_venv_copies():
                pass


def test_remove_venv_copy_missing_path_is_silent(
    tmp_path: Path, recwarn: pytest.WarningsRecorder
) -> None:
    from tests.venv_copies import remove_venv_copy

    remove_venv_copy(tmp_path / "does-not-exist")
    assert len(recwarn.list) == 0


def test_remove_venv_copy_warns_when_deletion_fails(tmp_path: Path) -> None:
    from tests.venv_copies import VenvCopyCleanupWarning, remove_venv_copy

    if sys.platform == "win32" or os.geteuid() == 0:
        pytest.skip("chmod does not block deletion here")
    from tests.venv_copies import copy_venv

    src = _make_fake_env(tmp_path / "src")
    dst = tmp_path / "dst"
    copy_venv(src, dst)
    locked = dst / "locked"
    locked.mkdir()
    (locked / "file.txt").write_text("x\n", encoding="utf-8")
    locked.chmod(0o500)
    try:
        with pytest.warns(VenvCopyCleanupWarning) as record:
            remove_venv_copy(dst)
        assert len(record.list) == 1
        assert str(dst) in str(record.list[0].message)
    finally:
        locked.chmod(0o700)


def test_venv_copy_size_counts_only_copied_entries(tmp_path: Path) -> None:
    from tests.venv_copies import venv_copy_size

    src = _make_fake_env(tmp_path / "src")
    expected = 0
    for path in src.rglob("*"):
        relative = path.relative_to(src)
        if any(part == "__pycache__" for part in relative.parts):
            continue
        if path.name.endswith(".pyc") and path.is_file() and not path.is_symlink():
            continue
        expected += path.lstat().st_size
    assert venv_copy_size(src) == expected


def test_measure_free_space_required_bytes(tmp_path: Path) -> None:
    from tests.venv_copies import (
        FREE_SPACE_MARGIN_BYTES,
        MAX_VENV_COPIES_PER_TEST,
        measure_free_space,
        venv_copy_size,
    )

    src = _make_fake_env(tmp_path / "src")
    check = measure_free_space(tmp_path, src)
    assert check.path == tmp_path
    assert check.free_bytes > 0
    assert check.required_bytes == (
        MAX_VENV_COPIES_PER_TEST * venv_copy_size(src) + FREE_SPACE_MARGIN_BYTES
    )


def test_exit_on_shortfall_reports_path_and_sizes(tmp_path: Path) -> None:
    from tests.venv_copies import FreeSpaceCheck, exit_on_shortfall

    check = FreeSpaceCheck(
        path=tmp_path,
        free_bytes=1_000_000,
        required_bytes=3_000_000,
        copies=4,
        venv_bytes=500_000,
    )
    with pytest.raises(pytest.exit.Exception) as excinfo:
        exit_on_shortfall(check)
    reason = excinfo.value.msg
    assert str(tmp_path) in reason
    assert "free 1 MB" in reason
    assert "required 3 MB" in reason
    assert "short by 2 MB" in reason


def test_exit_on_shortfall_returns_when_enough(tmp_path: Path) -> None:
    from tests.venv_copies import FreeSpaceCheck, exit_on_shortfall

    check = FreeSpaceCheck(
        path=tmp_path,
        free_bytes=3_000_000,
        required_bytes=3_000_000,
        copies=4,
        venv_bytes=500_000,
    )
    assert exit_on_shortfall(check) is None
