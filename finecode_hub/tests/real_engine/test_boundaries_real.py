"""Real-engine boundary tests on the Hub's generated definition (Task 4.18).

These run only where a real Docker engine answers (owner's host run).
They drive the Hub's own operations in-process with ``DockerEngine``
against a busybox test product.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import typing
from pathlib import Path

import psutil  # type: ignore[import-untyped]

from finecode_hub.boundaries.docker import DockerEngine
from finecode_hub.boundaries.engine import ContainerEngine
from finecode_hub.boundaries.ops import boundary_specs
from finecode_hub.boundaries.records import read_workspace_record
from finecode_hub.boundaries.targets import hold_window, listed_empty_paths
from finecode_hub.engine import Engine, OperationCatalogue
from finecode_hub.model import CallRequest, Started
from finecode_hub.paths import HubPaths, InstallIdentity, ensure_state_dir
from finecode_hub.products.records import read_product_data, write_product_data
from finecode_hub.records import RecordLoaded, read_record
from tests.support.boundary_hub import (
    container_settings,
    register_product,
)
from tests.support.workspaces import make_workspace

PRODUCT = "hubtestproduct"


def _docker(*args: str, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
    )


def _docker_ok(*args: str, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    result = _docker(*args, timeout=timeout)
    assert result.returncode == 0, f"docker {' '.join(args)}: {result.stderr.strip()}"
    return result


class _RecordingEngine(DockerEngine):
    """Records mountinfo inside the window, right after the real start."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.mountinfos: dict[str, str] = {}

    async def start(self, container_id: str) -> None:
        await super().start(container_id)
        result = await self.exec(
            container_id,
            ("cat", "/proc/self/mountinfo"),
            user=None,
            workdir="/",
            env={},
            bound_s=30.0,
        )
        self.mountinfos[container_id] = result.output_tail


def _setup(tmp_path: Path) -> tuple[HubPaths, Path]:
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )
    ensure_state_dir(paths)
    layout_root = tmp_path / "layout"
    (layout_root / ".shared").mkdir(parents=True)
    settings = container_settings(
        image="busybox:1.37",
        user=f"{os.getuid()}:{os.getgid()}",
        capabilities=(),
        prepare=(("sh", "-c", "echo prepared > /tmp/p"),),
        start=(("sh", "-c", "true"),),
    )
    _ = register_product(paths, layout_root, product=PRODUCT, settings=settings)
    return paths, layout_root


def _engine(paths: HubPaths, engine: ContainerEngine) -> Engine:
    return Engine(
        paths=paths,
        catalogue=OperationCatalogue(boundary_specs(paths, engine)),
        release="0.1.0",
        container_engine=engine,
    )


def _outcomes(paths: HubPaths) -> dict[str, typing.Any]:
    loaded = read_record(paths.operations_path)
    assert isinstance(loaded, RecordLoaded)
    data = loaded.data.get("outcomes")
    assert isinstance(data, dict)
    return data


async def _call(
    paths: HubPaths,
    engine: Engine,
    operation: str,
    workspace: str,
    params: dict[str, typing.Any] | None = None,
) -> typing.Any:
    started = await engine.call(
        CallRequest(
            operation=operation,
            target={"product": PRODUCT, "workspace": workspace},
            params=params or {},
            subscribe=False,
        ),
        subscriber=None,
    )
    assert isinstance(started, Started)
    key = f"{PRODUCT}/{workspace}"
    for _ in range(600):
        found = _outcomes(paths).get(key)
        if found is not None:
            return found
        await asyncio.sleep(0.1)
    raise AssertionError(f"no outcome for {operation} {key}")


def _cleanup_containers(_paths: HubPaths) -> None:
    """Remove the `fch-` containers and the networks they were attached to.

    Each workspace start creates a `<project>_default` network; leaving them
    exhausts the engine's default address pool after a few runs.
    """
    networks: set[str] = set()
    for container_id in _docker("ps", "-aq").stdout.splitlines():
        name = _docker("inspect", "-f", "{{.Name}}", container_id).stdout.strip()
        if "fch-" in name:
            attached = _docker(
                "inspect",
                "-f",
                "{{range $name, $_ := .NetworkSettings.Networks}}{{$name}}\n{{end}}",
                container_id,
            )
            networks |= {
                network.strip()
                for network in attached.stdout.splitlines()
                if network.strip() not in ("", "bridge", "host", "none")
            }
            _ = _docker("rm", "-f", container_id, timeout=60)
    for network in sorted(networks):
        _ = _docker("network", "rm", network, timeout=60)


