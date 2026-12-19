"""Request and result shapes of the product operations, and their parsers.

Wire keys are camelCase, written explicitly. The JSON form of the product
record lives in ``records.py``; this module holds the operation boundary
and the parsed values that cross it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import NotRequired, TypedDict

from finecode_jsonrpc import JsonObject, JsonValue

from finecode_hub.api_types import Reported
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.urls import UrlRefused, parse_remote_url
from finecode_hub.products.credential_refs import parse_refs, refs_to_json
from finecode_hub.products.definition import ProductDefinition
from finecode_hub.products.layout import ExistingStore
from finecode_hub.products.records import (
    CredentialRef,
    CredentialRefJson,
    DefinitionJson,
    Source,
    SourceJson,
    SourceKind,
    check_product_name,
    container_to_json,
)


class ProposeRegistrationParams(TypedDict):
    source: SourceJson
    layoutRoot: str
    credentials: NotRequired[list[CredentialRefJson]]


class ExistingStoreJson(TypedDict):
    repository: str
    path: Reported
    state: str
    ownedByProduct: str | None


class ProposalJson(TypedDict):
    source: SourceJson
    commit: str
    definition: DefinitionJson
    definitionDigest: str
    unknownKeys: list[str]
    credentials: list[CredentialRefJson]
    existingStores: list[ExistingStoreJson]
    layoutRootExists: bool


class ConfirmedRegistrationJson(TypedDict):
    # Omitted when re-confirming: the server uses the recorded root.
    layoutRoot: NotRequired[str]
    source: SourceJson
    commit: str
    definitionDigest: str
    credentials: list[CredentialRefJson]
    templatesHostDir: str | None
    existingStores: list[str]


class RegistrationResultJson(TypedDict):
    layoutRoot: str
    commit: str
    stores: list[StoreResultJson]


class StoreResultJson(TypedDict):
    repository: str
    status: str
    reason: str | None


class ProposeLayoutParams(TypedDict):
    layoutRoot: str
    product: str


class LayoutProposalJson(TypedDict):
    wrappersWithoutRecord: list[Reported]
    completeness: Reported | None
    ownership: Reported | None


class SetCredentialsParams(TypedDict):
    credentials: list[CredentialRefJson]


class RecordRangeParams(TypedDict):
    supportedHubVersions: str


class UnregisterResultJson(TypedDict):
    removed: list[str]


@dataclass(frozen=True)
class Proposal:
    """A registration proposal: shown, never recorded."""

    source: Source
    commit: str
    definition: ProductDefinition
    definition_digest: str
    unknown_keys: tuple[str, ...]
    credentials: tuple[CredentialRef, ...]
    existing_stores: tuple[ExistingStore, ...]
    layout_root_exists: bool


@dataclass(frozen=True)
class LayoutProposal:
    """Wrappers without a record, with today's records shown beside."""

    wrappers: tuple[str, ...]
    completeness: Reported | None
    ownership: Reported | None


@dataclass(frozen=True)
class ConfirmedRegistration:
    """The user's confirmation of a shown proposal."""

    layout_root: str
    source: Source
    commit: str
    definition_digest: str
    credentials: tuple[CredentialRef, ...]
    templates_host_dir: str | None
    existing_stores: tuple[PurePosixPath, ...]


def _invalid_request(key: str, message: str) -> HubRefusal:
    return HubRefusal(ReasonName.INVALID_REQUEST, message, key=key)


def _require_str(value: object, key: str, what: str) -> str:
    if not isinstance(value, str):
        raise _invalid_request(key, f"{what} is not a string")
    return value


def _require_hex(value: object, length: int, key: str, what: str) -> str:
    text = _require_str(value, key, what)
    if len(text) != length or any(char not in "0123456789abcdef" for char in text):
        raise _invalid_request(key, f"{what} is not {length} hex digits")
    return text


def parse_source(raw: object) -> Source:
    """Parse a proposal source; the URL rule refuses before any process."""
    if not isinstance(raw, dict):
        raise _invalid_request("source", "Source is not a table")
    kind = raw.get("kind")
    ref = raw.get("ref")
    if ref is not None and not isinstance(ref, str):
        raise _invalid_request("ref", "Source ref is not a string")
    if kind == "fetched":
        url = _require_str(raw.get("url"), "url", "Source url")
        try:
            _ = parse_remote_url(url)
        except UrlRefused as exc:
            raise HubRefusal(
                ReasonName.URL_REFUSED,
                f"Source url is refused: {exc.url} ({exc.detail})",
                url=exc.url,
            ) from exc
        return Source(kind=SourceKind.FETCHED, url=url, path=None, ref=ref)
    if kind == "host-file":
        return Source(
            kind=SourceKind.HOST_FILE,
            url=None,
            path=_require_str(raw.get("path"), "path", "Source path"),
            ref=ref,
        )
    raise _invalid_request("kind", f"Source kind is unknown: {kind!r}")


def parse_propose_registration(
    params: JsonObject,
) -> tuple[Source, str, tuple[CredentialRef, ...]]:
    """Parse proposal params: source, layout root and credential references."""
    if not isinstance(params, dict):
        raise _invalid_request("source", "Proposal params are not a table")
    source = parse_source(params.get("source"))
    layout_root = _require_str(params.get("layoutRoot"), "layoutRoot", "Layout root")
    raw_credentials = params.get("credentials", ())
    if raw_credentials is None:
        raw_credentials = ()
    return source, layout_root, parse_refs(raw_credentials)


def parse_propose_layout(params: JsonObject) -> tuple[str, str]:
    """Parse layout-proposal params: layout root and product name."""
    if not isinstance(params, dict):
        raise _invalid_request("layoutRoot", "Layout params are not a table")
    layout_root = _require_str(params.get("layoutRoot"), "layoutRoot", "Layout root")
    product = _require_str(params.get("product"), "product", "Product")
    check_product_name(product)
    return layout_root, product


