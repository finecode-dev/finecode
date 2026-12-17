"""The Hub-generated container definition: generation and contract checks."""

from __future__ import annotations

import enum
import hashlib
import json
import os
import re
import stat
import typing
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final, NotRequired, TypedDict

from finecode_jsonrpc import JsonObject

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.paths import SOCKET_PATH_LIMIT, HubPaths
from finecode_hub.products.definition import ContainerSettings
from finecode_hub.records import write_record_atomic

from .engine import ComposeProject

ENDPOINT_MOUNT_PATH: Final = PurePosixPath("/run/finecode-hub")
TEMPLATE_VERSION: Final = 1
MOUNT_CHECK_ARGV: Final = ("cat", "/proc/self/mountinfo")
MOUNT_CHECK_BOUND_S: Final = 30.0

_SOCKET_SOURCES = frozenset({"/var/run/docker.sock", "/run/docker.sock"})


class ContractCondition(enum.StrEnum):
    """A failed condition of the generated definition's contract check."""

    ONE_LAYOUT_MOUNT = "one-layout-mount"
    REACHABLE_PATHS = "reachable-paths"
    HELD_NOT_HIDDEN = "held-not-hidden"
    SHARED_NOT_HIDDEN = "shared-not-hidden"
    HIDDEN_UNDER_LAYOUT = "hidden-under-layout"
    NO_EXTRA_MOUNT = "no-extra-mount"
    NO_PORT = "no-port"
    NO_ENGINE_SOCKET = "no-engine-socket"
    ENDPOINT_OUTSIDE = "endpoint-outside"
    HELD_COVERED = "held-covered"
    HIDING_NOT_APPLIED = "hiding-not-applied"
    MOUNTS_UNREADABLE = "mounts-unreadable"


class ComposeBindOptionsJson(TypedDict):
    create_host_path: bool


class ComposeTmpfsOptionsJson(TypedDict):
    size: NotRequired[int]


class ComposeBindJson(TypedDict):
    type: str
    source: NotRequired[str]
    target: str
    read_only: NotRequired[bool]
    bind: NotRequired[ComposeBindOptionsJson]
    tmpfs: NotRequired[ComposeTmpfsOptionsJson]


class ComposeTmpfsJson(TypedDict):
    type: str
    target: str
    read_only: NotRequired[bool]
    tmpfs: NotRequired[ComposeTmpfsOptionsJson]


ComposeVolumeJson = ComposeBindJson | ComposeTmpfsJson


class ComposeServiceJson(TypedDict):
    image: str
    user: NotRequired[str]
    cap_add: NotRequired[list[str]]
    init: bool
    command: list[str]
    working_dir: str
    restart: str
    labels: dict[str, str]
    volumes: list[ComposeVolumeJson]


class ComposeFileJson(TypedDict):
    services: dict[str, ComposeServiceJson]


@dataclass(frozen=True)
class GeneratedDefinition:
    """A generated compose definition and everything derived from it."""

    project: ComposeProject
    digest: str
    hidden: tuple[Path, ...]
    endpoint_dir: Path
    compose: ComposeFileJson


def project_name(product: str, workspace: str) -> str:
    digest = hashlib.sha256(f"{product}/{workspace}".encode()).hexdigest()[:20]
    return f"fch-{digest}"


