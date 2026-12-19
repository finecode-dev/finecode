"""The Hub's per-product record and its staging-list file layout.

``read_product_data`` returns the parsed record, ``None`` when absent, and
raises ``record-unreadable`` when the file is damaged, not UTF-8, oversize
or of another format. ``staging.py`` builds on the directory helper here.
"""

from __future__ import annotations

import enum
import os
import re
import stat
import typing
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TypedDict

from finecode_jsonrpc import JsonObject, JsonValue

from finecode_hub.api_types import InstallRef
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.objects import ObjectId
from finecode_hub.gitsafe.urls import RemoteUrl, UrlRefused, parse_remote_url
from finecode_hub.paths import HubPaths
from finecode_hub.products.definition import (
    ALLOWED_CAPABILITIES,
    Capability,
    ContainerSettings,
    ProductDefinition,
    RepositoryDef,
)
from finecode_hub.records import (
    RecordLoaded,
    RecordMissing,
    Registry,
    UnreadableCause,
    read_record,
    write_record_atomic,
)

PRODUCT_FORMAT = 1
PRODUCT_RECORD_MAX_BYTES = 1024 * 1024

_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


class StoreStatus(enum.StrEnum):
    """Whether a repository of the definition has a store, and why not."""

    PLACED = "placed"
    EXISTING = "existing"
    MISSING = "missing"


class SourceKind(enum.StrEnum):
    """Where the proposed definition came from."""

    FETCHED = "fetched"
    HOST_FILE = "host-file"


class CredentialRefKind(enum.StrEnum):
    """What a credential reference names; never the secret itself."""

    SSH_KEY = "ssh-key"
    SSH_CONFIG = "ssh-config"
    SSH_AGENT_SOCKET = "ssh-agent-socket"
    CREDENTIAL_HELPER = "credential-helper"


class FetchedSourceJson(TypedDict):
    kind: str
    url: str
    ref: str | None


class HostFileSourceJson(TypedDict):
    kind: str
    path: str
    ref: str | None


SourceJson = FetchedSourceJson | HostFileSourceJson


class RepositoryJson(TypedDict):
    path: str
    url: str
    optional: bool


class ContainerJson(TypedDict):
    image: str
    user: str | None
    capabilities: list[str]
    prepare: list[list[str]]
    start: list[list[str]]


class DefinitionJson(TypedDict):
    format: int
    repositories: list[RepositoryJson]
    personal_files: list[str]
    home_files: typing.NotRequired[list[str]]
    templates: list[str]
    setup: list[list[str]]
    unknownKeys: list[str]
    container: typing.NotRequired[ContainerJson]


class CredentialRefJson(TypedDict):
    kind: str
    prefix: str
    value: str


class StoreRecordJson(TypedDict):
    path: str
    url: str
    optional: bool
    status: str
    reason: str | None
    store: str | None
    tips: dict[str, str] | None


class ProductDataRecord(TypedDict):
    format: int
    product: str
    layoutRoot: str
    source: SourceJson
    commit: str
    definitionDigest: str
    definition: DefinitionJson
    credentials: list[CredentialRefJson]
    templatesHostDir: str | None
    stores: list[StoreRecordJson]
    registeredAt: str
    updatedAt: str


@dataclass(frozen=True)
class Source:
    """The confirmed origin of the definition: a fetch or a host file."""

    kind: SourceKind
    url: str | None
    path: str | None
    ref: str | None


@dataclass(frozen=True)
class CredentialRef:
    """Where a credential is, named by URL prefix; never the secret."""

    kind: CredentialRefKind
    prefix: str
    value: str


@dataclass(frozen=True)
class StoreRecord:
    """One repository's store: placed, confirmed existing, or missing."""

    path: PurePosixPath
    url: RemoteUrl
    optional: bool
    status: StoreStatus
    reason: str | None
    store: Path | None
    tips: dict[bytes, ObjectId] | None


@dataclass(frozen=True)
class ProductData:
    """The parsed product record: the Hub's memory of a registration."""

    format: int
    product: str
    layout_root: Path
    source: Source
    commit: str
    definition_digest: str
    definition: ProductDefinition
    credentials: tuple[CredentialRef, ...]
    templates_host_dir: str | None
    stores: tuple[StoreRecord, ...]
    registered_at: str
    updated_at: str


