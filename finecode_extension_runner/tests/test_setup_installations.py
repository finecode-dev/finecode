"""ISetupInstallations serves the recorded installation directories (R3.2).

None means the runner is unmanaged; every managed read is per-call, and a
missing or unreadable record — or paths under the layout root — raises an
error naming the record or path. The binding cannot be replaced.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from finecode_extension_api import code_action
from finecode_extension_api.interfaces import isetupinstallations
from loguru import logger

from finecode_extension_runner import schemas
from finecode_extension_runner.impls import setup_installations
from finecode_extension_runner.impls.setup_installations import SetupInstallations
from finecode_extension_runner.testing import handler_test_session


def _write_layout(wrapper: Path) -> None:
    _ = wrapper.mkdir(parents=True, exist_ok=True)
    _ = (wrapper / "home").mkdir(parents=True, exist_ok=True)
    _ = (wrapper / "source").mkdir(parents=True, exist_ok=True)
    _ = (wrapper / "finecode-layout.toml").write_text(
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{wrapper.resolve().as_posix()}"\n',
        encoding="utf-8",
    )


def _write_record(wrapper: Path, directories: list[str], home: str) -> Path:
    source = wrapper / "source"
    _ = source.mkdir(parents=True, exist_ok=True)
    dirs = ", ".join(f'"{d}"' for d in directories)
    user_file = source / "finecode-workspace-user.toml"
    _ = user_file.write_text(
        f'[installations]\ndirectories = [{dirs}]\nhome = "{home}"\n',
        encoding="utf-8",
    )
    return user_file


def _managed(wrapper: Path) -> tuple[Path, Path]:
    _write_layout(wrapper)
    outside = wrapper.parents[3]
    tools = outside / "tools-bin"
    _ = tools.mkdir(parents=True, exist_ok=True)
    inst_home = outside / "installation-home"
    _ = inst_home.mkdir(parents=True, exist_ok=True)
    _ = _write_record(wrapper, [str(tools)], str(inst_home))
    return tools, inst_home


def test_unmanaged_serves_none() -> None:
    """A runner without a wrapper serves no installation paths."""
    assert SetupInstallations(None).paths() is None


def test_serves_record_and_rereads_per_call(tmp_path: Path) -> None:
    """Each call reads the record, so replacing it changes the next answer."""
    wrapper = tmp_path / "L" / "finecode" / "ws"
    tools, inst_home = _managed(wrapper)
    impl = SetupInstallations(wrapper)
    first = impl.paths()
    assert first is not None
    assert first.directories == (tools.resolve(),)
    assert first.installation_home == inst_home.resolve()
    other = tmp_path / "other-bin"
    _ = other.mkdir()
    _ = _write_record(wrapper, [str(other)], str(inst_home))
    second = impl.paths()
    assert second is not None
    assert second.directories == (other.resolve(),)


def test_missing_or_unreadable_record_raises_naming_it(tmp_path: Path) -> None:
    """A missing table or an unparseable file raises naming the record file."""
    wrapper = tmp_path / "L" / "finecode" / "ws"
    _write_layout(wrapper)
    impl = SetupInstallations(wrapper)
    with pytest.raises(isetupinstallations.InstallationsRecordError) as exc_info:
        _ = impl.paths()
    assert "finecode-workspace-user.toml" in exc_info.value.subject
    user_file = wrapper / "source" / "finecode-workspace-user.toml"
    _ = user_file.write_text("[installations\nbroken", encoding="utf-8")
    with pytest.raises(isetupinstallations.InstallationsRecordError) as exc_info2:
        _ = impl.paths()
    assert "finecode-workspace-user.toml" in exc_info2.value.subject


def test_path_under_layout_root_raises_naming_it(tmp_path: Path) -> None:
    """A recorded directory under the layout root raises naming the path."""
    wrapper = tmp_path / "L" / "finecode" / "ws"
    _write_layout(wrapper)
    inner = wrapper / "source" / "tools"
    _ = inner.mkdir(parents=True)
    outside_home = tmp_path / "installation-home"
    _ = outside_home.mkdir()
    _ = _write_record(wrapper, [str(inner)], str(outside_home))
    impl = SetupInstallations(wrapper)
    with pytest.raises(isetupinstallations.InstallationsRecordError) as exc_info:
        _ = impl.paths()
    assert str(inner) in str(exc_info.value) or str(inner) in exc_info.value.reason


def _capture_errors() -> tuple[list[str], int]:
    records: list[str] = []
    sink_id = logger.add(
        lambda message: records.append(message),
        level="ERROR",
        format="{message}",
    )
    return records, sink_id


class _FakeInstallations:
    def __init__(self, *args: object, **kwargs: object) -> None:
        pass


async def test_rebinding_refused(tmp_path: Path) -> None:
    """A service declaration for the interface is refused and logged."""
    dotted = "finecode_extension_api.interfaces.isetupinstallations.ISetupInstallations"
    records, sink_id = _capture_errors()
    try:
        async with handler_test_session(
            project_dir=tmp_path,
            actions={},
            service_declarations=[
                schemas.ServiceDeclaration(
                    interface=dotted,
                    source=f"{_FakeInstallations.__module__}.{_FakeInstallations.__qualname__}",
                )
            ],
        ) as session:
            svc = await session.service(isetupinstallations.ISetupInstallations)
            assert isinstance(svc, setup_installations.SetupInstallations)
            assert not isinstance(svc, _FakeInstallations)
    finally:
        logger.remove(sink_id)
    matches = [
        record for record in records if dotted in record and "refused" in record.lower()
    ]
    assert matches, f"no refusal ERROR line, got: {records!r}"


class _Result(code_action.RunActionResult):
    def update(self, other: code_action.RunActionResult) -> None: ...


class _Context(code_action.RunActionContext[code_action.RunActionPayload]): ...


class _Action(code_action.Action[code_action.RunActionPayload, _Context, _Result]):
    PAYLOAD_TYPE = code_action.RunActionPayload
    RUN_CONTEXT_TYPE = _Context
    RESULT_TYPE = _Result


class _NeedyHandler(
    code_action.ActionHandler[_Action, code_action.ActionHandlerConfig]
):
    def __init__(self, installations: isetupinstallations.ISetupInstallations) -> None:
        self._installations = installations

    async def run(
        self, payload: code_action.RunActionPayload, run_context: _Context
    ) -> _Result:
        return _Result()


async def test_unbound_service_raises_naming_interface(tmp_path: Path) -> None:
    """An unbound installations service fails naming the service."""
    actions = {
        "act": {
            "source": f"{_Action.__module__}.{_Action.__qualname__}",
            "handlers": [
                {
                    "name": "needy",
                    "source": f"{_NeedyHandler.__module__}.{_NeedyHandler.__qualname__}",
                }
            ],
        }
    }
    async with handler_test_session(
        project_dir=tmp_path,
        actions=actions,
        unbound_services={isetupinstallations.ISetupInstallations},
    ) as session:
        with pytest.raises(Exception) as exc_info:
            _ = await session.run_action("act")
    assert "Service not registered" in str(exc_info.value)
    assert "ISetupInstallations" in str(exc_info.value)
