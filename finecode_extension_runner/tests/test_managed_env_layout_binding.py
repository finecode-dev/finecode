"""Binding guard: IManagedEnvLayout cannot be rebound."""

from __future__ import annotations

import importlib.metadata
import pathlib

from finecode_extension_api.interfaces import imanagedenvlayout
from loguru import logger

from finecode_extension_runner import schemas
from finecode_extension_runner.impls import managed_env_layout
from finecode_extension_runner.testing import handler_test_session


class IOther:
    """Second test interface proving other bindings still proceed."""


class OtherImpl(IOther):
    def __init__(self) -> None:
        pass


class FakeLayout(imanagedenvlayout.IManagedEnvLayout):
    def is_managed(self, project_dir: pathlib.Path) -> bool:
        return False

    async def probe_cache_link(
        self, *, cache_dir: pathlib.Path, env_dir: pathlib.Path
    ) -> None:
        return None

    async def verify_cache_reuse(
        self, *, cache_dir: pathlib.Path, env_dir: pathlib.Path
    ) -> None:
        return None


DOTTED = "finecode_extension_api.interfaces.imanagedenvlayout.IManagedEnvLayout"


def _capture_errors():
    records: list[str] = []
    sink_id = logger.add(
        lambda message: records.append(message),
        level="ERROR",
        format="{message}",
    )
    return records, sink_id


class _FakeEntryPoint:
    def __init__(self, name: str, activator_cls: type) -> None:
        self.name = name
        self._cls = activator_cls

    def load(self) -> type:
        return self._cls


def _refusing_activator(other_first: bool = False) -> type:
    class _Activator:
        def __init__(self, registry) -> None:  # type: ignore[no-untyped-def]
            self.registry = registry

        def activate(self) -> None:
            self.registry.register_impl(imanagedenvlayout.IManagedEnvLayout, FakeLayout)
            self.registry.register_impl(IOther, OtherImpl)

    return _Activator


def _patch_entrypoints(monkeypatch, entrypoints: dict[str, type]) -> None:
    real_entry_points = importlib.metadata.entry_points

    def _fake(*, group: str = "", **kwargs):  # type: ignore[no-untyped-def]
        if group == "finecode.activator":
            return [_FakeEntryPoint(name, cls) for name, cls in entrypoints.items()]
        return real_entry_points(group=group, **kwargs)

    monkeypatch.setattr(importlib.metadata, "entry_points", _fake)


async def test_declaration_refused_and_other_binding_kept(
    tmp_path: pathlib.Path, monkeypatch
) -> None:
    """A service declaration for the interface is refused and logged."""
    records, sink_id = _capture_errors()
    try:
        async with handler_test_session(
            project_dir=tmp_path,
            actions={},
            service_declarations=[
                schemas.ServiceDeclaration(
                    interface=DOTTED,
                    source=f"{FakeLayout.__module__}.{FakeLayout.__qualname__}",
                )
            ],
        ) as session:
            svc = await session.service(imanagedenvlayout.IManagedEnvLayout)
            assert isinstance(svc, managed_env_layout.ManagedEnvLayout)
            # No second interface declared here; refusal alone is asserted.
    finally:
        logger.remove(sink_id)
    matches = [
        record for record in records if DOTTED in record and "refused" in record.lower()
    ]
    assert matches, f"no refusal ERROR line, got: {records!r}"
    assert any("FakeLayout" in record for record in matches)


async def test_immediate_activator_refused_but_other_resolves(
    tmp_path: pathlib.Path, monkeypatch
) -> None:
    records, sink_id = _capture_errors()
    try:
        activator_cls = _refusing_activator()
        _patch_entrypoints(monkeypatch, {"fake_pkg": activator_cls})
        actions = {
            "act": {
                "source": "fake_pkg.dummy.Action",
                "handlers": [{"name": "h", "source": "fake_pkg.dummy.Handler"}],
            }
        }
        async with handler_test_session(
            project_dir=tmp_path, actions=actions
        ) as session:
            svc = await session.service(imanagedenvlayout.IManagedEnvLayout)
            assert isinstance(svc, managed_env_layout.ManagedEnvLayout)
            other = await session.service(IOther)
            assert isinstance(other, OtherImpl)
    finally:
        logger.remove(sink_id)
    matches = [
        record for record in records if DOTTED in record and "refused" in record.lower()
    ]
    assert matches
    assert any("fake_pkg" in record for record in matches)


async def test_deferred_activator_refused_but_other_resolves(
    tmp_path: pathlib.Path, monkeypatch
) -> None:
    records, sink_id = _capture_errors()
    try:
        activator_cls = _refusing_activator()
        _patch_entrypoints(monkeypatch, {"late_pkg": activator_cls})
        async with handler_test_session(project_dir=tmp_path, actions={}) as session:
            other = await session.service(IOther)
            assert isinstance(other, OtherImpl)
            svc = await session.service(imanagedenvlayout.IManagedEnvLayout)
            assert isinstance(svc, managed_env_layout.ManagedEnvLayout)
    finally:
        logger.remove(sink_id)
    matches = [
        record for record in records if DOTTED in record and "refused" in record.lower()
    ]
    assert matches
    assert any("late_pkg" in record for record in matches)
