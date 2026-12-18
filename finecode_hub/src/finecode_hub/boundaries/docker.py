"""The Docker CLI adapter for ``ContainerEngine`` (Task 4.6)."""

from __future__ import annotations

import json
import shutil
import typing
from collections.abc import Mapping, Sequence
from pathlib import Path

from finecode_hub.paths import HubPaths, server_environment
from finecode_hub.process import (
    OutputMode,
    ProcessFailure,
    ProcessFailureKind,
    ProcessLimits,
    ProcessResult,
    decode_tail,
    run_bounded,
)

from .engine import (
    ComposeProject,
    ContainerInfo,
    ContainerStatus,
    EngineAbsent,
    EngineCommandFailed,
    EngineUnavailable,
    ExecResult,
    ImageInfo,
    MountInfo,
    MountKind,
    PublishedPort,
)

_WHOLE_LIMIT = 16 * 1024 * 1024


def find_docker(environment: Mapping[str, str]) -> Path | None:
    """Resolve ``docker`` on the given PATH only."""
    found = shutil.which("docker", path=environment.get("PATH", ""))
    return Path(found) if found is not None else None


class DockerEngine:
    """``ContainerEngine`` over the ``docker`` CLI."""

    def __init__(
        self,
        docker: Path | None,
        *,
        environment: Mapping[str, str],
        work_dir: Path,
        call_bound_s: float = 30.0,
        pull_bound_s: float = 1800.0,
    ) -> None:
        self._docker = docker
        self._environment = dict(environment)
        self._work_dir = work_dir
        self._call_bound_s = call_bound_s
        self._pull_bound_s = pull_bound_s

    @classmethod
    def for_server(cls, paths: HubPaths) -> DockerEngine:
        """Build the engine a server uses: its own environment and work dir."""
        environment = server_environment(paths)
        return cls(
            find_docker(environment),
            environment=environment,
            work_dir=paths.boundaries_dir,
        )

    async def _run_process(
        self,
        args: Sequence[str],
        *,
        bound_s: float,
        mode: OutputMode = OutputMode.TAIL,
    ) -> ProcessResult:
        if self._docker is None:
            raise EngineAbsent("docker not found")
        self._work_dir.mkdir(parents=True, exist_ok=True)
        argv = (str(self._docker), *args)
        return await run_bounded(
            argv,
            cwd=self._work_dir,
            env=self._environment,
            limits=ProcessLimits(
                total_s=bound_s, stdout_limit=_WHOLE_LIMIT, tail_bytes=65536
            ),
            stdout_mode=mode,
        )

    async def _run(
        self,
        args: Sequence[str],
        *,
        bound_s: float,
        mode: OutputMode = OutputMode.TAIL,
    ) -> ProcessResult:
        try:
            return await self._run_process(args, bound_s=bound_s, mode=mode)
        except ProcessFailure as exc:
            raise EngineUnavailable(
                f"{' '.join(args[:2])} failed: {exc.detail}"
            ) from exc

    def _argv(self, args: Sequence[str]) -> tuple[str, ...]:
        return (str(self._docker), *args)

    async def _run_checked(
        self, args: Sequence[str], *, bound_s: float | None = None
    ) -> ProcessResult:
        result = await self._run(args, bound_s=bound_s or self._call_bound_s)
        if result.exit_status != 0:
            argv = self._argv(args)
            tail = decode_tail(result.stdout + result.stderr_tail)
            raise EngineCommandFailed(argv, result.exit_status, tail)
        return result

    @staticmethod
    def _container_from_json(entry: object) -> ContainerInfo:
        if not isinstance(entry, dict):
            raise EngineUnavailable("inconsistent answer: container is not an object")
        ident = entry.get("Id")
        name = entry.get("Name")
        state = entry.get("State")
        image_id = entry.get("Image")
        if (
            not isinstance(ident, str)
            or not isinstance(name, str)
            or not isinstance(state, dict)
            or not isinstance(image_id, str)
        ):
            raise EngineUnavailable(
                "inconsistent answer: container fields are malformed"
            )
        status_value = state.get("Status")
        if not isinstance(status_value, str):
            raise EngineUnavailable(
                "inconsistent answer: container status is malformed"
            )
        try:
            status = ContainerStatus(status_value)
        except ValueError as exc:
            raise EngineUnavailable(
                f"inconsistent answer: unknown container status {status_value!r}"
            ) from exc
        project: str | None = None
        hub_labels: tuple[tuple[str, str], ...] = ()
        config = entry.get("Config")
        if isinstance(config, dict):
            labels = config.get("Labels")
            if isinstance(labels, dict):
                label_value = labels.get("com.docker.compose.project")
                if isinstance(label_value, str):
                    project = label_value
                hub_labels = tuple(
                    sorted(
                        (key, value)
                        for key, value in labels.items()
                        if isinstance(key, str)
                        and isinstance(value, str)
                        and key.startswith("dev.finecode.hub.")
                    )
                )
        mounts: list[MountInfo] = []
        raw_mounts: object = entry.get("Mounts")
        if raw_mounts is None:
            raw_mounts = typing.cast(list[object], [])
        if not isinstance(raw_mounts, list):
            raise EngineUnavailable(
                "inconsistent answer: container mounts are malformed"
            )
        for mount in raw_mounts:
            if not isinstance(mount, dict):
                raise EngineUnavailable("inconsistent answer: mount is malformed")
            destination = mount.get("Destination")
            if not isinstance(destination, str):
                raise EngineUnavailable("inconsistent answer: mount destination")
            source = mount.get("Source")
            type_value = mount.get("Type")
            kind_map = {
                "bind": MountKind.BIND,
                "volume": MountKind.VOLUME,
                "tmpfs": MountKind.TMPFS,
            }
            kind = kind_map.get(type_value) if isinstance(type_value, str) else None
            mounts.append(
                MountInfo(
                    kind=kind if kind is not None else MountKind.OTHER,
                    source=source if isinstance(source, str) else None,
                    destination=destination,
                )
            )
        published: list[PublishedPort] = []
        network_settings = entry.get("NetworkSettings")
        raw_ports: object = None
        if isinstance(network_settings, dict):
            raw_ports = network_settings.get("Ports")
        if raw_ports is not None:
            if not isinstance(raw_ports, dict):
                raise EngineUnavailable(
                    "inconsistent answer: container ports are malformed"
                )
            for key in sorted(raw_ports):
                bindings = raw_ports[key]
                if bindings is None:
                    # Trap: `docker inspect` reports a port the image EXPOSEs but
                    # nobody published as `"6379/tcp": null`, not `[]`. Refusing it
                    # made every service container unobservable on a real engine;
                    # fake-engine tests never produce it.
                    continue
                if not isinstance(bindings, list):
                    raise EngineUnavailable(
                        "inconsistent answer: container ports are malformed"
                    )
                port_text, _, protocol = key.partition("/")
                try:
                    private_port = int(port_text)
                except ValueError as exc:
                    raise EngineUnavailable(
                        "inconsistent answer: container ports are malformed"
                    ) from exc
                for binding in bindings:
                    if not isinstance(binding, dict):
                        raise EngineUnavailable(
                            "inconsistent answer: container ports are malformed"
                        )
                    host_ip = binding.get("HostIp")
                    host_port_value = binding.get("HostPort")
                    if not isinstance(host_ip, str) or not isinstance(
                        host_port_value, str
                    ):
                        raise EngineUnavailable(
                            "inconsistent answer: container ports are malformed"
                        )
                    try:
                        host_port = int(host_port_value)
                    except ValueError as exc:
                        raise EngineUnavailable(
                            "inconsistent answer: container ports are malformed"
                        ) from exc
                    published.append(
                        PublishedPort(
                            private_port=private_port,
                            protocol=protocol or "tcp",
                            host_ip=host_ip,
                            host_port=host_port,
                        )
                    )
        clean_name = name.removeprefix("/")
        return ContainerInfo(
            id=ident,
            name=clean_name,
            status=status,
            project=project,
            mounts=tuple(mounts),
            image_id=image_id,
            hub_labels=hub_labels,
            published=tuple(published),
        )

    async def list_containers(self) -> tuple[ContainerInfo, ...]:
        result = await self._run(
            ("ps", "-a", "-q", "--no-trunc"),
            bound_s=self._call_bound_s,
            mode=OutputMode.WHOLE,
        )
        if result.exit_status != 0:
            raise EngineUnavailable(
                f"ps failed ({result.exit_status}): {decode_tail(result.stderr_tail)}"
            )
        ids = [
            line.strip()
            for line in result.stdout.decode("utf-8", "replace").splitlines()
            if line.strip()
        ]
        if not ids:
            return ()
        inspected = await self._run(
            ("inspect", *ids), bound_s=self._call_bound_s, mode=OutputMode.WHOLE
        )
        if inspected.exit_status != 0:
            raise EngineUnavailable(
                f"inspect failed ({inspected.exit_status}): {decode_tail(inspected.stderr_tail)}"
            )
        try:
            parsed = json.loads(inspected.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EngineUnavailable(
                f"inconsistent answer: inspect is not JSON: {exc}"
            ) from exc
        if not isinstance(parsed, list):
            raise EngineUnavailable("inconsistent answer: inspect is not a list")
        containers = tuple(self._container_from_json(entry) for entry in parsed)
        if {c.id for c in containers} != set(ids):
            raise EngineUnavailable(
                "inconsistent answer: ps and inspect disagree on container ids"
            )
        return containers

    async def inspect(self, container_id: str) -> ContainerInfo | None:
        result = await self._run(
            ("inspect", container_id),
            bound_s=self._call_bound_s,
            mode=OutputMode.WHOLE,
        )
        if result.exit_status != 0:
            stderr_text = result.stderr_tail.decode("utf-8", "replace")
            stdout_text = result.stdout.decode("utf-8", "replace")
            if "No such object" in stderr_text or "No such object" in stdout_text:
                return None
            raise EngineUnavailable(
                f"inspect failed ({result.exit_status}): {decode_tail(result.stderr_tail)}"
            )
        try:
            parsed = json.loads(result.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EngineUnavailable(
                f"inconsistent answer: inspect is not JSON: {exc}"
            ) from exc
        if not isinstance(parsed, list) or len(parsed) != 1:
            raise EngineUnavailable("inconsistent answer: inspect is not one container")
        return self._container_from_json(parsed[0])

    async def pull(self, image: str) -> ImageInfo:
        await self._run_checked(("pull", image), bound_s=self._pull_bound_s)
        result = await self._run(
            ("image", "inspect", image),
            bound_s=self._call_bound_s,
            mode=OutputMode.WHOLE,
        )
        if result.exit_status != 0:
            raise EngineUnavailable(
                f"image inspect failed ({result.exit_status}): {decode_tail(result.stderr_tail)}"
            )
        try:
            parsed = json.loads(result.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EngineUnavailable(
                f"inconsistent answer: image inspect is not JSON: {exc}"
            ) from exc
        if (
            not isinstance(parsed, list)
            or not parsed
            or not isinstance(parsed[0], dict)
        ):
            raise EngineUnavailable("inconsistent answer: image inspect shape")
        entry = parsed[0]
        image_id = entry.get("Id")
        if not isinstance(image_id, str):
            raise EngineUnavailable("inconsistent answer: image id")
        digests = entry.get("RepoDigests")
        repo_digest: str | None = None
        if isinstance(digests, list) and digests and isinstance(digests[0], str):
            repo_digest = digests[0]
        return ImageInfo(reference=image, image_id=image_id, repo_digest=repo_digest)

    async def create(self, project: ComposeProject) -> str:
        base = (
            "compose",
            "-p",
            project.name,
            "-f",
            str(project.file),
            "--project-directory",
            str(project.directory),
        )
        await self._run_checked((*base, "create", "--no-recreate", "--pull", "never"))
        result = await self._run(
            (*base, "ps", "-a", "-q"), bound_s=self._call_bound_s, mode=OutputMode.WHOLE
        )
        if result.exit_status != 0:
            raise EngineUnavailable(
                f"compose ps failed ({result.exit_status}): {decode_tail(result.stderr_tail)}"
            )
        ids = [
            line.strip()
            for line in result.stdout.decode("utf-8", "replace").splitlines()
            if line.strip()
        ]
        if len(ids) != 1:
            raise EngineUnavailable(
                f"inconsistent answer: compose ps listed {len(ids)} containers"
            )
        return ids[0]

    async def start(self, container_id: str) -> None:
        _ = await self._run_checked(("start", container_id))

    async def stop(self, container_id: str, grace_s: float) -> None:
        grace = str(int(grace_s)) if float(grace_s).is_integer() else str(grace_s)
        # Trap: a container that ignores SIGTERM (otel-lgtm) uses the whole grace
        # before Docker kills it, so a bound equal to the grace reports a stop
        # that is working as failed. The bound adds the ordinary call bound.
        _ = await self._run_checked(
            ("stop", "-t", grace, container_id),
            bound_s=float(grace_s) + self._call_bound_s,
        )

    async def remove(self, container_id: str) -> None:
        _ = await self._run_checked(("rm", container_id))

    async def copy_in(self, container_id: str, source: Path, destination: str) -> None:
        _ = await self._run_checked(
            ("cp", str(source), f"{container_id}:{destination}")
        )

    async def remove_volume(self, name: str) -> None:
        result = await self._run(("volume", "rm", name), bound_s=self._call_bound_s)
        if result.exit_status == 0:
            return
        text = (result.stdout + result.stderr_tail).decode("utf-8", "replace")
        if "no such volume" in text:
            return
        raise EngineCommandFailed(
            self._argv(("volume", "rm", name)),
            result.exit_status,
            decode_tail(result.stderr_tail),
        )

    async def remove_network(self, name: str) -> None:
        result = await self._run(("network", "rm", name), bound_s=self._call_bound_s)
        if result.exit_status == 0:
            return
        text = (result.stdout + result.stderr_tail).decode("utf-8", "replace")
        if "not found" in text:
            return
        raise EngineCommandFailed(
            self._argv(("network", "rm", name)),
            result.exit_status,
            decode_tail(result.stderr_tail),
        )

    async def ensure_network(self, name: str, labels: Mapping[str, str]) -> None:
        result = await self._run(
            ("network", "inspect", name),
            bound_s=self._call_bound_s,
            mode=OutputMode.WHOLE,
        )
        if result.exit_status != 0:
            text = (result.stdout + result.stderr_tail).decode("utf-8", "replace")
            if "no such" in text.lower() or "not found" in text.lower():
                args: list[str] = ["network", "create"]
                for key in sorted(labels):
                    args.extend(["--label", f"{key}={labels[key]}"])
                args.append(name)
                _ = await self._run_checked(tuple(args))
                return
            raise EngineUnavailable(
                f"network inspect failed ({result.exit_status}): {decode_tail(result.stderr_tail)}"
            )
        try:
            parsed = json.loads(result.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EngineUnavailable(
                f"inconsistent answer: network inspect is not JSON: {exc}"
            ) from exc
        entries = parsed if isinstance(parsed, list) else [parsed]
        if not entries or not isinstance(entries[0], dict):
            raise EngineUnavailable("inconsistent answer: network inspect shape")
        raw_labels = entries[0].get("Labels")
        existing: dict[str, str] = {}
        if isinstance(raw_labels, dict):
            existing = {
                k: v
                for k, v in raw_labels.items()
                if isinstance(k, str) and isinstance(v, str)
            }
        if any(existing.get(key) != value for key, value in labels.items()):
            raise EngineCommandFailed(
                self._argv(("network", "inspect", name)),
                1,
                f"network {name} exists without the required labels",
            )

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
        args: list[str] = ["exec"]
        if user is not None:
            args.extend(["--user", user])
        args.extend(["--workdir", workdir])
        for key in sorted(env):
            args.extend(["--env", f"{key}={env[key]}"])
        args.append(container_id)
        args.extend(argv)
        try:
            result = await self._run_process(tuple(args), bound_s=bound_s)
        except ProcessFailure as exc:
            if exc.kind is ProcessFailureKind.TIMED_OUT:
                return ExecResult(
                    exit_status=None,
                    timed_out=True,
                    output_tail=decode_tail(exc.stderr_tail),
                )
            raise EngineUnavailable(f"exec failed: {exc.detail}") from exc
        return ExecResult(
            exit_status=result.exit_status,
            timed_out=False,
            output_tail=decode_tail(result.stdout),
        )
