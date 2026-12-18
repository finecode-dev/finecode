"""An in-memory ``ContainerEngine`` for Hub tests (Task 4.6)."""

from __future__ import annotations

import asyncio
import dataclasses
import fcntl
import hashlib
import json
import os
import typing
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from finecode_hub.boundaries.engine import (
    ComposeProject,
    ContainerInfo,
    ContainerStatus,
    EngineCommandFailed,
    EngineUnavailable,
    ExecResult,
    ImageInfo,
    MountInfo,
    MountKind,
    PublishedPort,
)
from finecode_hub.paths import HubPaths


def _escape_mount_point(path: str) -> str:
    return (
        path.replace("\\", "\\134")
        .replace(" ", "\\040")
        .replace("\t", "\\011")
        .replace("\n", "\\012")
    )


class FakeEngine:
    """In-memory engine with gates, scripted execs and injectable failures."""

    def __init__(
        self, paths: HubPaths | None = None, *, call_bound_s: float = 30.0
    ) -> None:
        self.paths = paths
        self.call_bound_s = call_bound_s
        self.containers: dict[str, ContainerInfo] = {}
        self.networks: set[str] = set()
        self.images: dict[str, ImageInfo] = {}
        self.calls: list[tuple[object, ...]] = []
        self.unavailable_on: set[str] = set()
        self.fail_on: set[str] = set()
        self.gates: dict[str, asyncio.Event] = {}
        self.exec_results: dict[tuple[str, ...], ExecResult] = {}
        self.on_exec: Callable[[tuple[str, ...]], None] | None = None
        self.stop_leaves_running: set[str] = set()
        self.network_labels: dict[str, dict[str, str]] = {}
        self.pull_failures: set[str] = set()
        self.start_failures: set[str] = set()
        self.start_failures_once: set[str] = set()
        self.engine_made: list[Path] = []
        self.volumes: set[str] = set()
        self.copies: list[tuple[str, str, bytes]] = []
        self._compose_ports: dict[str, list[tuple[int, str, str]]] = {}
        self._next_host_port = 49152
        self._counter = 0

    # -- test helpers ------------------------------------------------------
    def add_container(self, container: ContainerInfo) -> ContainerInfo:
        self.containers[container.id] = container
        return container

    def set_status(self, container_id: str, status: ContainerStatus) -> None:
        current = self.containers[container_id]
        self.containers[container_id] = dataclasses.replace(current, status=status)

    def gate(self, name: str) -> asyncio.Event:
        event = asyncio.Event()
        self.gates[name] = event
        return event

    def _log(self, *entry: object) -> None:
        self.calls.append(entry)

    async def _enter(self, name: str) -> None:
        self._log(name)
        if name in self.unavailable_on:
            raise EngineUnavailable(f"{name} unavailable")
        gate = self.gates.get(name)
        if gate is not None:
            try:
                await asyncio.wait_for(gate.wait(), timeout=self.call_bound_s)
            except TimeoutError:
                raise EngineUnavailable("timed out") from None
        if name in self.fail_on:
            raise EngineCommandFailed((name,), 1, f"{name} refused")

    def _window_held(self) -> bool:
        if self.paths is None:
            return True
        lock_path = self.paths.window_lock_path
        if not lock_path.exists():
            return False
        fd = os.open(lock_path, os.O_RDWR)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        finally:
            os.close(fd)

    # -- ContainerEngine ---------------------------------------------------
    async def list_containers(self) -> tuple[ContainerInfo, ...]:
        await self._enter("list_containers")
        return tuple(self.containers.values())

    async def inspect(self, container_id: str) -> ContainerInfo | None:
        await self._enter("inspect")
        self._log("inspect", container_id)
        return self.containers.get(container_id)

    async def pull(self, image: str) -> ImageInfo:
        await self._enter("pull")
        self._log("pull", image)
        if image in self.pull_failures:
            raise EngineCommandFailed(("pull", image), 1, f"pull failed for {image}")
        digest = hashlib.sha256(image.encode()).hexdigest()
        info = ImageInfo(
            reference=image,
            image_id=f"sha256:{digest}",
            repo_digest=f"{image.split(':')[0]}@sha256:{digest}",
        )
        self.images[image] = info
        return info

    async def create(self, project: ComposeProject) -> str:
        await self._enter("create")
        self._log("create", project.name)
        self._counter += 1
        container_id = f"fake-container-{self._counter}"
        mounts: list[MountInfo] = []
        image_id = ""
        parsed: object = {}
        try:
            parsed = json.loads(project.file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            parsed = typing.cast(dict[str, object], {})
        services = parsed.get("services") if isinstance(parsed, dict) else None
        service_key = "workspace"
        service: object = None
        if isinstance(services, dict):
            if "workspace" in services:
                service = services.get("workspace")
            elif services:
                service_key = next(iter(services))
                service = services.get(service_key)
        # External networks named by the compose file must already exist.
        networks_decl = parsed.get("networks") if isinstance(parsed, dict) else None
        if isinstance(networks_decl, dict):
            for net_value in networks_decl.values():
                if isinstance(net_value, dict) and net_value.get("external") is True:
                    net_name = net_value.get("name")
                    if (
                        isinstance(net_name, str)
                        and net_name not in self.networks
                        and net_name not in self.network_labels
                    ):
                        raise EngineCommandFailed(
                            ("create", project.name), 1, f"network {net_name} not found"
                        )
        hub_labels: tuple[tuple[str, str], ...] = ()
        if isinstance(service, dict):
            raw_labels = service.get("labels")
            if isinstance(raw_labels, dict):
                hub_labels = tuple(
                    sorted(
                        (k, v)
                        for k, v in raw_labels.items()
                        if isinstance(k, str) and isinstance(v, str)
                    )
                )
            image_ref = service.get("image")
            if isinstance(image_ref, str) and image_ref in self.images:
                image_id = self.images[image_ref].image_id
            volumes = service.get("volumes")
            if isinstance(volumes, list):
                for volume in volumes:
                    if not isinstance(volume, dict):
                        continue
                    vtype = volume.get("type")
                    target = volume.get("target")
                    source = volume.get("source")
                    if not isinstance(target, str):
                        continue
                    if vtype == "bind":
                        kind = MountKind.BIND
                    elif vtype == "tmpfs":
                        kind = MountKind.TMPFS
                    elif vtype == "volume":
                        kind = MountKind.VOLUME
                    else:
                        kind = MountKind.OTHER
                    mounts.append(
                        MountInfo(
                            kind=kind,
                            source=source if isinstance(source, str) else None,
                            destination=target,
                        )
                    )
        declared_volumes = parsed.get("volumes") if isinstance(parsed, dict) else None
        if isinstance(declared_volumes, dict):
            for key in declared_volumes:
                if isinstance(key, str):
                    self.volumes.add(f"{project.name}_{key}")
        ports_spec: list[tuple[int, str, str]] = []
        if isinstance(service, dict):
            raw_ports = service.get("ports")
            if isinstance(raw_ports, list):
                for port_entry in raw_ports:
                    if not isinstance(port_entry, dict):
                        continue
                    target = port_entry.get("target")
                    host_ip = port_entry.get("host_ip")
                    protocol = port_entry.get("protocol")
                    if isinstance(target, int) and isinstance(host_ip, str):
                        ports_spec.append(
                            (
                                target,
                                protocol if isinstance(protocol, str) else "tcp",
                                host_ip,
                            )
                        )
        self._compose_ports[container_id] = ports_spec
        self.networks.add(f"{project.name}_default")
        self.containers[container_id] = ContainerInfo(
            id=container_id,
            name=f"{project.name}-{service_key}-1",
            status=ContainerStatus.CREATED,
            project=project.name,
            mounts=tuple(mounts),
            image_id=image_id,
            hub_labels=hub_labels,
        )
        return container_id

    async def start(self, container_id: str) -> None:
        await self._enter("start")
        self._log("start", container_id)
        container = self.containers.get(container_id)
        if container is None:
            raise EngineCommandFailed(("start", container_id), 1, "no such container")
        _exempt = any(
            k
            in (
                "dev.finecode.hub.service-product",
                "dev.finecode.hub.forwarder-product",
            )
            for k, _v in container.hub_labels
        )
        if not _exempt and not self._window_held():
            raise AssertionError("engine start outside a window")
        if (
            container.project is not None
            and container.project in self.start_failures_once
        ):
            self.start_failures_once.discard(container.project)
            raise EngineCommandFailed(
                ("start", container_id),
                1,
                f"start failed for project {container.project}",
            )
        if container.project is not None and container.project in self.start_failures:
            raise EngineCommandFailed(
                ("start", container_id),
                1,
                f"start failed for project {container.project}",
            )
        published: list[PublishedPort] = []
        for private_port, protocol, host_ip in self._compose_ports.get(
            container_id, []
        ):
            published.append(
                PublishedPort(
                    private_port=private_port,
                    protocol=protocol,
                    host_ip=host_ip,
                    host_port=self._next_host_port,
                )
            )
            self._next_host_port += 1
        self.containers[container_id] = dataclasses.replace(
            container,
            status=ContainerStatus.RUNNING,
            mounts=self._resolve_tmpfs_mounts(container),
            published=tuple(published),
        )

    def _resolve_tmpfs_mounts(self, container: ContainerInfo) -> tuple[MountInfo, ...]:
        new_mounts: list[MountInfo] = []
        for mount in container.mounts:
            if mount.kind is MountKind.TMPFS:
                target = Path(mount.destination)
                if target.is_symlink():
                    resolved = target.resolve()
                    new_mounts.append(
                        dataclasses.replace(mount, destination=str(resolved))
                    )
                    continue
                if not target.exists():
                    target.mkdir(parents=True, exist_ok=True)
                    self.engine_made.append(target)
            new_mounts.append(mount)
        return tuple(new_mounts)

    async def stop(self, container_id: str, grace_s: float) -> None:
        await self._enter("stop")
        self._log("stop", container_id, grace_s)
        if (
            container_id in self.containers
            and container_id not in self.stop_leaves_running
        ):
            self.set_status(container_id, ContainerStatus.EXITED)

    async def remove(self, container_id: str) -> None:
        await self._enter("remove")
        self._log("remove", container_id)
        _ = self.containers.pop(container_id, None)

    @staticmethod
    def _read_source(source: Path) -> bytes:
        return source.read_bytes()

    async def copy_in(self, container_id: str, source: Path, destination: str) -> None:
        await self._enter("copy_in")
        data = self._read_source(source)
        self.copies.append((container_id, destination, data))
        self._log("copy_in", container_id, destination)

    async def remove_volume(self, name: str) -> None:
        await self._enter("remove_volume")
        self._log("remove_volume", name)
        self.volumes.discard(name)

    async def remove_network(self, name: str) -> None:
        await self._enter("remove_network")
        self._log("remove_network", name)
        self.networks.discard(name)
        _ = self.network_labels.pop(name, None)

    async def ensure_network(self, name: str, labels: Mapping[str, str]) -> None:
        await self._enter("ensure_network")
        self._log("ensure_network", name, dict(labels))
        existing = self.network_labels.get(name)
        if name in self.networks or existing is not None:
            current = existing or {}
            if any(current.get(k) != v for k, v in labels.items()):
                raise EngineCommandFailed(
                    ("network", "inspect", name),
                    1,
                    f"network {name} exists without the required labels",
                )
            _ = self.network_labels.setdefault(name, dict(labels))
            return
        self.networks.add(name)
        self.network_labels[name] = dict(labels)

    def mountinfo_text(self, container: ContainerInfo) -> str:
        lines = ["0 0 0:1 / / rw,relatime - ext4 /dev/root rw"]
        for mount in container.mounts:
            point = _escape_mount_point(mount.destination)
            fstype = "tmpfs" if mount.kind is MountKind.TMPFS else "ext4"
            lines.append(f"0 0 0:2 {point} {point} rw,relatime - {fstype} /dev -")
        return "\n".join(lines) + "\n"

    async def exec(
        self,
        container_id: str,
        argv: Sequence[str],
        *,
        user: str | None,
        workdir: str,
        env: Mapping[str, str],
        bound_s: float,
    ) -> ExecResult:
        await self._enter("exec")
        argv_tuple = tuple(argv)
        self._log("exec", container_id, argv_tuple, user, workdir, dict(env), bound_s)
        if self.on_exec is not None:
            self.on_exec(argv_tuple)
        container = self.containers.get(container_id)
        if container is None:
            raise EngineUnavailable("no such container")
        scripted = self.exec_results.get(argv_tuple)
        if scripted is not None:
            return scripted
        if argv_tuple == ("id", "-u"):
            return ExecResult(0, False, str(os.getuid()))
        if argv_tuple == ("id", "-g"):
            return ExecResult(0, False, str(os.getgid()))
        if argv_tuple == ("cat", "/proc/self/mountinfo"):
            return ExecResult(
                exit_status=0,
                timed_out=False,
                output_tail=self.mountinfo_text(container),
            )
        return ExecResult(exit_status=0, timed_out=False, output_tail="")