def parse_confirmed_registration(
    params: JsonObject, *, layout_root: str | None = None
) -> ConfirmedRegistration:
    """Parse the user's confirmation of a shown proposal.

    The layout root comes from the params, or from the recorded product
    when the params carry none.
    """
    if not isinstance(params, dict):
        raise _invalid_request("layoutRoot", "Confirmation is not a table")
    raw_root = params.get("layoutRoot", layout_root)
    if not isinstance(raw_root, str) or raw_root == "":
        raise _invalid_request("layoutRoot", "Confirmation names no layout root")
    source = parse_source(params.get("source"))
    commit = _require_hex(params.get("commit"), 40, "commit", "Confirmation commit")
    digest = _require_hex(
        params.get("definitionDigest"), 64, "definitionDigest", "Confirmation digest"
    )
    raw_credentials = params.get("credentials", ())
    if raw_credentials is None:
        raw_credentials = ()
    credentials = parse_refs(raw_credentials)
    templates_host_dir = params.get("templatesHostDir")
    if templates_host_dir is not None and not isinstance(templates_host_dir, str):
        raise _invalid_request(
            "templatesHostDir", "Templates host directory is not a string"
        )
    raw_existing: JsonValue = params.get("existingStores", [])
    if raw_existing is None:
        raw_existing = []
    if not isinstance(raw_existing, (list, tuple)):
        raise _invalid_request("existingStores", "Confirmed stores are not strings")
    existing: list[PurePosixPath] = []
    for raw_entry in raw_existing:
        if not isinstance(raw_entry, str):
            raise _invalid_request("existingStores", "Confirmed stores are not strings")
        path = PurePosixPath(raw_entry)
        if raw_entry == "" or path.is_absolute() or ".." in path.parts:
            raise _invalid_request(
                "existingStores", f"Confirmed store escapes the product: {raw_entry!r}"
            )
        existing.append(path)
    return ConfirmedRegistration(
        layout_root=raw_root,
        source=source,
        commit=commit,
        definition_digest=digest,
        credentials=credentials,
        templates_host_dir=templates_host_dir,
        existing_stores=tuple(existing),
    )


def parse_set_credentials(params: JsonObject) -> tuple[CredentialRef, ...]:
    """Parse a credential-edit request."""
    if not isinstance(params, dict):
        raise _invalid_request("credentials", "Credential params are not a table")
    raw = params.get("credentials")
    if not isinstance(raw, list):
        raise _invalid_request("credentials", "Credentials are not a list")
    return parse_refs(raw)


def parse_record_range(params: JsonObject) -> str:
    """Parse a supported-range request; the range itself is data here."""
    if not isinstance(params, dict):
        raise _invalid_request("supportedHubVersions", "Range params are not a table")
    return _require_str(
        params.get("supportedHubVersions"),
        "supportedHubVersions",
        "Supported Hub versions",
    )


def _definition_to_json(definition: ProductDefinition) -> DefinitionJson:
    result: DefinitionJson = {
        "format": 1,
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


def source_to_json(source: Source) -> SourceJson:
    """The JSON form of a proposal source, for the client boundary."""
    if source.kind == SourceKind.FETCHED:
        assert source.url is not None
        return {"kind": "fetched", "url": source.url, "ref": source.ref}
    assert source.path is not None
    return {"kind": "host-file", "path": source.path, "ref": source.ref}


def confirmed_registration_to_json(
    confirmed: ConfirmedRegistration, *, include_layout_root: bool = True
) -> ConfirmedRegistrationJson:
    """The JSON form of a confirmation; without the root for re-confirming."""
    document: ConfirmedRegistrationJson = {
        "source": source_to_json(confirmed.source),
        "commit": confirmed.commit,
        "definitionDigest": confirmed.definition_digest,
        "credentials": refs_to_json(confirmed.credentials),
        "templatesHostDir": confirmed.templates_host_dir,
        "existingStores": [entry.as_posix() for entry in confirmed.existing_stores],
    }
    if include_layout_root:
        document["layoutRoot"] = confirmed.layout_root
    return document


def proposal_to_json(proposal: Proposal) -> ProposalJson:
    """The JSON form of a proposal."""
    return {
        "source": source_to_json(proposal.source),
        "commit": proposal.commit,
        "definition": _definition_to_json(proposal.definition),
        "definitionDigest": proposal.definition_digest,
        "unknownKeys": list(proposal.unknown_keys),
        "credentials": refs_to_json(proposal.credentials),
        "existingStores": [
            {
                "repository": entry.repository.as_posix(),
                "path": {"reported": True, "value": str(entry.path)},
                "state": entry.state,
                "ownedByProduct": entry.owned_by_product,
            }
            for entry in proposal.existing_stores
        ],
        "layoutRootExists": proposal.layout_root_exists,
    }


def layout_proposal_to_json(proposal: LayoutProposal) -> LayoutProposalJson:
    """The JSON form of a layout proposal."""
    return {
        "wrappersWithoutRecord": [
            {"reported": True, "value": name} for name in proposal.wrappers
        ],
        "completeness": proposal.completeness,
        "ownership": proposal.ownership,
    }


def registration_result_to_json(
    layout_root: str,
    commit: str,
    stores: list[StoreResultJson],
) -> RegistrationResultJson:
    """The JSON form of a registration outcome."""
    return {"layoutRoot": layout_root, "commit": commit, "stores": stores}


def unregister_result_to_json(removed: list[str]) -> UnregisterResultJson:
    """The JSON form of an unregistration outcome."""
    return {"removed": removed}