def definition_digest(
    layout_root: Path,
    product: str,
    workspace: str,
    settings: ContainerSettings,
) -> str:
    wrapper = layout_root / product / workspace
    payload = {
        "templateVersion": TEMPLATE_VERSION,
        "image": settings.image,
        "user": settings.user,
        "capabilities": [capability.value for capability in settings.capabilities],
        "layoutRoot": os.fspath(layout_root),
        "wrapper": os.fspath(wrapper),
        "endpointMount": ENDPOINT_MOUNT_PATH.as_posix(),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _is_real_dir(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode)


def list_hidden(
    layout_root: Path,
    product: str,
    workspace: str,
    recorded_wrappers: Iterable[Path],
    *,
    made: frozenset[Path] = frozenset(),
) -> tuple[Path, ...]:
    """Every real directory under the layout but the held wrapper and shared."""
    wrapper = layout_root / product / workspace
    found: set[Path] = set()

    def scan(directory: Path, skip: frozenset[str]) -> None:
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name in skip:
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    found.add(Path(entry.path))

        except OSError:
            return

    scan(layout_root / product, frozenset({workspace}))
    scan(layout_root, frozenset({product, ".shared"}))
    for recorded in recorded_wrappers:
        if recorded != wrapper and recorded.is_dir():
            found.add(recorded)
    found.discard(wrapper)
    found.discard(layout_root / ".shared")
    for path in made:
        found.discard(path)
    return tuple(sorted(found))


def is_hidden(path: Path, hidden: Iterable[Path]) -> bool:
    """Whether ``path`` or an ancestor of it is in ``hidden``."""
    return any(candidate == path or candidate in path.parents for candidate in hidden)


def generate(
    paths: HubPaths,
    *,
    layout_root: Path,
    product: str,
    workspace: str,
    settings: ContainerSettings,
    hidden: tuple[Path, ...],
) -> GeneratedDefinition:
    """Build the generated definition. Pure: writes nothing."""
    wrapper = layout_root / product / workspace
    name = project_name(product, workspace)
    endpoint_dir = paths.endpoint_dir(product, workspace)
    digest = definition_digest(layout_root, product, workspace, settings)
    directory = paths.boundaries_dir / name
    volumes: list[ComposeVolumeJson] = [
        {
            "type": "bind",
            "source": os.fspath(layout_root),
            "target": os.fspath(layout_root),
            "bind": {"create_host_path": False},
        }
    ]
    volumes.extend(
        {"type": "tmpfs", "target": os.fspath(hidden_path), "read_only": True}
        for hidden_path in hidden
    )
    volumes.append(
        {
            "type": "bind",
            "source": os.fspath(endpoint_dir),
            "target": ENDPOINT_MOUNT_PATH.as_posix(),
            "bind": {"create_host_path": False},
        }
    )
    service: ComposeServiceJson = {
        "image": settings.image,
        "init": True,
        "command": ["sleep", "infinity"],
        "working_dir": os.fspath(wrapper / "source"),
        "restart": "no",
        "labels": {
            "dev.finecode.hub.product": product,
            "dev.finecode.hub.workspace": workspace,
            "dev.finecode.hub.definition-digest": digest,
        },
        "volumes": volumes,
    }
    if settings.user is not None:
        service["user"] = settings.user
    if settings.capabilities:
        service["cap_add"] = [capability.value for capability in settings.capabilities]
    compose: ComposeFileJson = {"services": {"workspace": service}}
    return GeneratedDefinition(
        project=ComposeProject(
            name=name, file=directory / "compose.json", directory=directory
        ),
        digest=digest,
        hidden=hidden,
        endpoint_dir=endpoint_dir,
        compose=compose,
    )


def write_definition(definition: GeneratedDefinition) -> None:
    """Atomically write the compose JSON at the project's file."""
    write_record_atomic(
        definition.project.file,
        typing.cast(JsonObject, definition.compose),
    )


def _refuse(
    condition: ContractCondition, message: str, path: Path | str | None = None
) -> HubRefusal:
    concerns: dict[str, object] = {"condition": condition.value}
    if path is not None:
        concerns["path"] = str(path)
    return HubRefusal(
        ReasonName.BOUNDARY_CONTRACT_FAILED,
        message,
        **concerns,  # type: ignore[arg-type]
    )


def check_generated(
    definition: GeneratedDefinition, *, layout_root: Path, wrapper: Path
) -> None:
    """The Hub's ADR-0216 contract check of its generated definition."""
    service = definition.compose["services"]["workspace"]
    volumes = service["volumes"]
    layout = os.fspath(layout_root)
    layout_binds = [
        volume
        for volume in volumes
        if volume.get("type") == "bind"
        and volume.get("source") == layout
        and volume.get("target") == layout
    ]
    if len(layout_binds) != 1:
        raise _refuse(
            ContractCondition.ONE_LAYOUT_MOUNT,
            "Generated definition does not bind the layout root exactly once",
            layout_root,
        )
    for volume in volumes:
        source = volume.get("source")
        target = volume.get("target", "")
        if (
            isinstance(source, str)
            and (source in _SOCKET_SOURCES or source.endswith(".sock"))
        ) or target in _SOCKET_SOURCES:
            raise _refuse(
                ContractCondition.NO_ENGINE_SOCKET,
                "Generated definition mounts an engine socket",
                target or str(source or ""),
            )
    if "ports" in service:
        raise _refuse(
            ContractCondition.NO_PORT,
            "Generated definition publishes a port",
        )
    for hidden_path in definition.hidden:
        if hidden_path == layout_root or layout_root not in hidden_path.parents:
            raise _refuse(
                ContractCondition.HIDDEN_UNDER_LAYOUT,
                "Generated definition hides a path outside the layout root",
                hidden_path,
            )
    shared = layout_root / ".shared"
    if is_hidden(wrapper, definition.hidden):
        raise _refuse(
            ContractCondition.HELD_NOT_HIDDEN,
            "Generated definition hides the held wrapper",
            wrapper,
        )
    if is_hidden(shared, definition.hidden):
        raise _refuse(
            ContractCondition.SHARED_NOT_HIDDEN,
            "Generated definition hides the shared directory",
            shared,
        )
    endpoint = definition.endpoint_dir
    endpoints_root = (
        endpoint.parent.parent if len(endpoint.parents) > 2 else endpoint.parent
    )
    if (
        endpoint == layout_root
        or layout_root in endpoint.parents
        or endpoints_root in layout_root.parents
        or layout_root == endpoints_root
    ):
        raise _refuse(
            ContractCondition.ENDPOINT_OUTSIDE,
            "Generated definition's endpoint directory is not outside the layout root",
            endpoint,
        )
    hidden_targets = {os.fspath(path) for path in definition.hidden}
    for volume in volumes:
        if volume in layout_binds:
            continue
        target = volume.get("target", "")
        if volume.get("type") == "tmpfs" and target in hidden_targets:
            continue
        if (
            volume.get("type") == "bind"
            and target == ENDPOINT_MOUNT_PATH.as_posix()
            and volume.get("source") == os.fspath(endpoint)
        ):
            continue
        raise _refuse(
            ContractCondition.NO_EXTRA_MOUNT,
            "Generated definition has a mount beyond the layout, hiding and endpoint mounts",
            target,
        )


def _unsafe_endpoint(message: str, path: Path, limit: int | None = None) -> HubRefusal:
    if limit is not None:
        return HubRefusal(
            ReasonName.ENDPOINT_DIR_UNSAFE, message, path=str(path), limit=limit
        )
    return HubRefusal(ReasonName.ENDPOINT_DIR_UNSAFE, message, path=str(path))


def ensure_endpoint_dir(paths: HubPaths, product: str, workspace: str) -> Path:
    """Ensure the endpoint directory is a real 0700 directory of this user."""
    endpoint = paths.endpoint_dir(product, workspace)
    if len(os.fsencode(endpoint)) + len("/hub.sock") > SOCKET_PATH_LIMIT:
        raise _unsafe_endpoint(
            f"Endpoint directory path plus /hub.sock exceeds {SOCKET_PATH_LIMIT} bytes: {endpoint}",
            endpoint,
            limit=SOCKET_PATH_LIMIT,
        )
    directory = paths.endpoints_root
    for part in (paths.endpoints_root, paths.endpoints_root / product, endpoint):
        _ = part
        if part.is_symlink():
            raise _unsafe_endpoint(
                f"Endpoint directory path is a symlink: {part}", part
            )
        if not part.exists():
            part.mkdir(mode=0o700, parents=True)
            os.chmod(part, 0o700)
        info = part.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise _unsafe_endpoint(
                f"Endpoint directory path is not a directory: {part}", part
            )
        if info.st_uid != os.geteuid():
            raise _unsafe_endpoint(
                f"Endpoint directory is owned by another user: {part}", part
            )
        if stat.S_IMODE(info.st_mode) & 0o077:
            os.chmod(part, 0o700)
    _ = directory
    return endpoint


_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")


def mount_points(mountinfo: str) -> frozenset[PurePosixPath]:
    """Field 5 of each mountinfo line, with octal escapes decoded."""
    points: set[PurePosixPath] = set()
    for line in mountinfo.splitlines():
        if not line.strip():
            continue
        fields = line.split()
        if len(fields) < 5:
            raise ValueError(f"mountinfo line has fewer than 5 fields: {line!r}")
        decoded = _OCTAL_ESCAPE.sub(
            lambda match: chr(int(match.group(1), 8)), fields[4]
        )
        points.add(PurePosixPath(decoded))
    return frozenset(points)


def check_mounts(
    mountinfo: str,
    *,
    layout_root: Path,
    wrapper: Path,
    hidden: tuple[Path, ...],
) -> None:
    """Judge a started container's mount table (inside the window)."""
    try:
        points = mount_points(mountinfo)
    except ValueError as exc:
        raise _refuse(
            ContractCondition.MOUNTS_UNREADABLE,
            f"Container mount table is unreadable: {exc}",
            layout_root,
        ) from exc
    layout_point = PurePosixPath(os.fspath(layout_root))
    if layout_point not in points:
        raise _refuse(
            ContractCondition.MOUNTS_UNREADABLE,
            "Container mount table has no mount at the layout root",
            layout_root,
        )
    shared_point = PurePosixPath(os.fspath(layout_root / ".shared"))
    wrapper_point = PurePosixPath(os.fspath(wrapper))
    for point in sorted(points, key=str):
        if point == layout_point:
            continue
        if layout_point not in point.parents:
            continue
        for held in (wrapper_point, shared_point):
            if point == held or point in held.parents or held in point.parents:
                raise _refuse(
                    ContractCondition.HELD_COVERED,
                    "A mount covers the held wrapper or the shared directory",
                    str(point),
                )
    for hidden_path in hidden:
        if PurePosixPath(os.fspath(hidden_path)) not in points:
            raise _refuse(
                ContractCondition.HIDING_NOT_APPLIED,
                "A hidden path has no mount in the started container",
                hidden_path,
            )
