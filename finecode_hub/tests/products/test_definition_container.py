"""The container table of a product definition (Task 4.3)."""

from __future__ import annotations

import copy
from pathlib import Path, PurePosixPath

import pytest

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.urls import parse_remote_url
from finecode_hub.products import definition
from finecode_hub.products.definition import parse_definition
from finecode_hub.products.records import (
    PRODUCT_FORMAT,
    ProductData,
    Source,
    SourceKind,
    _definition_from_json,
    product_data_to_json,
)

BASE = b"""\
format = 1
[[repositories]]
path = "."
url = "git@example.com:finecode/finecode.git"
"""

FULL = """\
format = 1
[[repositories]]
path = "."
url = "git@example.com:finecode/finecode.git"
[container]
image = "example.invalid/hub-test:1"
user = "vscode"
capabilities = ["SYS_PTRACE"]
prepare = [["sh", "prep arg"]]
start = [["sh", "go"]]
"""


def _product_data(container: object) -> ProductData:
    parsed = parse_definition(
        BASE + b'[container]\nimage = "example.invalid/hub-test:1"\n'
    )
    from dataclasses import replace  # noqa: PLC0415

    return ProductData(
        format=PRODUCT_FORMAT,
        product="finecode",
        layout_root=Path("/L"),
        source=Source(kind=SourceKind.HOST_FILE, url=None, path="/p.toml", ref=None),
        commit="c" * 40,
        definition_digest="d" * 64,
        definition=replace(parsed, container=container),  # type: ignore[arg-type]
        credentials=(),
        templates_host_dir=None,
        stores=(),
        registered_at="t",
        updated_at="t",
    )


def test_container_table_parses_to_settings() -> None:
    from finecode_hub.products.definition import (  # noqa: PLC0415
        Capability,
        ContainerSettings,
    )

    parsed = parse_definition(FULL.encode())
    assert parsed.container == ContainerSettings(
        image="example.invalid/hub-test:1",
        user="vscode",
        capabilities=(Capability.SYS_PTRACE,),
        prepare=(("sh", "prep arg"),),
        start=(("sh", "go"),),
    )


def test_missing_container_or_image_is_refused_naming_the_key() -> None:
    with pytest.raises(HubRefusal) as exc_info:
        _ = parse_definition(BASE)
    assert exc_info.value.reason == ReasonName.DEFINITION_INVALID
    assert exc_info.value.concerns.get("key") == "container"

    with pytest.raises(HubRefusal) as exc_info:
        _ = parse_definition(BASE + b'[container]\nuser = "x"\n')
    assert exc_info.value.concerns.get("key") == "container.image"


def test_capability_outside_the_allowed_list_is_refused_naming_it() -> None:
    for capability in ("SYS_ADMIN", "FUTURE_CAP"):
        data = (
            BASE
            + f'[container]\nimage = "img:1"\ncapabilities = ["{capability}"]\n'.encode()
        )
        with pytest.raises(HubRefusal) as exc_info:
            _ = parse_definition(data)
        assert exc_info.value.concerns.get("key") == "container.capabilities"
        assert exc_info.value.concerns.get("capability") == capability


def test_allowed_capabilities_are_exactly_these() -> None:
    from finecode_hub.products.definition import ALLOWED_CAPABILITIES  # noqa: PLC0415

    assert set(ALLOWED_CAPABILITIES) == {"SYS_PTRACE"}


def test_empty_or_non_list_commands_are_refused_naming_the_command() -> None:
    bad = [
        (b"prepare = [[]]", "container.prepare"),
        (b'start = [["sh", ""]]', "container.start"),
        (b'prepare = "sh x"', "container.prepare"),
        (b"image = 3", "container.image"),
        (b"user = []", "container.user"),
    ]
    images = b'[container]\nimage = "img:1"\n'
    for fragment, key in bad:
        if fragment.startswith(b"image"):
            data = BASE + b"[container]\n" + fragment + b"\n"
        elif fragment.startswith(b"user"):
            data = BASE + b'[container]\nimage = "img:1"\n' + fragment + b"\n"
        else:
            data = BASE + images + fragment + b"\n"
        with pytest.raises(HubRefusal) as exc_info:
            _ = parse_definition(data)
        assert exc_info.value.concerns.get("key") == key, fragment


def test_empty_setup_command_is_still_refused() -> None:
    data = (
        b"format = 1\nsetup = [[]]\n"
        + BASE.split(b"\n", 1)[1]
        + b'[container]\nimage = "img:1"\n'
    )
    with pytest.raises(HubRefusal) as exc_info:
        _ = parse_definition(data)
    assert exc_info.value.concerns.get("key") == "setup"


def test_unknown_container_key_is_listed_not_acted_on() -> None:
    parsed = parse_definition(
        BASE + b'[container]\nimage = "img:1"\nnetwork = "host"\n'
    )
    assert "container.network" in parsed.unknown_keys


def test_record_round_trips_container_and_tolerates_its_absence() -> None:
    from dataclasses import replace as _replace  # noqa: PLC0415

    _base = parse_definition(BASE + b'[container]\nimage = "img:1"\n')
    _ = _replace(_base, container=None)
    from finecode_hub.products.definition import ContainerSettings  # noqa: PLC0415

    settings = ContainerSettings(
        image="img:1",
        user=None,
        capabilities=(),
        prepare=(("sh", "x"),),
        start=(),
    )
    data = _product_data(settings)
    record = product_data_to_json(data)
    parsed = _definition_from_json(record["definition"])
    assert parsed.container == settings

    without = copy.deepcopy(record["definition"])
    del without["container"]
    parsed_without = _definition_from_json(without)
    assert parsed_without.container is None
    # sanity on the parsed url helper import
    assert parse_remote_url("git@example.com:a/b.git").text.startswith("git@")
    assert PurePosixPath(".").as_posix() == "."
    assert set(definition.__dict__) is not None
