"""Server lifetime from running boundaries (Task 4.15)."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path
from types import ModuleType

import pytest

from finecode_hub import server as server_module
from finecode_hub.boundaries import docker as docker_module
from finecode_hub.boundaries.engine import ContainerStatus, MountInfo, MountKind
from finecode_hub.boundaries.lifetime import BoundariesRun
from finecode_hub.engine import OperationCatalogue
from finecode_hub.paths import HubPaths, InstallIdentity, ensure_state_dir
from finecode_hub.server import main as server_main
from finecode_hub.server import run_server
from tests.support.boundary_hub import (
    attach_container,
    layout_mounts,
    make_container,
    make_layout,
    register_product,
)
from tests.support.fake_engine import FakeEngine


def _lifetime_module() -> ModuleType:
    from finecode_hub.boundaries import lifetime as module  # noqa: PLC0415

    return module


def _short_paths() -> tuple[HubPaths, Path]:
    base = Path(tempfile.mkdtemp(prefix="hubt-"))
    paths = HubPaths(
        state_dir=base / "state",
        install=InstallIdentity(id="0" * 16, prefix=base),
    )
    ensure_state_dir(paths)
    return paths, base


async def test_server_stays_up_while_a_boundary_runs_then_exits() -> None:
    paths, base = _short_paths()
    try:
        layout_root = make_layout(base)
        _ = register_product(paths, layout_root)
        _ = attach_container(paths, layout_root, "main", container_id="cid-1")
        fake = FakeEngine(paths)
        _ = fake.add_container(
            make_container(
                "cid-1",
                ContainerStatus.RUNNING,
                mounts=layout_mounts(layout_root),
                project="fch-proj",
            )
        )
        task = asyncio.create_task(
            run_server(
                paths,
                catalogue=OperationCatalogue([]),
                release="0.1.0",
                idle_grace_s=0.5,
                lifetime=(BoundariesRun(paths, fake, min_interval_s=0.1),),
            )
        )
        await asyncio.sleep(1.2)
        assert not task.done()
        fake.set_status("cid-1", ContainerStatus.EXITED)
        code = await asyncio.wait_for(task, timeout=10)
        assert code == 0
    finally:
        shutil.rmtree(base, ignore_errors=True)


async def test_only_a_foreign_boundary_keeps_nothing_up(tmp_path: Path) -> None:
    module = _lifetime_module()
    _ = module
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )
    ensure_state_dir(paths)
    layout_root = make_layout(tmp_path)
    _ = register_product(paths, layout_root)
    _ = attach_container(paths, layout_root, "main", container_id="cid-1")
    fake = FakeEngine(paths)
    wrapper = layout_root / "finecode" / "main"
    _ = fake.add_container(
        make_container(
            "foreign-1",
            ContainerStatus.RUNNING,
            mounts=(MountInfo(MountKind.BIND, str(wrapper), str(wrapper)),),
            project="other",
        )
    )
    run = BoundariesRun(paths, fake, min_interval_s=0.01)
    assert await run.keeps_alive() is False


def test_main_wires_one_engine_into_catalogue_and_lifetime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """main builds one DockerEngine for both the catalogue and lifetime."""

    sentinel = FakeEngine(None)
    captured: dict[str, object] = {}

    def fake_for_server(cls: object, _paths: HubPaths) -> FakeEngine:
        return sentinel

    async def fake_run_server(_paths: HubPaths, **kwargs: object) -> int:
        captured["catalogue"] = kwargs.get("catalogue")
        captured["lifetime"] = kwargs.get("lifetime")
        return 0

    monkeypatch.setattr(
        docker_module.DockerEngine, "for_server", classmethod(fake_for_server)
    )
    monkeypatch.setattr(server_module, "run_server", fake_run_server)
    state_dir = tmp_path / "state"
    code = server_main(
        ["--state-dir", str(state_dir), "--install-prefix", str(tmp_path)]
    )
    assert code == 0
    lifetime = captured["lifetime"]
    assert isinstance(lifetime, tuple) and len(lifetime) == 1
    assert lifetime[0]._engine is sentinel
    catalogue = captured["catalogue"]
    assert isinstance(catalogue, OperationCatalogue)
    names = catalogue.names()
    assert {"start", "stop", "recreate", "unregister_product"} <= set(names)
