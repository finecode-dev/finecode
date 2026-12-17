"""The product record: typed persistence under the state directory (Task 3.3)."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

import pytest

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.objects import ObjectId
from finecode_hub.paths import HubPaths, InstallIdentity
from finecode_hub.products.definition import parse_definition


def _load() -> ModuleType:
    # Deferred so each red test fails with an ImportError on the new
    # module instead of a collection error.
    from finecode_hub.products import records as _records  # noqa: PLC0415

    return _records


def _example_definition_data() -> bytes:
    return b"""\
format = 1
templates = ["templates/personal"]

[[repositories]]
path = "."
url = "git@example.com:finecode/finecode.git"

[[repositories]]
path = "extensions/fine_knowledge"
url = "git@example.com:finecode/fine_knowledge.git"
optional = true

[container]
image = "example.invalid/hub-test:1"
"""


def _example_record(layout_root: Path) -> Any:
    records = _load()
    definition = parse_definition(_example_definition_data())
    return records.ProductData(
        format=1,
        product="p",
        layout_root=layout_root,
        source=records.Source(
            kind=records.SourceKind.FETCHED,
            url="https://example.com/finecode.git",
            path=None,
            ref="main",
        ),
        commit="a" * 40,
        definition_digest="b" * 64,
        definition=definition,
        credentials=(
            records.CredentialRef(
                kind=records.CredentialRefKind.SSH_KEY,
                prefix="git@example.com:",
                value=str(layout_root / "key"),
            ),
        ),
        templates_host_dir=None,
        stores=(
            records.StoreRecord(
                path=PurePosixPath("."),
                url=definition.repositories[0].url,
                optional=False,
                status=records.StoreStatus.PLACED,
                reason=None,
                store=layout_root / ".shared" / "git" / "..git",
                tips={b"refs/heads/main": ObjectId(b"\xab" * 20)},
            ),
        ),
        registered_at="2026-12-13T00:00:00+00:00",
        updated_at="2026-12-13T00:00:00+00:00",
    )


def _paths_at(state_dir: Path) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity(id="0" * 16, prefix=state_dir),
    )


def test_product_record_round_trips_typed(tmp_path: Path) -> None:
    """A written product record reads back as the equal value.

    The record is the Hub's memory of a registration: layout root,
    source, confirmed commit and digest, definition, credentials and the
    store set must all survive the trip through the state directory.
    """
    records = _load()
    paths = _paths_at(tmp_path / "state")
    record = _example_record(tmp_path / "layout")
    records.write_product_data(paths, "p", record)
    assert records.read_product_data(paths, "p") == record


def test_missing_and_unreadable_are_told_apart(tmp_path: Path) -> None:
    """A missing record reads as none; a damaged one is refused by cause.

    Registration must tell "never registered" apart from "the record is
    damaged", so the refusal names the path and the cause instead of
    silently treating damage as absence.
    """
    records = _load()
    paths = _paths_at(tmp_path / "state")
    assert records.read_product_data(paths, "p") is None

    products_dir = tmp_path / "state" / "products"
    products_dir.mkdir(parents=True)
    target = products_dir / "p.json"
    bad_files = {
        "damaged": b"{not json",
        "not-utf8": b"\xff\xfe\x00",
        "oversize": b"x" * (1024 * 1024 + 1),
        "other-format": b'{"format": 2, "product": "p"}',
    }
    for name, data in bad_files.items():
        _ = target.write_bytes(data)
        with pytest.raises(HubRefusal) as exc_info:
            _ = records.read_product_data(paths, "p")
        assert exc_info.value.reason == ReasonName.RECORD_UNREADABLE, name
        assert exc_info.value.concerns.get("path") == str(target), name
        assert exc_info.value.concerns.get("cause") is not None, name