def check_product_name(product: str) -> None:
    """Refuse a product name that cannot be a record file stem."""
    if _NAME_PATTERN.match(product) is None:
        raise HubRefusal(
            ReasonName.INVALID_REQUEST,
            f"Invalid product name: {product!r}",
            product=product,
        )


def install_wire(registry: Registry, install_id: str) -> InstallRef:
    """The install reference naming an install for a refusal."""
    record = registry.installs.get(install_id)
    if record is not None:
        return {
            "id": install_id,
            "prefix": record.prefix,
            "command": record.command,
            "socket": record.socket,
        }
    return {"id": install_id, "prefix": None, "command": None, "socket": None}


def ensure_owned_dir(directory: Path) -> None:
    """Create a state subdirectory with mode 0700, checking what exists.

    A symlink, a non-directory, a foreign owner or a group- or
    world-accessible mode is refused; a directory the Hub creates gets
    mode 0700 regardless of the umask.
    """
    if os.path.islink(directory):
        raise HubRefusal(
            ReasonName.STAGING_CONFLICT,
            f"Staging path is a symlink: {directory}",
            path=str(directory),
        )
    created = False
    if not directory.exists():
        directory.mkdir(mode=0o700, parents=True)
        created = True
    entry = directory.stat()
    if not stat.S_ISDIR(entry.st_mode):
        raise HubRefusal(
            ReasonName.STAGING_CONFLICT,
            f"Staging path is not a directory: {directory}",
            path=str(directory),
        )
    if entry.st_uid != os.geteuid():
        raise HubRefusal(
            ReasonName.STAGING_CONFLICT,
            f"Staging path is not owned by the current user: {directory}",
            path=str(directory),
        )
    if stat.S_IMODE(entry.st_mode) & 0o077:
        if created:
            os.chmod(directory, 0o700)
        else:
            raise HubRefusal(
                ReasonName.STAGING_CONFLICT,
                f"Staging path is group- or world-accessible: {directory}",
                path=str(directory),
            )
    elif created:
        os.chmod(directory, 0o700)


def product_path(paths: HubPaths, product: str) -> Path:
    """The record file of one product; the name cannot escape the directory."""
    check_product_name(product)
    return paths.products_dir / f"{product}.json"


def _unreadable(
    path: Path, cause: UnreadableCause, record_format: JsonValue
) -> HubRefusal:
    return HubRefusal(
        ReasonName.RECORD_UNREADABLE,
        f"Product record is unreadable: {path} ({cause.value})",
        path=str(path),
        cause=cause.value,
        format=record_format,
    )


class _Damaged(Exception):
    """A structurally invalid record value; reported as damaged."""


