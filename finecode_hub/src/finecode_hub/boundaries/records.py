"""The workspace record and the lifecycle check (Task 4.8)."""

from __future__ import annotations

import enum
import os
import stat
import typing
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, TypedDict

from finecode_jsonrpc import JsonValue

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.paths import HubPaths
from finecode_hub.products.records import ensure_owned_dir
from finecode_hub.records import (
    RecordLoaded,
    RecordMissing,
    UnreadableCause,
    read_record,
    write_record_atomic,
)

from . import targets

WORKSPACE_FORMAT: Final = 1


class WorkspacePhase(enum.StrEnum):
    """The phase of a workspace record."""

    COMPLETE = "complete"
    REMOVED = "removed"


class PrepareState(enum.StrEnum):
    """Whether a container has run its prepare commands."""

    PENDING = "pending"
    COMPLETED = "completed"


@dataclass(frozen=True)
class ContainerRecord:
    """The container a workspace record binds to its definition."""

    project: str
    container_id: str | None
    definition_digest: str
    hidden: tuple[Path, ...]
    image: str
    image_id: str | None
    repo_digest: str | None
    prepare: PrepareState
    product_definition_digest: str
    created_at: str
    prepared_at: str | None


@dataclass(frozen=True)
class WorkspaceRecord:
    """One workspace's Hub record in the state directory."""

    format: int
    product: str
    workspace: str
    wrapper: Path
    phase: WorkspacePhase
    container: ContainerRecord | None
    extra: Mapping[str, JsonValue]


class ContainerRecordJson(TypedDict):
    project: str
    containerId: str | None
    definitionDigest: str
    hidden: list[str]
    image: str
    imageId: str | None
    repoDigest: str | None
    prepare: str
    productDefinitionDigest: str
    createdAt: str
    preparedAt: str | None


class WorkspaceRecordJson(TypedDict):
    format: int
    product: str
    workspace: str
    wrapper: str
    phase: str
    container: ContainerRecordJson | None


def workspace_record_path(paths: HubPaths, product: str, workspace: str) -> Path:
    return paths.workspaces_dir / product / f"{workspace}.json"


class _Damaged(Exception):
    """A structurally invalid workspace record value."""


def _unreadable(path: Path, cause: object, record_format: JsonValue) -> HubRefusal:
    return HubRefusal(
        ReasonName.RECORD_UNREADABLE,
        f"Workspace record is unreadable: {path}",
        path=str(path),
        cause=str(cause),
        format=record_format,
    )


def _require_str(value: object) -> str:
    if not isinstance(value, str):
        raise _Damaged("not a string")
    return value


def _container_from_json(raw: object) -> ContainerRecord:
    if not isinstance(raw, dict):
        raise _Damaged("container is not a table")
    prepare_raw = raw.get("prepare")
    try:
        prepare = PrepareState(str(prepare_raw))
    except ValueError as exc:
        raise _Damaged("prepare is unknown") from exc
    hidden_raw = raw.get("hidden")
    if not isinstance(hidden_raw, list) or any(
        not isinstance(item, str) for item in hidden_raw
    ):
        raise _Damaged("hidden is not a list of strings")
    container_id = raw.get("containerId")
    image_id = raw.get("imageId")
    repo_digest = raw.get("repoDigest")
    prepared_at = raw.get("preparedAt")
    for value in (container_id, image_id, repo_digest, prepared_at):
        if value is not None and not isinstance(value, str):
            raise _Damaged("container optional field is not a string")
    return ContainerRecord(
        project=_require_str(raw.get("project")),
        container_id=container_id,
        definition_digest=_require_str(raw.get("definitionDigest")),
        hidden=tuple(Path(item) for item in hidden_raw),
        image=_require_str(raw.get("image")),
        image_id=image_id,
        repo_digest=repo_digest,
        prepare=prepare,
        product_definition_digest=_require_str(raw.get("productDefinitionDigest")),
        created_at=_require_str(raw.get("createdAt")),
        prepared_at=prepared_at,
    )


def _container_to_json(container: ContainerRecord) -> ContainerRecordJson:
    return {
        "project": container.project,
        "containerId": container.container_id,
        "definitionDigest": container.definition_digest,
        "hidden": [os.fspath(path) for path in container.hidden],
        "image": container.image,
        "imageId": container.image_id,
        "repoDigest": container.repo_digest,
        "prepare": container.prepare.value,
        "productDefinitionDigest": container.product_definition_digest,
        "createdAt": container.created_at,
        "preparedAt": container.prepared_at,
    }