def _container_ip(container_id: str) -> str:
    result = _docker_ok(
        "inspect",
        "-f",
        "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
        container_id,
    )
    return result.stdout.strip()


def _root_owned_under(layout_root: Path) -> list[Path]:
    found: list[Path] = []
    for root, dirs, _files in os.walk(layout_root):
        for name in dirs:
            path = Path(root) / name
            try:
                if os.lstat(path).st_uid == 0:
                    found.append(path)
            except OSError:
                continue
    return found


async def test_two_workspaces_start_isolated_and_stop_independently(
    tmp_path: Path,
) -> None:
    """Two boundaries run on separate networks; stopping A leaves B running."""
    paths, layout_root = _setup(tmp_path)
    _ = make_workspace(paths, layout_root, PRODUCT, "alpha")
    _ = make_workspace(paths, layout_root, PRODUCT, "beta")
    docker_engine = DockerEngine.for_server(paths)
    engine = _engine(paths, docker_engine)
    try:
        out_a = await _call(paths, engine, "start", "alpha")
        assert out_a["status"] == "done", out_a
        out_b = await _call(paths, engine, "start", "beta")
        assert out_b["status"] == "done", out_b
        id_a = out_a["result"]["container"]
        id_b = out_b["result"]["container"]
        assert id_a != id_b
        # From A, B's address is unreachable (separate networks).
        ip_b = _container_ip(id_b)
        probe = _docker("exec", id_a, "wget", "-T", "2", "-qO-", f"http://{ip_b}/")
        assert probe.returncode != 0
        policy = _docker_ok(
            "inspect", "-f", "{{.HostConfig.RestartPolicy.Name}}", id_a
        ).stdout.strip()
        assert policy == "no"
        # A file in the container layer survives stop and start.
        _ = _docker_ok("exec", id_a, "sh", "-c", "echo kept > /tmp/kept")
        out_stop = await _call(paths, engine, "stop", "alpha")
        assert out_stop["status"] == "done"
        state_b = _docker_ok("inspect", "-f", "{{.State.Status}}", id_b).stdout.strip()
        assert state_b == "running"
        _ = await _call(paths, engine, "start", "alpha")
        kept = _docker_ok("exec", id_a, "cat", "/tmp/kept")
        assert "kept" in kept.stdout
    finally:
        _cleanup_containers(paths)


