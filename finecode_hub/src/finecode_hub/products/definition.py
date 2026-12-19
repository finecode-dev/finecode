"""The product definition file: parsing and digest, no interpretation.

``parse_definition`` reads TOML with ``tomllib`` as data and builds a
``ProductDefinition``. Every refusal is a ``HubRefusal``; an unknown key is
listed, never acted on. ``setup`` and ``templates`` stay data here.
"""

from __future__ import annotations

import enum
import hashlib
import tomllib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Final

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.urls import RemoteUrl, UrlRefused, parse_remote_url

SUPPORTED_FORMAT = 1

ISSUES_LINK: Final = PurePosixPath("issues")
CLAUDE_SETTINGS: Final = PurePosixPath(".claude/settings.json")
CODEX_CONFIG: Final = PurePosixPath(".codex/config.toml")
HUB_HOME_DIRS: Final = (PurePosixPath(".pi"), PurePosixPath(".pi/agent"))
LOGIN_FILES: Final = frozenset(
    {
        PurePosixPath(".claude/.credentials.json"),
        PurePosixPath(".claude.json"),
        PurePosixPath(".codex/auth.json"),
        PurePosixPath(".pi/agent/auth.json"),
    }
)
MAX_TEMPLATE_BYTES: Final = 1024 * 1024


class Capability(enum.StrEnum):
    """A Linux capability the Hub may grant a product container."""

    SYS_PTRACE = "SYS_PTRACE"


ALLOWED_CAPABILITIES: Final = frozenset(Capability)


@dataclass(frozen=True)
class ContainerSettings:
    """The ``container`` table: image, user, capabilities and commands."""

    image: str
    user: str | None
    capabilities: tuple[Capability, ...]
    prepare: tuple[tuple[str, ...], ...]
    start: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class RepositoryDef:
    """One repository of the definition: ``path`` is ``.`` for the primary."""

    path: PurePosixPath
    url: RemoteUrl
    optional: bool


@dataclass(frozen=True)
class ProductDefinition:
    """The parsed ``finecode-product.toml``: data only, nothing interpreted."""

    format: int
    repositories: tuple[RepositoryDef, ...]
    personal_files: tuple[PurePosixPath, ...]
    templates: tuple[PurePosixPath, ...]
    setup: tuple[tuple[str, ...], ...]
    unknown_keys: tuple[str, ...]
    container: ContainerSettings | None = None
    home_files: tuple[PurePosixPath, ...] = ()


def definition_digest(data: bytes) -> str:
    """The SHA-256 hex of the definition file bytes."""
    return hashlib.sha256(data).hexdigest()


def _invalid(key: str, message: str) -> HubRefusal:
    return HubRefusal(ReasonName.DEFINITION_INVALID, message, key=key)


def _check_relative_path(text: object, key: str) -> PurePosixPath:
    """A POSIX relative path with no ``..`` part; the caller names ``key``."""
    if not isinstance(text, str) or text == "":
        raise _invalid(key, f"Definition path is not a relative path: {text!r}")
    path = PurePosixPath(text)
    if path.is_absolute() or ".." in path.parts:
        raise _invalid(key, f"Definition path escapes the product: {text!r}")
    return path


def _invalid_named(key: str, path_text: str, message: str) -> HubRefusal:
    return HubRefusal(ReasonName.DEFINITION_INVALID, message, key=key, path=path_text)


def _is_above(path: PurePosixPath, other: PurePosixPath) -> bool:
    return (
        bool(path.parts)
        and len(path.parts) < len(other.parts)
        and other.parts[: len(path.parts)] == path.parts
    )


def _check_listed_path(text: object, key: str) -> PurePosixPath:
    if not isinstance(text, str) or text == "":
        raise _invalid_named(
            key, str(text), f"Definition path is not a relative path: {text!r}"
        )
    if text.startswith("/") or any(
        part in ("", ".", "..", ".git") for part in text.split("/")
    ):
        raise _invalid_named(
            key, text, f"Definition path is not an allowed relative path: {text!r}"
        )
    path = PurePosixPath(text)
    if path.is_absolute():
        raise _invalid_named(
            key, text, f"Definition path escapes the product: {text!r}"
        )
    return path


