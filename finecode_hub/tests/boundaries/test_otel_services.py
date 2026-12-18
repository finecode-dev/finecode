"""The otel stack's container lifecycle: versions, telemetry dir, config copy."""

from __future__ import annotations

import contextlib
import json
import shutil
import stat
from pathlib import Path

from finecode_hub.boundaries.definition import project_name
from finecode_hub.boundaries.engine import ContainerInfo, ContainerStatus
from finecode_hub.boundaries.otel_template import (
    COLLECTOR_CONFIG,
    COLLECTOR_TARGET,
    DATASOURCES_TARGET,
    GRAFANA_DATASOURCES,
)
from finecode_hub.boundaries.service_templates import (
    SERVICE_LABEL,
    SERVICE_PRODUCT_LABEL,
    SERVICE_TEMPLATE_LABEL,
    service_project,
    services_network,
)
from finecode_hub.boundaries.services import (
    ProductServices,
    ServiceOutcome,
    ServiceReport,
    WorkspaceServices,
)
from finecode_hub.paths import HubPaths, InstallIdentity
from tests.support.fake_engine import FakeEngine

PRODUCT = "oteltest"


def _paths(tmp_path: Path) -> HubPaths:
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )
    paths.shared_dir.mkdir(parents=True, exist_ok=True)
    _ = paths.registry_path.write_text(
        json.dumps(
            {
                "format": 1,
                "installs": {},
                "products": {
                    PRODUCT: {
                        "owner": "0" * 16,
                        "supported_hub_versions": ">=0.0",
                        "otel_on": True,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return paths


def _fake() -> FakeEngine:
    fake = FakeEngine()
    fake.network_labels[services_network(PRODUCT)] = {SERVICE_PRODUCT_LABEL: PRODUCT}
    fake.networks.add(services_network(PRODUCT))
    fake.networks.add(f"{project_name(PRODUCT, 'main')}_default")
    return fake


def _stack_container(
    cid: str,
    service: str,
    status: ContainerStatus,
    *,
    template: str = "1",
) -> ContainerInfo:
    return ContainerInfo(
        id=cid,
        name=f"svc-{cid}",
        status=status,
        project=service_project(PRODUCT, service),
        mounts=(),
        image_id="sha256:x",
        hub_labels=(
            (SERVICE_LABEL, service),
            (SERVICE_PRODUCT_LABEL, PRODUCT),
            (SERVICE_TEMPLATE_LABEL, template),
        ),
    )


def _report(result: WorkspaceServices, service: str) -> ServiceReport:
    for report in result.services:
        if report.service == service:
            return report
    raise AssertionError(f"no report for {service}")


async def test_outdated_or_never_started_stack_container_is_recreated_keeping_volumes(
    tmp_path: Path,
) -> None:
    """An outdated or never-started otel container is recreated, volumes kept."""
    paths = _paths(tmp_path)
    fake = _fake()
    otel_project = service_project(PRODUCT, "otel")
    fake.volumes.add(f"{otel_project}_data")
    fake.volumes.add(f"{otel_project}_otelcol")
    _ = fake.add_container(
        _stack_container("otel-old", "otel", ContainerStatus.RUNNING, template="0")
    )
    result = await ProductServices(paths, fake).ensure_for_workspace(
        PRODUCT, "main", project_name(PRODUCT, "main")
    )
    report = _report(result, "otel")
    assert report.outcome is ServiceOutcome.STARTED
    assert report.container != "otel-old"
    assert "otel-old" not in fake.containers
    assert f"{otel_project}_data" in fake.volumes
    assert f"{otel_project}_otelcol" in fake.volumes

    fake2 = _fake()
    _ = fake2.add_container(
        _stack_container("otel-created", "otel", ContainerStatus.CREATED)
    )
    result2 = await ProductServices(paths, fake2).ensure_for_workspace(
        PRODUCT, "main", project_name(PRODUCT, "main")
    )
    report2 = _report(result2, "otel")
    assert report2.container != "otel-created"
    assert "otel-created" not in fake2.containers


async def test_stopped_current_stack_container_is_started_not_recreated(
    tmp_path: Path,
) -> None:
    """A stopped current otel container is started in place."""
    paths = _paths(tmp_path)
    fake = _fake()
    _ = fake.add_container(_stack_container("otel-1", "otel", ContainerStatus.EXITED))
    result = await ProductServices(paths, fake).ensure_for_workspace(
        PRODUCT, "main", project_name(PRODUCT, "main")
    )
    report = _report(result, "otel")
    assert report.outcome is ServiceOutcome.STARTED
    assert report.container == "otel-1"
    assert ("start", "otel-1") in fake.calls


async def test_telemetry_dir_is_made_and_a_symlink_there_fails_otel(
    tmp_path: Path,
) -> None:
    """The telemetry copy directory is made 0o755; a symlink there fails otel."""
    paths = _paths(tmp_path)
    telemetry_dir = paths.telemetry_dir(PRODUCT)
    created_root = not telemetry_dir.parent.exists()
    try:
        result = await ProductServices(paths, _fake()).ensure_for_workspace(
            PRODUCT, "main", project_name(PRODUCT, "main")
        )
        report = _report(result, "otel")
        assert report.outcome is ServiceOutcome.STARTED
        assert telemetry_dir.is_dir() and not telemetry_dir.is_symlink()
        assert stat.S_IMODE(telemetry_dir.stat().st_mode) == 0o755

        shutil.rmtree(telemetry_dir)
        target = tmp_path / "elsewhere"
        target.mkdir()
        telemetry_dir.symlink_to(target, target_is_directory=True)
        result2 = await ProductServices(paths, _fake()).ensure_for_workspace(
            PRODUCT, "main", project_name(PRODUCT, "main")
        )
        report2 = _report(result2, "otel")
        assert report2.outcome is ServiceOutcome.FAILED
        assert str(telemetry_dir) in (report2.detail or "")
        assert list(target.iterdir()) == []
    finally:
        if telemetry_dir.is_symlink() or telemetry_dir.exists():
            if telemetry_dir.is_symlink() or not telemetry_dir.is_dir():
                telemetry_dir.unlink(missing_ok=True)
            else:
                shutil.rmtree(telemetry_dir)
        if created_root:
            with contextlib.suppress(OSError):
                telemetry_dir.parent.rmdir()


async def test_configs_are_copied_before_the_first_start_and_a_copy_failure_fails_otel(
    tmp_path: Path,
) -> None:
    """Collector and Grafana configs land in the container before it starts."""
    paths = _paths(tmp_path)
    telemetry_dir = paths.telemetry_dir(PRODUCT)
    created_root = not telemetry_dir.parent.exists()
    try:
        fake = _fake()
        result = await ProductServices(paths, fake).ensure_for_workspace(
            PRODUCT, "main", project_name(PRODUCT, "main")
        )
        report = _report(result, "otel")
        assert report.outcome is ServiceOutcome.STARTED
        container_id = report.container
        create_at = next(
            i
            for i, c in enumerate(fake.calls)
            if len(c) > 1
            and c[0] == "create"
            and c[1] == service_project(PRODUCT, "otel")
        )
        copy_at = [
            i
            for i, c in enumerate(fake.calls)
            if len(c) > 2 and c[0] == "copy_in" and c[1] == container_id
        ]
        start_at = next(
            i
            for i, c in enumerate(fake.calls)
            if len(c) > 1 and c[0] == "start" and c[1] == container_id
        )
        assert len(copy_at) == 2
        assert create_at < copy_at[0] < copy_at[1] < start_at
        copied = {dest: data for _cid, dest, data in fake.copies}
        assert copied[COLLECTOR_TARGET] == COLLECTOR_CONFIG.encode()
        assert copied[DATASOURCES_TARGET] == GRAFANA_DATASOURCES.encode()

        fake2 = _fake()
        fake2.fail_on.add("copy_in")
        result2 = await ProductServices(paths, fake2).ensure_for_workspace(
            PRODUCT, "main", project_name(PRODUCT, "main")
        )
        report2 = _report(result2, "otel")
        assert report2.outcome is ServiceOutcome.FAILED
        assert report2.container is not None
        assert fake2.containers[report2.container].status is not ContainerStatus.RUNNING
    finally:
        shutil.rmtree(telemetry_dir, ignore_errors=True)
        if created_root:
            with contextlib.suppress(OSError):
                telemetry_dir.parent.rmdir()