async def test_hiding_and_window_on_the_generated_definition(tmp_path: Path) -> None:
    """Hidden siblings, the window (rows G63/G64/G68) and symlink refusal."""
    paths, layout_root = _setup(tmp_path)
    _workspace = make_workspace(paths, layout_root, PRODUCT, "main")
    sibling = layout_root / PRODUCT / "sibling"
    sibling.mkdir(parents=True)
    _ = (sibling / "secret.txt").write_text("secret\n", encoding="utf-8")
    other_wrapper = layout_root / "otherprod" / "w"
    other_wrapper.mkdir(parents=True)
    recording = typing.cast(_RecordingEngine, _RecordingEngine.for_server(paths))
    engine = _engine(paths, recording)
    try:
        outcome = await _call(paths, engine, "start", "main")
        assert outcome["status"] == "done", outcome
        container_id = outcome["result"]["container"]
        read = _docker("exec", container_id, "cat", str(sibling / "secret.txt"))
        assert read.returncode != 0
        # A wrapper created later is visible until a recreate hides it.
        late = layout_root / PRODUCT / "late"
        late.mkdir()
        _ = (late / "visible.txt").write_text("visible\n", encoding="utf-8")
        seen = _docker("exec", container_id, "cat", str(late / "visible.txt"))
        assert seen.returncode == 0
        stop_out = await _call(paths, engine, "stop", "main")
        assert stop_out["status"] == "done"
        # Growing the record's hidden set is recreate's job; use recreate.
        rec_out = await _call(
            paths, engine, "recreate", "main", {"layerLossAcknowledged": True}
        )
        assert rec_out["status"] == "done", rec_out
        container_id = rec_out["result"]["container"]
        started = await _call(paths, engine, "start", "main")
        assert started["status"] == "done", started
        hidden_read = _docker("exec", container_id, "cat", str(late / "visible.txt"))
        assert hidden_read.returncode != 0

        # Row D5.G63: remove the hidden sibling, start through the window.
        _ = await _call(paths, engine, "stop", "main")
        shutil.rmtree(sibling)
        recording.mountinfos.clear()
        started2 = await _call(paths, engine, "start", "main")
        assert started2["status"] == "done", started2
        assert str(sibling) in recording.mountinfos.get(container_id, "")
        assert not sibling.exists()
        assert _root_owned_under(layout_root) == []

        # Row D5.G64: another product's whole directory removed.
        _ = await _call(paths, engine, "stop", "main")
        shutil.rmtree(layout_root / "otherprod")
        started3 = await _call(paths, engine, "start", "main")
        assert started3["status"] == "done", started3
        assert _root_owned_under(layout_root) == []

        # Row D5.G68: a re-created sibling is visible while running, hidden
        # again at the next start.
        _ = await _call(paths, engine, "stop", "main")
        shutil.rmtree(sibling, ignore_errors=True)
        sibling.mkdir(parents=True)
        _ = (sibling / "secret.txt").write_text("secret\n", encoding="utf-8")
        started4 = await _call(paths, engine, "start", "main")
        assert started4["status"] == "done", started4
        assert (
            _docker("exec", container_id, "cat", str(sibling / "secret.txt")).returncode
            != 0
        )

        # A planted symlink at a hidden path refuses the start.
        _ = await _call(paths, engine, "stop", "main")
        shutil.rmtree(sibling)
        sibling.symlink_to(layout_root / ".shared", target_is_directory=True)
        refused = await _call(paths, engine, "start", "main")
        assert refused["status"] == "failed"
        assert refused["reason"] == "hidden-path-unsafe"
        state = _docker_ok(
            "inspect", "-f", "{{.State.Status}}", container_id
        ).stdout.strip()
        assert state == "exited"
    finally:
        _cleanup_containers(paths)


async def test_prepare_failure_and_unknown_image_fail_naming(tmp_path: Path) -> None:
    """A failing prepare removes the container; a bad image is named."""
    paths, layout_root = _setup(tmp_path)
    _ = make_workspace(paths, layout_root, PRODUCT, "badprep")
    _ = make_workspace(paths, layout_root, PRODUCT, "badimg")
    # Broken prepare for badprep: rewrite its product settings is global;
    # use a second product record instead.
    data = read_product_data(paths, PRODUCT)
    assert data is not None
    broken = container_settings(
        image="busybox:1.37",
        user=f"{os.getuid()}:{os.getgid()}",
        capabilities=(),
        prepare=(("sh", "-c", "exit 3"),),
        start=(("sh", "-c", "true"),),
    )
    broken_data = dataclasses.replace(
        data,
        definition=dataclasses.replace(data.definition, container=broken),
    )
    write_product_data(paths, PRODUCT, broken_data)
    engine = _engine(paths, DockerEngine.for_server(paths))
    try:
        outcome = await _call(paths, engine, "start", "badprep")
        assert outcome["status"] == "failed"
        assert outcome["reason"] == "prepare-failed"
        # Unknown image for badimg under its own settings.
        unknown = container_settings(
            image="example.invalid/no-such-image-xyz:1",
            user=f"{os.getuid()}:{os.getgid()}",
            capabilities=(),
            prepare=(),
            start=(),
        )
        write_product_data(
            paths,
            PRODUCT,
            dataclasses.replace(
                data,
                definition=dataclasses.replace(data.definition, container=unknown),
            ),
        )
        outcome2 = await _call(paths, engine, "start", "badimg")
        assert outcome2["status"] == "failed"
        assert outcome2["reason"] == "image-unavailable"
        assert "no-such-image-xyz" in str(outcome2["concerns"])
    finally:
        _cleanup_containers(paths)