def read_workspace_record(
    paths: HubPaths, product: str, workspace: str
) -> WorkspaceRecord | None:
    """Read one workspace record; ``None`` when absent."""
    path = workspace_record_path(paths, product, workspace)
    match read_record(path):
        case RecordMissing():
            return None
        case RecordLoaded(data=record):
            try:
                fmt = record.get("format")
                if fmt != WORKSPACE_FORMAT:
                    raise _unreadable(path, UnreadableCause.UNKNOWN_FORMAT, fmt)
                if (
                    record.get("product") != product
                    or record.get("workspace") != workspace
                ):
                    raise _Damaged("record names another workspace")
                phase_raw = record.get("phase")
                try:
                    phase = WorkspacePhase(str(phase_raw))
                except ValueError:
                    raise _unreadable(
                        path, UnreadableCause.DAMAGED, phase_raw
                    ) from None
                container_raw = record.get("container")
                container = (
                    None
                    if container_raw is None
                    else _container_from_json(container_raw)
                )
                extra = {
                    key: value
                    for key, value in record.items()
                    if key
                    not in (
                        "format",
                        "product",
                        "workspace",
                        "wrapper",
                        "phase",
                        "container",
                    )
                }
                return WorkspaceRecord(
                    format=WORKSPACE_FORMAT,
                    product=product,
                    workspace=workspace,
                    wrapper=Path(_require_str(record.get("wrapper"))),
                    phase=phase,
                    container=container,
                    extra=extra,
                )
            except _Damaged as exc:
                raise _unreadable(
                    path, UnreadableCause.DAMAGED, record.get("format")
                ) from exc
        case unreadable:
            raise _unreadable(path, unreadable.cause, unreadable.format)


def write_workspace_record(paths: HubPaths, record: WorkspaceRecord) -> None:
    """Replace one workspace record atomically, keeping unknown keys."""
    ensure_owned_dir(paths.workspaces_dir / record.product)
    payload: dict[str, JsonValue] = {
        "format": WORKSPACE_FORMAT,
        "product": record.product,
        "workspace": record.workspace,
        "wrapper": os.fspath(record.wrapper),
        "phase": record.phase.value,
        "container": (
            typing.cast(JsonValue, _container_to_json(record.container))
            if record.container is not None
            else None
        ),
    }
    for key, value in record.extra.items():
        _ = payload.setdefault(key, value)
    write_record_atomic(
        workspace_record_path(paths, record.product, record.workspace), payload
    )


def list_workspace_records(
    paths: HubPaths,
) -> tuple[WorkspaceRecord | HubRefusal, ...]:
    """Every readable workspace record, or its refusal, sorted by path."""
    results: list[WorkspaceRecord | HubRefusal] = []
    if not paths.workspaces_dir.is_dir():
        return ()
    for product_dir in sorted(p for p in paths.workspaces_dir.iterdir() if p.is_dir()):
        for record_file in sorted(product_dir.glob("*.json")):
            workspace = record_file.stem
            try:
                record = read_workspace_record(paths, product_dir.name, workspace)
            except HubRefusal as refusal:
                results.append(refusal)
                continue
            if record is not None:
                results.append(record)
    return tuple(results)


def _is_real_dir(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode)


def check_lifecycle(
    paths: HubPaths, product: str, workspace: str, layout_root: Path
) -> WorkspaceRecord:
    """Refuse before any change when the workspace is not live (S1/S2/S13-15)."""
    record = read_workspace_record(paths, product, workspace)
    listed = targets.listed_empty_paths(paths)
    wrapper = layout_root / product / workspace
    is_made = wrapper in listed
    if record is None:
        if not is_made and os.path.lexists(wrapper):
            raise HubRefusal(
                ReasonName.WORKSPACE_NOT_REGISTERED,
                f"Workspace wrapper has no record: {wrapper}",
                path=str(wrapper),
                product=product,
                workspace=workspace,
            )
        raise HubRefusal(
            ReasonName.UNKNOWN_WORKSPACE,
            f"Unknown workspace {workspace} of product {product}",
            path=str(wrapper),
            product=product,
            workspace=workspace,
        )
    if record.phase is WorkspacePhase.REMOVED:
        raise HubRefusal(
            ReasonName.WORKSPACE_REMOVED,
            f"Workspace {workspace} of product {product} was removed",
            path=str(wrapper),
            product=product,
            workspace=workspace,
        )
    if is_made or not _is_real_dir(wrapper):
        raise HubRefusal(
            ReasonName.WRAPPER_MISSING,
            f"Workspace wrapper is missing: {wrapper}",
            path=str(wrapper),
            product=product,
            workspace=workspace,
        )
    return record
