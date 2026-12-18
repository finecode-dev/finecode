"""Install identity and state-directory paths (one directory per host user)."""

from __future__ import annotations

import hashlib
import os
import pwd
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from .errors import HubRefusal, ReasonName

SOCKET_PATH_LIMIT = 107


def server_environment(paths: HubPaths) -> dict[str, str]:
    """The exact environment Hub-started processes run with."""
    _ = paths
    home = pwd.getpwuid(os.geteuid()).pw_dir
    return {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": home,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }


@dataclass(frozen=True)
class InstallIdentity:
    """Identifies one Hub install by the realpath of its prefix."""

    id: str
    prefix: Path

    @classmethod
    def of_prefix(cls, prefix: Path) -> InstallIdentity:
        real = Path(os.path.realpath(prefix))
        digest = hashlib.sha256(os.fsencode(real)).hexdigest()[:16]
        return cls(id=digest, prefix=real)

    @classmethod
    def current(cls) -> InstallIdentity:
        return cls.of_prefix(Path(sys.prefix))


@dataclass(frozen=True)
class HubPaths:
    """Locates one install's state directory and its derived paths."""

    state_dir: Path
    install: InstallIdentity

    @classmethod
    def for_current_install(cls) -> HubPaths:
        home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
        return cls(
            state_dir=home / ".local" / "state" / "finecode-hub",
            install=InstallIdentity.current(),
        )

    @property
    def shared_dir(self) -> Path:
        return self.state_dir / "shared"

    @property
    def repositories_dir(self) -> Path:
        return self.state_dir / "repositories"

    @property
    def products_dir(self) -> Path:
        return self.state_dir / "products"

    @property
    def workspaces_dir(self) -> Path:
        return self.state_dir / "workspaces"

    @property
    def boundaries_dir(self) -> Path:
        return self.state_dir / "boundaries"

    @property
    def migrations_dir(self) -> Path:
        return self.state_dir / "migrations"

    @property
    def endpoints_root(self) -> Path:
        home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
        return home / ".local" / "state" / "finecode-hub-endpoints"

    def endpoint_dir(self, product: str, workspace: str) -> Path:
        return self.endpoints_root / product / workspace

    @property
    def telemetry_root(self) -> Path:
        home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
        return home / ".local" / "state" / "finecode-hub-telemetry"

    def telemetry_dir(self, product: str) -> Path:
        return self.telemetry_root / product

    @property
    def telemetry_trash_dir(self) -> Path:
        return self.telemetry_root / ".trash"

    @property
    def made_paths_path(self) -> Path:
        return self.shared_dir / "made-paths.json"

    @property
    def window_lock_path(self) -> Path:
        return self.shared_dir / "window.lock"

    @property
    def staging_dir(self) -> Path:
        return self.state_dir / "staging"

    @property
    def proposals_dir(self) -> Path:
        return self.repositories_dir / "proposals"

    @property
    def registry_path(self) -> Path:
        return self.shared_dir / "registry.json"

    @property
    def operations_path(self) -> Path:
        return self.shared_dir / "operations.json"

    @property
    def lock_path(self) -> Path:
        return self.shared_dir / "lock"

    @property
    def config_path(self) -> Path:
        return self.state_dir / "hub.toml"

    @property
    def install_dir(self) -> Path:
        return self.state_dir / "installs" / self.install.id

    @property
    def socket_path(self) -> Path:
        return self.install_dir / "api.sock"

    @property
    def server_lock_path(self) -> Path:
        return self.install_dir / "server.lock"

    @property
    def server_log_path(self) -> Path:
        return self.install_dir / "server.log"

    @property
    def start_failure_path(self) -> Path:
        return self.install_dir / "start-failure.json"

    @property
    def command(self) -> Path:
        return self.install.prefix / "bin" / "finecode-hub"


def _check_dir(directory: Path) -> None:
    if directory.is_symlink() or not directory.is_dir():
        raise HubRefusal(
            ReasonName.STATE_DIR_UNSAFE,
            f"State directory entry is not a directory: {directory}",
            path=str(directory),
        )
    entry = directory.stat()
    if entry.st_uid != os.geteuid():
        raise HubRefusal(
            ReasonName.STATE_DIR_UNSAFE,
            f"State directory entry is not owned by the current user: {directory}",
            path=str(directory),
        )
    if stat.S_IMODE(entry.st_mode) & 0o077:
        raise HubRefusal(
            ReasonName.STATE_DIR_UNSAFE,
            f"State directory entry is group- or world-accessible: {directory}",
            path=str(directory),
        )


def ensure_state_dir(paths: HubPaths) -> None:
    """Create the state, shared and install directories with mode 0700."""
    for directory in (paths.state_dir, paths.shared_dir, paths.install_dir):
        if directory.is_symlink():
            raise HubRefusal(
                ReasonName.STATE_DIR_UNSAFE,
                f"State directory entry is a symlink: {directory}",
                path=str(directory),
            )
        if not directory.exists():
            directory.mkdir(mode=0o700, parents=True)
            os.chmod(directory, 0o700)
        _check_dir(directory)


def check_socket_path(paths: HubPaths) -> None:
    """Refuse a socket path that does not fit the platform's address bound."""
    if len(os.fsencode(paths.socket_path)) > SOCKET_PATH_LIMIT:
        raise HubRefusal(
            ReasonName.SOCKET_PATH_TOO_LONG,
            f"Socket path is over {SOCKET_PATH_LIMIT} bytes: {paths.socket_path}",
            path=str(paths.socket_path),
            limit=SOCKET_PATH_LIMIT,
        )
