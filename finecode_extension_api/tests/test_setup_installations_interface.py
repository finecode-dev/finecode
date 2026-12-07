"""Tests for the setup installations interface."""

import inspect
from pathlib import Path

from finecode_extension_api import interfaces
from finecode_extension_api.interfaces import isetupinstallations
from finecode_extension_api.interfaces.isetupinstallations import ISetupInstallations


def test_interface_shape() -> None:
    """Only `paths` is served, with no tool argument; the facade re-exports it."""
    methods = [name for name in dir(ISetupInstallations) if not name.startswith("_")]
    assert methods == ["paths"]
    params = list(inspect.signature(ISetupInstallations.paths).parameters)
    assert params == ["self"]
    assert "tool" not in inspect.signature(ISetupInstallations.paths).parameters

    assert interfaces.ISetupInstallations is ISetupInstallations
    assert "ISetupInstallations" in interfaces.__all__

    err = isetupinstallations.InstallationsRecordError("record", "reason")
    assert err.subject == "record"
    assert err.reason == "reason"
    assert str(err) == "record: reason"
    assert (
        isetupinstallations.InstallationPaths(
            directories=(), installation_home=Path("/x")
        ).installation_home.name
        == "x"
    )
