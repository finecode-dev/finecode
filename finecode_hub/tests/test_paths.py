"""Install identity and state-directory paths (Task 1.5)."""

from __future__ import annotations

import os
import pwd
import stat
from pathlib import Path

import pytest

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.paths import (
    HubPaths,
    InstallIdentity,
    check_socket_path,
    ensure_state_dir,
)


def _paths_at(state_dir: Path) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity(id="0" * 16, prefix=state_dir),
    )


def test_repositories_dir_under_state_dir(tmp_path: Path) -> None:
    assert (
        _paths_at(tmp_path / "state").repositories_dir
        == tmp_path / "state" / "repositories"
    )


def test_state_dir_from_passwd_not_home_or_xdg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other_home = tmp_path / "home"
    other_xdg = tmp_path / "xdg"
    other_home.mkdir()
    other_xdg.mkdir()
    monkeypatch.setenv("HOME", str(other_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(other_xdg))
    expected = (
        Path(pwd.getpwuid(os.geteuid()).pw_dir) / ".local" / "state" / "finecode-hub"
    )
    assert HubPaths.for_current_install().state_dir == expected


def test_install_id_stable_across_symlinked_prefix(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    link = tmp_path / "link"
    link.symlink_to(first, target_is_directory=True)
    assert InstallIdentity.of_prefix(link).id == InstallIdentity.of_prefix(first).id
    assert InstallIdentity.of_prefix(first).id != InstallIdentity.of_prefix(second).id
    assert InstallIdentity.of_prefix(link).prefix == first.resolve()
    assert len(InstallIdentity.of_prefix(first).id) == 16


def test_ensure_state_dir_creates_0700_and_refuses_unsafe(tmp_path: Path) -> None:
    paths = _paths_at(tmp_path / "state")
    ensure_state_dir(paths)
    for directory in (paths.state_dir, paths.shared_dir, paths.install_dir):
        assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700

    os.chmod(paths.state_dir, 0o755)
    with pytest.raises(HubRefusal) as exc_info:
        ensure_state_dir(paths)
    assert exc_info.value.reason.value == ReasonName.STATE_DIR_UNSAFE.value
    assert exc_info.value.concerns.get("path") == str(paths.state_dir)
    assert stat.S_IMODE(os.stat(paths.state_dir).st_mode) == 0o755
    os.chmod(paths.state_dir, 0o700)

    real = tmp_path / "real"
    real.mkdir()
    linked_state = tmp_path / "linked-state"
    linked_state.symlink_to(real, target_is_directory=True)
    with pytest.raises(HubRefusal) as link_info:
        ensure_state_dir(_paths_at(linked_state))
    assert link_info.value.reason.value == ReasonName.STATE_DIR_UNSAFE.value
    assert link_info.value.concerns.get("path") == str(linked_state)
    assert linked_state.is_symlink()

    install_parent = paths.install_dir.parent
    paths.install_dir.rmdir()
    _ = paths.install_dir.write_text("not a dir")
    with pytest.raises(HubRefusal) as file_info:
        ensure_state_dir(paths)
    assert file_info.value.reason.value == ReasonName.STATE_DIR_UNSAFE.value
    assert file_info.value.concerns.get("path") == str(paths.install_dir)
    assert paths.install_dir.read_text() == "not a dir"
    assert install_parent.is_dir()


def test_socket_path_too_long_refused(tmp_path: Path) -> None:
    install_id = "0" * 16
    # "/installs/<id>/api.sock" is 35 bytes, so a 73-byte state directory
    # makes a 108-byte socket path. The directory need not exist: the check
    # only measures the path.
    state_dir = Path("/" + "s" * 72)
    paths = HubPaths(
        state_dir=state_dir,
        install=InstallIdentity(id=install_id, prefix=tmp_path),
    )
    assert len(os.fsencode(paths.socket_path)) == 108
    with pytest.raises(HubRefusal) as exc_info:
        check_socket_path(paths)
    assert exc_info.value.reason.value == ReasonName.SOCKET_PATH_TOO_LONG.value
    assert exc_info.value.concerns.get("path") == str(paths.socket_path)
    assert exc_info.value.concerns.get("limit") == 107

    short = HubPaths(
        state_dir=Path("/s"),
        install=InstallIdentity(id=install_id, prefix=tmp_path),
    )
    check_socket_path(short)


def test_products_staging_and_proposals_dirs_are_under_the_state_directory(
    tmp_path: Path,
) -> None:
    """Product, staging and proposal paths live under the state directory.

    Each install keeps its products, staging list and proposal
    repositories beside its other state, so one state directory holds
    everything the Hub owns for every product it registered.
    """
    paths = _paths_at(tmp_path / "state")
    assert paths.products_dir == tmp_path / "state" / "products"
    assert paths.staging_dir == tmp_path / "state" / "staging"
    assert paths.proposals_dir == tmp_path / "state" / "repositories" / "proposals"


def test_boundary_paths_lie_where_the_design_puts_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Boundary records sit in the state directory; shared records in the shared dir."""
    other_home = tmp_path / "home"
    other_xdg = tmp_path / "xdg"
    other_home.mkdir()
    other_xdg.mkdir()
    monkeypatch.setenv("HOME", str(other_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(other_xdg))
    paths = _paths_at(tmp_path / "state")
    assert paths.workspaces_dir == tmp_path / "state" / "workspaces"
    assert paths.boundaries_dir == tmp_path / "state" / "boundaries"
    assert paths.made_paths_path == paths.shared_dir / "made-paths.json"
    assert paths.window_lock_path == paths.shared_dir / "window.lock"
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    expected_root = home / ".local" / "state" / "finecode-hub-endpoints"
    assert paths.endpoints_root == expected_root
    assert paths.endpoint_dir("finecode", "main") == expected_root / "finecode" / "main"
    assert not str(paths.endpoints_root).startswith(str(paths.state_dir))