async def test_failing_start_command_is_named_and_container_runs(
    tmp_path: Path,
) -> None:
    paths, layout_root = _setup(tmp_path)
    _ = make_workspace(paths, layout_root, PRODUCT, "main")
    engine_obj = DockerEngine.for_server(paths)
    engine = _engine(paths, engine_obj)
    # Script through the product definition: a failing start command.
    data = read_product_data(paths, PRODUCT)
    assert data is not None
    failing = container_settings(
        image="busybox:1.37",
        user=f"{os.getuid()}:{os.getgid()}",
        capabilities=(),
        prepare=(("sh", "-c", "true"),),
        start=(("sh", "-c", "echo nope; exit 4"),),
    )
    write_product_data(
        paths,
        PRODUCT,
        dataclasses.replace(
            data,
            definition=dataclasses.replace(data.definition, container=failing),
        ),
    )
    try:
        outcome = await _call(paths, engine, "start", "main")
        assert outcome["status"] == "done", outcome
        reports = outcome["result"]["startCommands"]
        assert reports[0]["outcome"] == "exited-non-zero"
        assert reports[0]["exitStatus"] == 4
        state = _docker_ok(
            "inspect", "-f", "{{.State.Status}}", outcome["result"]["container"]
        ).stdout.strip()
        assert state == "running"
    finally:
        _cleanup_containers(paths)


def _spawn_child(script: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(Path(__file__).resolve().parents[3]),
    )


async def test_killed_server_leaves_the_boundary_running(tmp_path: Path) -> None:
    """Kill -9 a child Hub inside a start: the container keeps running."""
    paths, layout_root = _setup(tmp_path)
    _ = make_workspace(paths, layout_root, PRODUCT, "main")
    ready = tmp_path / "child-ready"
    script = (
        "import asyncio, pathlib, sys\n"
        "sys.path.insert(0, 'finecode_hub/src')\n"
        "sys.path.insert(0, 'finecode_hub')\n"
        "from finecode_hub.paths import HubPaths, InstallIdentity\n"
        "from finecode_hub.boundaries.docker import DockerEngine\n"
        "from finecode_hub.boundaries.ops import boundary_specs\n"
        "from finecode_hub.engine import Engine, OperationCatalogue\n"
        "from finecode_hub.model import CallRequest\n"
        f"paths = HubPaths(state_dir=pathlib.Path({str(paths.state_dir)!r}), "
        "install=InstallIdentity(id='0000000000000000', prefix=pathlib.Path('/tmp')))\n"
        "async def main():\n"
        "    engine_obj = DockerEngine.for_server(paths)\n"
        "    engine = Engine(paths=paths, catalogue=OperationCatalogue(boundary_specs(paths, engine_obj)), release='0.1.0', container_engine=engine_obj)\n"
        "    started = await engine.call(CallRequest(operation='start', target={'product': 'hubtestproduct', 'workspace': 'main'}, params={}, subscribe=False), subscriber=None)\n"
        f"    pathlib.Path({str(ready)!r}).write_text(getattr(started, 'operation_id', 'started'))\n"
        "    await asyncio.sleep(3600)\n"
        "asyncio.run(main())\n"
    )
    child = _spawn_child(script)
    container_id: str | None = None
    try:
        deadline = time.monotonic() + 180
        while not ready.exists():
            assert time.monotonic() < deadline, "child never became ready"
            await asyncio.sleep(0.1)
        # Wait until the container exists and runs.
        for _ in range(600):
            record = read_workspace_record(paths, PRODUCT, "main")
            if (
                record is not None
                and record.container is not None
                and record.container.container_id
            ):
                container_id = record.container.container_id
                state = _docker("inspect", "-f", "{{.State.Status}}", container_id)
                if state.stdout.strip() == "running":
                    break
            await asyncio.sleep(0.1)
        assert container_id is not None
        child.send_signal(signal.SIGKILL)
        _ = child.wait(timeout=10)
        state = _docker_ok(
            "inspect", "-f", "{{.State.Status}}", container_id
        ).stdout.strip()
        assert state == "running"
    finally:
        if child.poll() is None:
            child.kill()
            _ = child.wait(timeout=10)
        _cleanup_containers(paths)