def _check_file_list(
    value: object, key: str, repositories: tuple[RepositoryDef, ...], *, home: bool
) -> tuple[PurePosixPath, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise _invalid(key, f"Definition key {key!r} is not a list")
    entries = [_check_listed_path(entry, key) for entry in value]
    seen: set[PurePosixPath] = set()
    for entry in entries:
        if entry in seen:
            raise _invalid_named(
                key,
                entry.as_posix(),
                f"Definition repeats listed path: {entry.as_posix()!r}",
            )
        seen.add(entry)
    for entry in entries:
        for other in entries:
            if other is not entry and _is_above(entry, other):
                raise _invalid_named(
                    key,
                    entry.as_posix(),
                    f"Definition listed path lies above another listed path: {entry.as_posix()!r}",
                )
    for entry in entries:
        text = entry.as_posix()
        if home:
            for settings in (CLAUDE_SETTINGS, CODEX_CONFIG):
                if _is_above(entry, settings) or _is_above(settings, entry):
                    raise _invalid_named(
                        key,
                        text,
                        f"Definition home file conflicts with a settings file: {text!r}",
                    )
            if entry == PurePosixPath(".pi"):
                raise _invalid_named(
                    key,
                    text,
                    f"Definition home file is the Hub-made directory: {text!r}",
                )
            for login in LOGIN_FILES:
                if entry == login:
                    raise _invalid_named(
                        key, text, f"Definition home file is a login file: {text!r}"
                    )
        else:
            for repo in repositories:
                if entry == repo.path or _is_above(entry, repo.path):
                    raise _invalid_named(
                        key,
                        text,
                        f"Definition personal file is at or above a repository path: {text!r}",
                    )
            if (
                entry == ISSUES_LINK
                or _is_above(entry, ISSUES_LINK)
                or _is_above(ISSUES_LINK, entry)
            ):
                raise _invalid_named(
                    key,
                    text,
                    f"Definition personal file conflicts with the issues link: {text!r}",
                )
    return tuple(entries)


def _check_path_list(value: object, key: str) -> tuple[PurePosixPath, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise _invalid(key, f"Definition key {key!r} is not a list")
    return tuple(_check_relative_path(entry, key) for entry in value)


def _check_commands(value: object, key: str) -> tuple[tuple[str, ...], ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise _invalid(key, f"Definition key {key!r} is not a list")
    commands: list[tuple[str, ...]] = []
    for command in value:
        if not isinstance(command, list) or not command:
            raise _invalid(key, f"Definition key {key!r} command is empty")
        for argument in command:
            if not isinstance(argument, str) or argument == "":
                raise _invalid(key, f"Definition key {key!r} argument is empty")
        commands.append(tuple(command))
    return tuple(commands)


def _check_setup(value: object) -> tuple[tuple[str, ...], ...]:
    return _check_commands(value, "setup")


def _check_container(value: object, unknown: list[str]) -> ContainerSettings:
    if value is None:
        raise _invalid("container", "Definition key 'container' is missing")
    if not isinstance(value, dict):
        raise _invalid("container", "Definition key 'container' is not a table")
    unknown.extend(
        f"container.{key}"
        for key in value
        if key not in ("image", "user", "capabilities", "prepare", "start")
    )
    image = value.get("image")
    if not isinstance(image, str) or image == "":
        raise _invalid(
            "container.image", "Definition container image is missing or not a string"
        )
    user = value.get("user")
    if user is not None and (not isinstance(user, str) or user == ""):
        raise _invalid("container.user", "Definition container user is not a string")
    raw_capabilities = value.get("capabilities")
    capabilities: tuple[Capability, ...] = ()
    if raw_capabilities is not None:
        if not isinstance(raw_capabilities, list):
            raise _invalid(
                "container.capabilities",
                "Definition container capabilities is not a list",
            )

        def _capability(entry: object) -> Capability:
            if not isinstance(entry, str) or entry not in ALLOWED_CAPABILITIES:
                raise HubRefusal(
                    ReasonName.DEFINITION_INVALID,
                    f"Definition capability is not allowed: {entry!r}",
                    key="container.capabilities",
                    capability=str(entry),
                )
            return Capability(entry)

        capabilities = tuple(_capability(entry) for entry in raw_capabilities)
    return ContainerSettings(
        image=image,
        user=user,
        capabilities=capabilities,
        prepare=_check_commands(value.get("prepare"), "container.prepare"),
        start=_check_commands(value.get("start"), "container.start"),
    )


def parse_definition(data: bytes) -> ProductDefinition:
    """Parse definition file bytes; refuse anything malformed.

    Every refusal is ``definition-invalid`` naming the key, except an
    unsupported ``format`` (``definition-format-unsupported`` naming both
    versions) and a URL outside the rule (``url-refused`` naming the URL).
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _invalid(
            "finecode-product.toml", f"Definition file is not UTF-8: {exc}"
        ) from exc
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise _invalid(
            "finecode-product.toml", f"Definition file is not valid TOML: {exc}"
        ) from exc
    if not isinstance(document, dict):
        raise _invalid("finecode-product.toml", "Definition file is not a TOML table")

    unknown = [
        key
        for key in document
        if key
        not in (
            "format",
            "repositories",
            "personal_files",
            "home_files",
            "templates",
            "setup",
            "container",
        )
    ]

    format_value: Any = document.get("format")
    if format_value is None or isinstance(format_value, bool):
        raise _invalid("format", "Definition key 'format' is missing or not an integer")
    if not isinstance(format_value, int):
        raise _invalid("format", "Definition key 'format' is not an integer")
    if format_value != SUPPORTED_FORMAT:
        raise HubRefusal(
            ReasonName.DEFINITION_FORMAT_UNSUPPORTED,
            f"Definition format {format_value} is not supported "
            f"(supported: {SUPPORTED_FORMAT})",
            format=format_value,
            supportedFormat=SUPPORTED_FORMAT,
        )

    raw_repositories = document.get("repositories")
    if not isinstance(raw_repositories, list):
        raise _invalid("repositories", "Definition key 'repositories' is not a list")

    repositories: list[RepositoryDef] = []
    for entry in raw_repositories:
        if not isinstance(entry, dict):
            raise _invalid("repositories", "Definition repository is not a table")
        for key in entry:
            if key not in ("path", "url", "optional"):
                path_hint = entry.get("path")
                unknown.append(f"{path_hint}:{key}" if path_hint else str(key))
        raw_path = entry.get("path")
        if not isinstance(raw_path, str):
            raise _invalid("path", "Definition repository has no path")
        path = _check_relative_path(raw_path, "path")
        raw_url = entry.get("url")
        if not isinstance(raw_url, str):
            raise _invalid("url", f"Definition repository {raw_path!r} has no url")
        try:
            url = parse_remote_url(raw_url)
        except UrlRefused as exc:
            raise HubRefusal(
                ReasonName.URL_REFUSED,
                f"Definition url is refused: {exc.url} ({exc.detail})",
                url=exc.url,
            ) from exc
        raw_optional = entry.get("optional", False)
        if not isinstance(raw_optional, bool):
            raise _invalid(
                "optional",
                f"Definition repository {raw_path!r} optional is not a boolean",
            )
        repositories.append(RepositoryDef(path=path, url=url, optional=raw_optional))

    primaries = [repo for repo in repositories if repo.path.as_posix() == "."]
    if not primaries:
        raise _invalid("repositories", "Definition names no primary repository ('.')")
    if len(primaries) > 1:
        raise _invalid(
            "repositories", "Definition names two primary repositories ('.')"
        )
    if primaries[0].optional:
        raise _invalid("optional", "Definition primary repository is marked optional")

    seen: set[str] = set()
    for repo in repositories:
        name = repo.path.as_posix()
        if name in seen:
            raise _invalid("path", f"Definition repeats repository path: {name!r}")
        seen.add(name)

    setup = _check_setup(document.get("setup"))
    personal_files = _check_file_list(
        document.get("personal_files"),
        "personal_files",
        tuple(repositories),
        home=False,
    )
    home_files = _check_file_list(
        document.get("home_files"), "home_files", tuple(repositories), home=True
    )
    templates = _check_path_list(document.get("templates"), "templates")
    container = _check_container(document.get("container"), unknown)
    return ProductDefinition(
        format=SUPPORTED_FORMAT,
        repositories=tuple(repositories),
        personal_files=personal_files,
        templates=templates,
        setup=setup,
        unknown_keys=tuple(unknown),
        container=container,
        home_files=home_files,
    )
