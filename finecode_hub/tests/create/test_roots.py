"""The host templates root: where it may lie and what it may supply."""

from __future__ import annotations

import os
import typing
from pathlib import Path, PurePosixPath

import pytest
from finecode_jsonrpc import JsonObject

from finecode_hub.create.roots import (
    HostDirCause,
    ProtectedPaths,
    check_host_root,
    host_entry,
)
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.limits import Budget
from finecode_hub.products.reader import UnsuppliedCause


def _protected(tmp_path: Path) -> ProtectedPaths:
    return ProtectedPaths(
        layout_root=tmp_path / "L",
        state_dir=tmp_path / "state",
        endpoints_root=tmp_path / "endpoints",
    )


def _refusal(path: Path, protected: ProtectedPaths, mountinfo: str = "") -> HubRefusal:
    with pytest.raises(HubRefusal) as exc_info:
        check_host_root(path, protected, mountinfo)
    assert exc_info.value.reason is ReasonName.TEMPLATES_HOST_DIR_UNUSABLE
    assert exc_info.value.concerns.get("path") == str(path)
    return exc_info.value


def test_host_root_refusals_name_the_directory_and_cause(tmp_path: Path) -> None:
    """A host directory in a forbidden place is refused naming it.

    Missing, symlinked, non-directory, inside the layout root,
    containing it, under the state directory or under the endpoints
    root would let a template read or write where it must not.
    """
    protected = _protected(tmp_path)
    for directory in (
        protected.layout_root,
        protected.state_dir,
        protected.endpoints_root,
    ):
        _ = directory.mkdir(parents=True)
    host = tmp_path / "host"
    _ = host.mkdir()
    check_host_root(host, protected, "")  # a plain outside directory passes
    cases = [
        (tmp_path / "absent", HostDirCause.MISSING),
        (protected.layout_root / "inner", HostDirCause.UNDER_LAYOUT_ROOT),
        (tmp_path, HostDirCause.CONTAINS_LAYOUT_ROOT),
        (protected.state_dir / "sub", HostDirCause.UNDER_STATE_DIR),
        (protected.endpoints_root / "sub", HostDirCause.UNDER_ENDPOINTS),
    ]
    (protected.state_dir / "sub").mkdir()
    (protected.endpoints_root / "sub").mkdir()
    (protected.layout_root / "inner").mkdir()
    for path, cause in cases:
        refusal = _refusal(path, protected)
        assert refusal.concerns.get("cause") == cause.value, path
    link = tmp_path / "link"
    _ = link.symlink_to(host, target_is_directory=True)
    assert _refusal(link, protected).concerns.get("cause") == HostDirCause.SYMLINK.value
    afile = tmp_path / "afile"
    _ = afile.write_bytes(b"x")
    assert (
        _refusal(afile, protected).concerns.get("cause")
        == HostDirCause.NOT_DIRECTORY.value
    )


def test_host_dir_reason_round_trips() -> None:
    """The host-directory refusal survives the wire unchanged.

    The client must show the same reason, path and cause the Hub
    refused with, so the operator can move the directory.
    """
    refusal = HubRefusal(
        ReasonName.TEMPLATES_HOST_DIR_UNUSABLE,
        "bad",
        path="/somewhere",
        cause=HostDirCause.MISSING.value,
    )
    parsed = HubRefusal.from_wire(typing.cast(JsonObject, refusal.to_wire()))
    assert parsed is not None
    assert parsed.reason is ReasonName.TEMPLATES_HOST_DIR_UNUSABLE
    assert parsed.concerns.get("path") == "/somewhere"
    assert parsed.concerns.get("cause") == HostDirCause.MISSING.value


def test_mount_reaching_a_protected_path_is_refused_and_others_pass(
    tmp_path: Path,
) -> None:
    """A bind mount under the host directory may not reach protected paths.

    Root privileges are not needed to judge this: the mount table text
    says which filesystem path each mount exposes, and only a mount on
    the protected path's device exposing that path (or above/below it)
    reaches it.
    """
    protected = _protected(tmp_path)
    host = tmp_path / "host"
    _ = host.mkdir()
    layout_root = str(protected.layout_root)
    state_dir = str(protected.state_dir)
    root_mount = "0 0 8:1 / / rw - ext4 /dev/sda rw\n"

    def mount(device: str, root: str, point: str) -> str:
        return f"9 0 {device} {root} {point} rw - ext4 /dev/x rw\n"

    refused = [
        mount("8:1", f"{layout_root}/x", str(host / "sub")),
        mount("8:1", str(tmp_path), str(host / "sub")),
        mount("8:1", state_dir, str(host / "sub")),
    ]
    for text in refused:
        refusal = _refusal(host, protected, root_mount + text)
        assert refusal.concerns.get("cause") == HostDirCause.MOUNT_REACHES.value
    passed = [
        mount("8:1", str(tmp_path / "other"), str(host / "sub")),
        mount("8:2", layout_root, str(host / "sub")),
    ]
    for text in passed:
        check_host_root(host, protected, root_mount + text)


def test_host_entry_kinds(tmp_path: Path) -> None:
    """The host root answers absent, supplied, or unsupplied per entry.

    A missing component or a file where a directory is expected passes
    to the next root; a symlink, a non-regular file, an unreadable or
    an over-bound file at the path refuses with its cause.
    """
    host = tmp_path / "host"
    source = host / "source"
    _ = source.mkdir(parents=True)
    _ = (source / ".env").write_bytes(b"host\n")
    _ = (source / "link").symlink_to(source / ".env")
    _ = (source / "dir").mkdir()
    _ = os.mkfifo(source / "fifo")
    _ = (source / "locked").write_bytes(b"x\n")
    _ = (source / "locked").chmod(0o000)
    _ = (source / "big").write_bytes(b"x" * (1024 * 1024 + 1))
    budget = Budget(60.0)
    assert (
        host_entry(host, PurePosixPath("source/missing"), budget=budget).kind.name
        == "ABSENT"
    )
    afile_host = tmp_path / "filehost"
    _ = afile_host.write_bytes(b"x")
    assert (
        host_entry(afile_host, PurePosixPath("source/.env"), budget=budget).kind.name
        == "ABSENT"
    )
    supplied = host_entry(host, PurePosixPath("source/.env"), budget=budget)
    assert supplied.kind.name == "FILE"
    assert supplied.data == b"host\n"
    linkdir = host / "slink"
    _ = linkdir.symlink_to(source, target_is_directory=True)
    cases = [
        ("source/link", UnsuppliedCause.SYMLINK),
        ("slink/.env", UnsuppliedCause.SYMLINK),
        ("source/dir", UnsuppliedCause.NOT_REGULAR),
        ("source/fifo", UnsuppliedCause.NOT_REGULAR),
        ("source/locked", UnsuppliedCause.UNREADABLE),
        ("source/big", UnsuppliedCause.TOO_LARGE),
    ]
    for relative, cause in cases:
        got = host_entry(host, PurePosixPath(relative), budget=budget)
        assert got.kind.name == "UNSUPPLIED", relative
        assert got.cause is cause, relative
    _ = (source / "locked").chmod(0o644)
