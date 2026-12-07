"""Recorded assistant installation directories."""

from __future__ import annotations

import pathlib
import typing
from dataclasses import dataclass


class InstallationsRecordError(Exception):
    """The installations record cannot be served.

    ``subject`` names the record file or the recorded path and ``reason``
    the cause, so handlers can report them. Handlers must not branch on
    them.
    """

    def __init__(self, subject: str, reason: str) -> None:
        self.subject = subject
        self.reason = reason
        super().__init__(f"{subject}: {reason}")


@dataclass(frozen=True)
class InstallationPaths:
    """Tool executables live in these recorded directories."""

    directories: tuple[pathlib.Path, ...]
    installation_home: pathlib.Path


class ISetupInstallations(typing.Protocol):
    """The installation directories recorded at setup.

    ``None`` means the runner serves an unmanaged workspace, which has no
    record. A managed runner reads the workspace's user file on every call,
    so replacing the record changes the next answer without a restart.
    Every missing or unreadable record, and every recorded path under the
    layout root, raises :class:`InstallationsRecordError` naming the record
    or the path.

    Only the Extension Runner supplies it.
    """

    def paths(self) -> InstallationPaths | None:
        """Return the recorded directories and installation home, or ``None``.

        Returns ``None`` when the workspace is unmanaged.

        Raises :class:`InstallationsRecordError` when the record is missing,
        unreadable, or holds a path under the layout root.
        """
        ...