async def test_start_command_process_is_in_the_container_pid_namespace(
    tmp_path: Path,
) -> None:
    """A start command's sleep runs in the container's PID namespace only."""
    paths, layout_root = _setup(tmp_path)
    _ = make_workspace(paths, layout_root, PRODUCT, "main")
    data = read_product_data(paths, PRODUCT)
    assert data is not None
    sleeping = container_settings(
        image="busybox:1.37",
        user=f"{os.getuid()}:{os.getgid()}",
        capabilities=(),
        prepare=(("sh", "-c", "true"),),
        # Detached like FineCode's own start command: a start command runs in the
        # foreground up to START_COMMAND_BOUND_S, so a foreground sleep would hold
        # the start operation for the whole bound.
        start=(("sh", "-c", "sleep 300 </dev/null >/dev/null 2>&1 &"),),
    )
    write_product_data(
        paths,
        PRODUCT,
        dataclasses.replace(
            data,
            definition=dataclasses.replace(data.definition, container=sleeping),
        ),
    )
    engine = _engine(paths, DockerEngine.for_server(paths))
    try:
        outcome = await _call(paths, engine, "start", "main")
        assert outcome["status"] == "done", outcome
        own_ns = os.readlink("/proc/self/ns/pid")
        found_differing = False
        for proc in psutil.process_iter(["cmdline"]):
            try:
                cmdline = proc.info.get("cmdline") or []
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if "sleep" in cmdline and "300" in cmdline:
                try:
                    ns = os.readlink(f"/proc/{proc.pid}/ns/pid")
                except OSError:
                    continue
                if ns != own_ns:
                    found_differing = True
        assert found_differing
    finally:
        _cleanup_containers(paths)


async def test_concurrent_starts_and_a_rename_under_the_window(tmp_path: Path) -> None:
    """Two starts and a rename under the exclusion all succeed (row G73)."""
    paths, layout_root = _setup(tmp_path)
    _ = make_workspace(paths, layout_root, PRODUCT, "alpha")
    _ = make_workspace(paths, layout_root, PRODUCT, "beta")
    sibling = layout_root / PRODUCT / "sibling"
    sibling.mkdir(parents=True)
    _ = (sibling / "secret.txt").write_text("x", encoding="utf-8")
    third = layout_root / PRODUCT / "third"
    third.mkdir(parents=True)
    docker_engine = DockerEngine.for_server(paths)
    engine_a = _engine(paths, docker_engine)
    engine_b = _engine(paths, docker_engine)
    try:
        shutil.rmtree(sibling)

        async def rename_third() -> None:
            async with hold_window(paths, docker_engine):
                os.rename(third, layout_root / PRODUCT / "third-renamed")

        results = await asyncio.wait_for(
            asyncio.gather(
                _call(paths, engine_a, "start", "alpha"),
                _call(paths, engine_b, "start", "beta"),
                rename_third(),
            ),
            timeout=300,
        )
        assert results[0]["status"] == "done", results[0]
        assert results[1]["status"] == "done", results[1]
        assert (layout_root / PRODUCT / "third-renamed").is_dir()
        assert _root_owned_under(layout_root) == []
    finally:
        _cleanup_containers(paths)
    _ = listed_empty_paths
    _ = json.dumps


async def test_stop_of_a_paused_boundary_succeeds_only_when_exited(
    tmp_path: Path,
) -> None:
    """A paused container is not reported stopped while it is still paused."""
    paths, layout_root = _setup(tmp_path)
    _ = make_workspace(paths, layout_root, PRODUCT, "main")
    engine = _engine(paths, DockerEngine.for_server(paths))
    try:
        outcome = await _call(paths, engine, "start", "main")
        assert outcome["status"] == "done", outcome
        container_id = outcome["result"]["container"]
        _ = _docker_ok("pause", container_id)
        stop_outcome = await _call(paths, engine, "stop", "main")
        state = _docker_ok(
            "inspect", "-f", "{{.State.Status}}", container_id
        ).stdout.strip()
        assert stop_outcome["status"] != "done" or state == "exited"
    finally:
        _cleanup_containers(paths)
