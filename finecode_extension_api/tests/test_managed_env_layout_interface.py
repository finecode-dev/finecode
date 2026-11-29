"""Tests for the managed env layout interface."""

from finecode_extension_api.interfaces.imanagedenvlayout import (
    CacheReuseUnprovenError,
    IManagedEnvLayout,
    LayoutDeclarationRefusedError,
)


def test_layout_refused_str_and_attrs() -> None:
    err = LayoutDeclarationRefusedError("flag-without-layout", "flag msg")
    assert err.case == "flag-without-layout"
    assert err.message == "flag msg"
    assert str(err) == "flag-without-layout: flag msg"


def test_cache_unproven_str_and_attrs() -> None:
    err = CacheReuseUnprovenError("link-probe-failed", "cache msg")
    assert err.condition == "link-probe-failed"
    assert err.message == "cache msg"
    assert str(err) == "link-probe-failed: cache msg"


def test_exceptions_are_not_value_or_os_errors() -> None:
    assert not issubclass(LayoutDeclarationRefusedError, ValueError)
    assert not issubclass(LayoutDeclarationRefusedError, OSError)
    assert not issubclass(CacheReuseUnprovenError, ValueError)
    assert not issubclass(CacheReuseUnprovenError, OSError)


def test_interface_is_importable_from_facade() -> None:
    from finecode_extension_api import interfaces

    assert interfaces.IManagedEnvLayout is IManagedEnvLayout
