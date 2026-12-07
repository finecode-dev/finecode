"""Setup installation directories recorded in the workspace user file."""

from __future__ import annotations

from pathlib import Path

from finecode_common import env_layout, workspace_environment
from finecode_extension_api.interfaces import isetupinstallations


class SetupInstallations(isetupinstallations.ISetupInstallations):
    """Serve the `[installations]` record on every call, never from the env.

    ``wrapper`` is the workspace wrapper directory (or ``None`` when the
    workspace is unmanaged). Each call re-reads the workspace's user file,
    so a replaced record changes the next answer without a restart. A
    missing table, an unreadable file, and every refusal the settings reader
    raises become :class:`InstallationsRecordError` naming the record or
    the path.
    """

    def __init__(self, wrapper: Path | None) -> None:
        self._wrapper = wrapper

    def paths(self) -> isetupinstallations.InstallationPaths | None:
        """Return the recorded paths, or ``None`` when unmanaged."""
        if self._wrapper is None:
            return None
        try:
            wrapper_real = self._wrapper.resolve()
        except OSError:
            wrapper_real = self._wrapper.absolute()
        ref = env_layout._ref_from_wrapper(wrapper_real)
        if ref is None:
            raise isetupinstallations.InstallationsRecordError(
                str(wrapper_real), "no readable layout for wrapper"
            )
        if ref.layout_root is None:
            raise isetupinstallations.InstallationsRecordError(
                str(wrapper_real), "no layout root derivable for wrapper"
            )
        try:
            settings = workspace_environment.read_workspace_settings(
                ref.source_root, ref.layout_root
            )
        except workspace_environment.WorkspaceEnvironmentRefused as exc:
            raise isetupinstallations.InstallationsRecordError(
                exc.variable, exc.reason
            ) from exc
        record = settings.installations
        if record is None:
            raise isetupinstallations.InstallationsRecordError(
                str(settings.path),
                f"no [installations] table in {settings.path}",
            )
        return isetupinstallations.InstallationPaths(
            directories=record.directories,
            installation_home=record.home,
        )