def _require_str(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise _Damaged(f"{what} is not a string")
    return value


def _require_hex(value: object, length: int, what: str) -> str:
    text = _require_str(value, what)
    if len(text) != length or any(char not in "0123456789abcdef" for char in text):
        raise _Damaged(f"{what} is not {length} hex digits")
    return text


def _require_path(value: object, what: str) -> PurePosixPath:
    text = _require_str(value, what)
    path = PurePosixPath(text)
    if text == "" or path.is_absolute() or ".." in path.parts:
        raise _Damaged(f"{what} escapes the product")
    return path


def _source_from_json(raw: object) -> Source:
    if not isinstance(raw, dict):
        raise _Damaged("source is not a table")
    kind = raw.get("kind")
    ref = raw.get("ref")
    if ref is not None and not isinstance(ref, str):
        raise _Damaged("source ref is not a string")
    if kind == SourceKind.FETCHED.value:
        url = _require_str(raw.get("url"), "source url")
        try:
            _ = parse_remote_url(url)
        except UrlRefused as exc:
            raise _Damaged(f"source url is refused: {exc}") from exc
        return Source(kind=SourceKind.FETCHED, url=url, path=None, ref=ref)
    if kind == SourceKind.HOST_FILE.value:
        return Source(
            kind=SourceKind.HOST_FILE,
            url=None,
            path=_require_str(raw.get("path"), "source path"),
            ref=ref,
        )
    raise _Damaged("source kind is unknown")


def _definition_from_json(raw: object) -> ProductDefinition:
    if not isinstance(raw, dict):
        raise _Damaged("definition is not a table")
    if raw.get("format") != PRODUCT_FORMAT:
        raise _Damaged("definition format is not 1")
    repositories: list[RepositoryDef] = []
    entries = raw.get("repositories")
    if not isinstance(entries, list):
        raise _Damaged("definition repositories is not a list")
    for item in entries:
        if not isinstance(item, dict):
            raise _Damaged("definition repository is not a table")
        path = _require_path(item.get("path"), "definition repository path")
        url_text = _require_str(item.get("url"), "definition repository url")
        try:
            url = parse_remote_url(url_text)
        except UrlRefused as exc:
            raise _Damaged(f"definition url is refused: {exc}") from exc
        optional = item.get("optional", False)
        if not isinstance(optional, bool):
            raise _Damaged("definition repository optional is not a boolean")
        repositories.append(RepositoryDef(path=path, url=url, optional=optional))
    primaries = [repo for repo in repositories if repo.path.as_posix() == "."]
    if len(primaries) != 1:
        raise _Damaged("definition has no single primary repository")
    if primaries[0].optional:
        raise _Damaged("definition primary repository is optional")
    seen: set[str] = set()
    for repo in repositories:
        name = repo.path.as_posix()
        if name in seen:
            raise _Damaged("definition repeats a repository path")
        seen.add(name)
    unknown = raw.get("unknownKeys", [])
    if not isinstance(unknown, list) or any(
        not isinstance(key, str) for key in unknown
    ):
        raise _Damaged("definition unknownKeys is not a list of strings")
    personal = raw.get("personal_files", [])
    home = raw.get("home_files", [])
    templates = raw.get("templates", [])
    if (
        not isinstance(personal, list)
        or not isinstance(home, list)
        or not isinstance(templates, list)
    ):
        raise _Damaged("definition file lists are not lists")
    setup = raw.get("setup", [])
    if not isinstance(setup, list):
        raise _Damaged("definition setup is not a list")
    for command in setup:
        if (
            not isinstance(command, list)
            or not command
            or any(not isinstance(part, str) or part == "" for part in command)
        ):
            raise _Damaged("definition setup command is empty")
    container = (
        _container_from_json(raw.get("container")) if "container" in raw else None
    )
    return ProductDefinition(
        format=PRODUCT_FORMAT,
        repositories=tuple(repositories),
        personal_files=tuple(
            _require_path(entry, "personal file") for entry in personal
        ),
        home_files=tuple(_require_path(entry, "home file") for entry in home),
        templates=tuple(_require_path(entry, "template") for entry in templates),
        setup=tuple(tuple(command) for command in setup),
        unknown_keys=tuple(unknown),
        container=container,
    )


def _command_list_from_json(value: object, what: str) -> tuple[tuple[str, ...], ...]:
    if not isinstance(value, list):
        raise _Damaged(f"{what} is not a list")
    commands: list[tuple[str, ...]] = []
    for command in value:
        if (
            not isinstance(command, list)
            or not command
            or any(not isinstance(part, str) or part == "" for part in command)
        ):
            raise _Damaged(f"{what} command is empty")
        commands.append(tuple(command))
    return tuple(commands)


def _container_from_json(raw: object) -> ContainerSettings | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _Damaged("definition container is not a table")
    image = raw.get("image")
    if not isinstance(image, str) or image == "":
        raise _Damaged("definition container image is not a string")
    user = raw.get("user")
    if user is not None and not isinstance(user, str):
        raise _Damaged("definition container user is not a string")
    raw_caps = raw.get("capabilities", [])
    if not isinstance(raw_caps, list):
        raise _Damaged("definition container capabilities is not a list")
    caps: list[Capability] = []
    for entry in raw_caps:
        if not isinstance(entry, str) or entry not in ALLOWED_CAPABILITIES:
            raise _Damaged("definition container capability is not allowed")
        caps.append(Capability(entry))
    return ContainerSettings(
        image=image,
        user=user,
        capabilities=tuple(caps),
        prepare=_command_list_from_json(
            raw.get("prepare", []), "definition container prepare"
        ),
        start=_command_list_from_json(
            raw.get("start", []), "definition container start"
        ),
    )


def container_to_json(container: ContainerSettings) -> ContainerJson:
    return {
        "image": container.image,
        "user": container.user,
        "capabilities": [cap.value for cap in container.capabilities],
        "prepare": [list(command) for command in container.prepare],
        "start": [list(command) for command in container.start],
    }


def _credential_from_json(raw: object) -> CredentialRef:
    if not isinstance(raw, dict):
        raise _Damaged("credential is not a table")
    try:
        kind = CredentialRefKind(raw.get("kind"))
    except ValueError as exc:
        raise _Damaged("credential kind is unknown") from exc
    return CredentialRef(
        kind=kind,
        prefix=_require_str(raw.get("prefix"), "credential prefix"),
        value=_require_str(raw.get("value"), "credential value"),
    )


def _tips_from_json(raw: object) -> dict[bytes, ObjectId] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _Damaged("store tips is not a table")
    tips: dict[bytes, ObjectId] = {}
    for name, digest in raw.items():
        if not isinstance(name, str) or not isinstance(digest, str):
            raise _Damaged("store tip is not a name and hex digest")
        try:
            encoded = name.encode("latin-1")
            raw_id = bytes.fromhex(digest)
        except (UnicodeEncodeError, ValueError) as exc:
            raise _Damaged("store tip is not latin-1 and hex") from exc
        if len(raw_id) != 20:
            raise _Damaged("store tip is not 20 bytes")
        tips[encoded] = ObjectId(raw_id)
    return tips


def _store_from_json(raw: object) -> StoreRecord:
    if not isinstance(raw, dict):
        raise _Damaged("store is not a table")
    url_text = _require_str(raw.get("url"), "store url")
    try:
        url = parse_remote_url(url_text)
    except UrlRefused as exc:
        raise _Damaged(f"store url is refused: {exc}") from exc
    optional = raw.get("optional", False)
    if not isinstance(optional, bool):
        raise _Damaged("store optional is not a boolean")
    try:
        status = StoreStatus(raw.get("status"))
    except ValueError as exc:
        raise _Damaged("store status is unknown") from exc
    reason = raw.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise _Damaged("store reason is not a string")
    store = raw.get("store")
    if store is not None:
        if not isinstance(store, str):
            raise _Damaged("store path is not a string")
        if not os.path.isabs(store):
            raise _Damaged("store path is not absolute")
    return StoreRecord(
        path=_require_path(raw.get("path"), "store path"),
        url=url,
        optional=optional,
        status=status,
        reason=reason,
        store=Path(store) if store is not None else None,
        tips=_tips_from_json(raw.get("tips")),
    )


def _source_to_json(source: Source) -> SourceJson:
    if source.kind == SourceKind.FETCHED:
        assert source.url is not None
        return {"kind": "fetched", "url": source.url, "ref": source.ref}
    assert source.path is not None
    return {"kind": "host-file", "path": source.path, "ref": source.ref}


def _definition_to_json_record(definition: ProductDefinition) -> DefinitionJson:
    result: DefinitionJson = {
        "format": PRODUCT_FORMAT,
        "repositories": [
            {
                "path": repo.path.as_posix(),
                "url": repo.url.text,
                "optional": repo.optional,
            }
            for repo in definition.repositories
        ],
        "personal_files": [entry.as_posix() for entry in definition.personal_files],
        "home_files": [entry.as_posix() for entry in definition.home_files],
        "templates": [entry.as_posix() for entry in definition.templates],
        "setup": [list(command) for command in definition.setup],
        "unknownKeys": list(definition.unknown_keys),
    }
    if definition.container is not None:
        result["container"] = container_to_json(definition.container)
    return result


def product_data_to_json(data: ProductData) -> ProductDataRecord:
    """The JSON form of a product record, key by key."""
    return {
        "format": PRODUCT_FORMAT,
        "product": data.product,
        "layoutRoot": os.fspath(data.layout_root),
        "source": _source_to_json(data.source),
        "commit": data.commit,
        "definitionDigest": data.definition_digest,
        "definition": _definition_to_json_record(data.definition),
        "credentials": [
            {"kind": ref.kind.value, "prefix": ref.prefix, "value": ref.value}
            for ref in data.credentials
        ],
        "templatesHostDir": data.templates_host_dir,
        "stores": [
            {
                "path": entry.path.as_posix(),
                "url": entry.url.text,
                "optional": entry.optional,
                "status": entry.status.value,
                "reason": entry.reason,
                "store": os.fspath(entry.store) if entry.store is not None else None,
                "tips": (
                    {
                        name.decode("latin-1"): bytes(oid).hex()
                        for name, oid in entry.tips.items()
                    }
                    if entry.tips is not None
                    else None
                ),
            }
            for entry in data.stores
        ],
        "registeredAt": data.registered_at,
        "updatedAt": data.updated_at,
    }


def product_data_from_json(path: Path, record: JsonObject) -> ProductData:
    """Parse a loaded record; anything malformed is damaged."""
    try:
        product = _require_str(record.get("product"), "product")
        layout_root = _require_str(record.get("layoutRoot"), "layoutRoot")
        commit = _require_hex(record.get("commit"), 40, "commit")
        digest = _require_hex(record.get("definitionDigest"), 64, "definitionDigest")
        credentials = record.get("credentials")
        if not isinstance(credentials, list):
            raise _Damaged("credentials is not a list")
        templates_host_dir = record.get("templatesHostDir")
        if templates_host_dir is not None and not isinstance(templates_host_dir, str):
            raise _Damaged("templatesHostDir is not a string")
        stores = record.get("stores")
        if not isinstance(stores, list):
            raise _Damaged("stores is not a list")
        return ProductData(
            format=PRODUCT_FORMAT,
            product=product,
            layout_root=Path(layout_root),
            source=_source_from_json(record.get("source")),
            commit=commit,
            definition_digest=digest,
            definition=_definition_from_json(record.get("definition")),
            credentials=tuple(_credential_from_json(entry) for entry in credentials),
            templates_host_dir=templates_host_dir,
            stores=tuple(_store_from_json(entry) for entry in stores),
            registered_at=_require_str(record.get("registeredAt"), "registeredAt"),
            updated_at=_require_str(record.get("updatedAt"), "updatedAt"),
        )
    except _Damaged as exc:
        raise _unreadable(path, UnreadableCause.DAMAGED, record.get("format")) from exc


def read_product_data(paths: HubPaths, product: str) -> ProductData | None:
    """Read one product record; ``None`` when it was never registered."""
    check_product_name(product)
    path = product_path(paths, product)
    match read_record(path, max_bytes=PRODUCT_RECORD_MAX_BYTES):
        case RecordMissing():
            return None
        case RecordLoaded(data=record):
            version = record.get("format")
            if version != PRODUCT_FORMAT:
                raise _unreadable(path, UnreadableCause.UNKNOWN_FORMAT, version)
            return product_data_from_json(path, record)
        case loaded:
            raise _unreadable(path, loaded.cause, loaded.format)


def write_product_data(paths: HubPaths, product: str, data: ProductData) -> None:
    """Replace one product record atomically."""
    check_product_name(product)
    if data.product != product:
        raise HubRefusal(
            ReasonName.INVALID_REQUEST,
            f"Product record names {data.product!r}, not {product!r}",
            product=product,
        )
    ensure_owned_dir(paths.products_dir)
    write_record_atomic(
        product_path(paths, product),
        typing.cast(JsonObject, product_data_to_json(data)),
    )


def delete_product_data(paths: HubPaths, product: str) -> None:
    """Delete one product record; a missing record is not an error."""
    check_product_name(product)
    path = product_path(paths, product)
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except IsADirectoryError as exc:
        raise _unreadable(path, UnreadableCause.NOT_REGULAR_FILE, None) from exc
