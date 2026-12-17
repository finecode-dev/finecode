"""The layout root and its store paths (Task 3.5)."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

import pytest

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.paths import HubPaths, InstallIdentity
from finecode_hub.products import records
from finecode_hub.products.definition import parse_definition


def _load() -> ModuleType:
    # Deferred so each red test fails with an ImportError on the new
    # module instead of a collection error.
    from finecode_hub.products import layout as _layout  # noqa: PLC0415

    return _layout


def _paths_at(state_dir: Path) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity(id="0" * 16, prefix=state_dir),
    )


def test_layout_root_containing_or_inside_the_state_directory_is_refused(
    tmp_path: Path,
) -> None:
    """A layout root around or inside the state directory is refused.

    The Hub owns the state directory and the user owns the layout root;
    neither may contain the other, so a registration can never mistake
    Hub state for user data.
    """
    layout = _load()
    state_dir = tmp_path / "state"
    paths = _paths_at(state_dir)
    home = tmp_path / "home"
    _ = (home / ".local" / "state" / "finecode-hub").mkdir(parents=True)
    nested_paths = _paths_at(home / ".local" / "state" / "finecode-hub")

    for paths_at, text in [
        (paths, str(tmp_path)),
        (paths, str(state_dir)),
        (paths, str(state_dir / "sub")),
        (nested_paths, str(home)),
    ]:
        with pytest.raises(HubRefusal) as exc_info:
            layout.check_layout_root(paths_at, text, None)
        assert exc_info.value.reason == ReasonName.LAYOUT_ROOT_UNSAFE, text
        assert exc_info.value.concerns.get("path") == text, text
        assert exc_info.value.concerns.get("layoutRoot") == text, text


def test_layout_root_with_a_symlink_component_is_refused_naming_it(
    tmp_path: Path,
) -> None:
    """A layout root reached through a symlink is refused naming it.

    A symlinked ancestor means the real location differs from the named
    one; the Hub refuses the offending component instead of acting
    through a path the user did not name.
    """
    layout = _load()
    paths = _paths_at(tmp_path / "state")
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    text = str(link / "sub")
    with pytest.raises(HubRefusal) as exc_info:
        layout.check_layout_root(paths, text, None)
    assert exc_info.value.reason == ReasonName.LAYOUT_ROOT_UNSAFE
    assert exc_info.value.concerns.get("path") == str(link)
    assert exc_info.value.concerns.get("layoutRoot") == text


def test_recorded_path_differs_names_both_paths(tmp_path: Path) -> None:
    """Opening a product at another path names both paths.

    After a same-host move the old path stays a recorded value the Hub
    reports; the registration at the new path is refused until the
    product is registered again, and nothing under the old path moves.
    """
    layout = _load()
    paths = _paths_at(tmp_path / "state")
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    marker = first / "marker.txt"
    _ = marker.write_text("stayed", encoding="utf-8")

    layout.check_layout_root(paths, str(first), str(first))
    layout.check_layout_root(paths, str(first) + "/", str(first))
    with pytest.raises(HubRefusal) as exc_info:
        layout.check_layout_root(paths, str(second), str(first))
    assert exc_info.value.reason == ReasonName.LAYOUT_ROOT_MISMATCH
    assert exc_info.value.concerns.get("layoutRoot") == str(second)
    assert exc_info.value.concerns.get("otherPath") == str(first)
    assert marker.read_text(encoding="utf-8") == "stayed"


def test_store_path_follows_todays_rule(tmp_path: Path) -> None:
    """Store paths keep the owner's layout: `.` is `..git`."""
    layout = _load()
    layout_root = tmp_path / "layout"
    assert (
        layout.store_path(layout_root, PurePosixPath("."))
        == layout_root / ".shared" / "git" / "..git"
    )
    assert (
        layout.store_path(layout_root, PurePosixPath("extensions/x"))
        == layout_root / ".shared" / "git" / "extensions" / "x.git"
    )


def _example_record(
    records: ModuleType, layout_root: Path, product: str, store: Path | None
) -> Any:
    definition = parse_definition(
        b"""\
format = 1

[[repositories]]
path = "."
url = "git@example.com:finecode/finecode.git"

[container]
image = "example.invalid/hub-test:1"
"""
    )
    return records.ProductData(
        format=1,
        product=product,
        layout_root=layout_root,
        source=records.Source(
            kind=records.SourceKind.FETCHED,
            url="https://example.com/finecode.git",
            path=None,
            ref=None,
        ),
        commit="a" * 40,
        definition_digest="b" * 64,
        definition=definition,
        credentials=(),
        templates_host_dir=None,
        stores=(
            records.StoreRecord(
                path=PurePosixPath("."),
                url=definition.repositories[0].url,
                optional=False,
                status=records.StoreStatus.PLACED,
                reason=None,
                store=store,
                tips=None,
            ),
        ),
        registered_at="2026-12-13T00:00:00+00:00",
        updated_at="2026-12-13T00:00:00+00:00",
    )


def test_existing_store_names_the_other_product_that_owns_it(
    tmp_path: Path,
) -> None:
    """An existing store path names the product whose record owns it.

    Ownership comes from the Hub's own records, never from anything
    under the layout root: a forged file under `<L>` changes nothing,
    and an unreadable record owns nothing.
    """
    layout = _load()
    paths = _paths_at(tmp_path / "state")
    layout_root = tmp_path / "layout"
    store = layout_root / ".shared" / "git" / "..git"
    store.mkdir(parents=True)
    records.write_product_data(
        paths, "q", _example_record(records, layout_root, "q", store)
    )
    _ = (tmp_path / "state" / "products" / "bad.json").write_text(
        "{broken", encoding="utf-8"
    )

    (found,) = layout.existing_store_state(paths, layout_root, [PurePosixPath(".")])
    assert found.path == store
    assert found.state == "directory"
    assert found.owned_by_product == "q"

    forged = layout_root / ".shared" / "personal" / "finecode" / "completeness.json"
    forged.parent.mkdir(parents=True)
    _ = forged.write_text('{"lies": true}', encoding="utf-8")
    (again,) = layout.existing_store_state(paths, layout_root, [PurePosixPath(".")])
    assert again.owned_by_product == "q"

    (absent,) = layout.existing_store_state(
        paths, tmp_path / "elsewhere", [PurePosixPath(".")]
    )
    assert absent.state == "absent"
    assert absent.owned_by_product is None
