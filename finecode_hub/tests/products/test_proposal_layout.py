"""Layout proposals served as queries (Task 3.6)."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType

from finecode_hub.paths import HubPaths, InstallIdentity


def _load() -> tuple[ModuleType, ModuleType]:
    # Deferred so each red test fails with an ImportError on the new
    # module instead of a collection error.
    # Proposals first: its ImportError is this module's red-run failure.
    from finecode_hub.products import proposals as _proposals  # noqa: I001, PLC0415
    from finecode_hub.products import api as _api  # noqa: PLC0415

    return _api, _proposals


def _paths_at(state_dir: Path) -> HubPaths:
    return HubPaths(
        state_dir=state_dir,
        install=InstallIdentity(id="0" * 16, prefix=state_dir),
    )


async def test_propose_layout_lists_wrappers_without_a_record_and_shows_records_beside(
    tmp_path: Path,
) -> None:
    """The existing layout is listed with today's records shown beside it.

    Wrapper directories without a Hub record are candidates, never
    registrations; the forged completeness and ownership files are only
    shown, marked reported, and change no registry or record.
    """
    _api, proposals = _load()
    api = _api
    paths = _paths_at(tmp_path / "state")
    layout = tmp_path / "layout"
    _ = (layout / "p" / "ws-one").mkdir(parents=True)
    _ = (layout / "p" / "ws-two").mkdir(parents=True)
    personal = layout / ".shared" / "personal" / "finecode"
    personal.mkdir(parents=True)
    _ = (personal / "completeness.json").write_text(
        '{"complete": true}', encoding="utf-8"
    )
    git_dir = layout / ".shared" / "git"
    git_dir.mkdir(parents=True)
    _ = (git_dir / "ownership.json").write_text(
        '{"owner": "someone"}', encoding="utf-8"
    )

    params = {"layoutRoot": str(layout), "product": "p"}
    parsed = api.parse_propose_layout(params)
    proposal = await proposals.propose_layout(paths, parsed[0], parsed[1])
    document = api.layout_proposal_to_json(proposal)

    assert sorted(entry["value"] for entry in document["wrappersWithoutRecord"]) == [
        "ws-one",
        "ws-two",
    ]
    assert all(entry["reported"] is True for entry in document["wrappersWithoutRecord"])
    assert document["completeness"] == {"reported": True, "value": {"complete": True}}
    assert document["ownership"] == {"reported": True, "value": {"owner": "someone"}}
    assert not (tmp_path / "state" / "shared" / "registry.json").exists()


async def test_propose_layout_never_raises_on_an_unreadable_file(
    tmp_path: Path,
) -> None:
    """An unreadable record file is shown as its refusal, never raised."""
    _api, proposals = _load()
    api = _api
    paths = _paths_at(tmp_path / "state")
    layout = tmp_path / "layout"
    _ = (layout / "p" / "ws-one").mkdir(parents=True)
    personal = layout / ".shared" / "personal" / "finecode"
    personal.mkdir(parents=True)
    _ = (personal / "completeness.json").write_text("{broken", encoding="utf-8")
    blocking = layout / ".shared" / "git" / "ownership.json"
    blocking.mkdir(parents=True)

    params = {"layoutRoot": str(layout), "product": "p"}
    parsed = api.parse_propose_layout(params)
    proposal = await proposals.propose_layout(paths, parsed[0], parsed[1])
    document = api.layout_proposal_to_json(proposal)

    assert [entry["value"] for entry in document["wrappersWithoutRecord"]] == ["ws-one"]
    assert document["completeness"] is not None
    assert document["completeness"]["reported"] is True
    assert isinstance(document["completeness"]["value"], str)
    assert document["ownership"] is not None
    assert document["ownership"]["reported"] is True
    assert isinstance(document["ownership"]["value"], str)
