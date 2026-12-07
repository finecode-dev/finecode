"""WM-path delegation for separate-type children (plan 927, Phase 7).

A parent in one env delegates through ``run_action_iter`` to a child in
another env. The parent sends its partial-type expectation; the WM relays
marked envelopes; the parent structures each envelope into its ref type and
reads the child's final from the terminal reply.
"""

from __future__ import annotations

import json
import pathlib
import typing
import uuid

import pytest

from finecode.wm_server import domain
from finecode.wm_server.services import shutdown_service
from tests.integration.test_separate_partial_type import (
    _batch_params,
    _prepare_project,
    _run_and_collect,
    _run_params,
    _slot_of,
    _texts_of_run_values,
)

FIXTURE_MODULE = "separate_partial_probe"

PARENT = "separate_partial_probe.ProbeParentAction"
REEMIT_PARENT = "separate_partial_probe.ProbeReemitParentAction"
RESULT_PARENT = "separate_partial_probe.ProbeResultParentAction"
SEP = "separate_partial_probe.ProbeAction"
CONC = "separate_partial_probe.ProbeConcAction"
RACE_CONC = "separate_partial_probe.ProbeRaceConcAction"
RESULT = "separate_partial_probe.ProbeResultAction"


async def _setup(wm_client: typing.Any, tmp_path: pathlib.Path) -> pathlib.Path:
    project_dir = _prepare_project(tmp_path)
    ctx = wm_client.ws_context
    ctx.wal_writer = None
    await wm_client.request(
        "client/initialize",
        {"clientId": f"sep-wm-{uuid.uuid4().hex}"},
        timeout=60.0,
    )
    add_result = await wm_client.request(
        "workspace/addDir", {"dirPath": str(project_dir)}, timeout=60.0
    )
    assert add_result is not None
    project = ctx.ws_projects.get(project_dir)
    assert project is not None
    assert project.status == domain.ProjectStatus.CONFIG_VALID
    runners = ctx.ws_projects_extension_runners.get(project_dir, {})
    assert runners, "real runners were not started"
    return project_dir


async def _teardown(wm_client: typing.Any) -> None:
    await shutdown_service.on_shutdown(wm_client.ws_context)


def _parent_report(result: typing.Any, project_dir: pathlib.Path) -> dict:
    return json.loads(result["resultByFormat"]["json"]["output"])


async def test_wm_path_iter_values_and_final(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """Values arrive in send order; the final equals a direct child's."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        payload = {"pieces": "a,b,c", "mode": "return", "final_output": "X"}
        report = _parent_report(
            await wm_client.request(
                "actions/run",
                _run_params(project_dir, PARENT, payload),
                timeout=120.0,
            ),
            project_dir,
        )
        assert report["iter_error"] is None
        assert report["got"] == [{"text": "a"}, {"text": "b"}, {"text": "c"}]
        direct = await wm_client.request(
            "actions/run", _run_params(project_dir, SEP, payload), timeout=120.0
        )
        assert report["final"] == direct["resultByFormat"]["json"]
        assert report["final"]["output"] == "X"
    finally:
        await _teardown(wm_client)


async def test_wm_path_subclass_projected(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """Subclass partials arrive as the parent type; folds use the subclass."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        flushed = _parent_report(
            await wm_client.request(
                "actions/run",
                _run_params(
                    project_dir,
                    PARENT,
                    {
                        "pieces": "a,b",
                        "mode": "subclass",
                        "final_output": "X",
                    },
                ),
                timeout=120.0,
            ),
            project_dir,
        )
        assert flushed["iter_error"] is None
        assert flushed["got"] == [{"text": "a"}, {"text": "b"}]
        folded = _parent_report(
            await wm_client.request(
                "actions/run",
                _run_params(
                    project_dir,
                    PARENT,
                    {
                        "pieces": "a,b",
                        "mode": "subclass",
                        "final_output": "X",
                        "coalesce": True,
                    },
                ),
                timeout=120.0,
            ),
            project_dir,
        )
        assert folded["iter_error"] is None
        # The window folds with the subclass update: the first value seeds the
        # window as sent, later sends wrap in angle brackets (base update
        # would give "ab"). Extra subclass keys never reach the parent type.
        assert folded["got"] == [{"text": "a<b>"}]
    finally:
        await _teardown(wm_client)


async def test_wm_path_no_partial(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """A valueless child yields nothing; its join is the final."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        report = _parent_report(
            await wm_client.request(
                "actions/run",
                _run_params(
                    project_dir,
                    PARENT,
                    {"pieces": "", "mode": "return", "final_output": "X"},
                ),
                timeout=120.0,
            ),
            project_dir,
        )
        assert report["iter_error"] is None
        assert report["got"] == []
        assert report["final"]["output"] == "X"
    finally:
        await _teardown(wm_client)


@pytest.mark.parametrize(
    ("child", "payload", "error_match", "expected_got"),
    [
        (
            "ProbeAction",
            {"pieces": "a", "mode": "raise_after"},
            "probe error",
            [{"text": "a"}],
        ),
        (
            "ProbeConcAction",
            {"c1": "stop:X", "c2": "stop:Y", "pieces": ""},
            "stop at most once",
            [],
        ),
        (
            "ProbeRaceConcAction",
            {"c1": "return:X", "pieces": ""},
            "probe_race_conc",
            [],
        ),
        (
            "ProbeAction",
            {"pieces": "a", "mode": "none"},
            "produced no final result",
            [{"text": "a"}],
        ),
    ],
)
async def test_wm_path_failure_kinds(
    wm_client: typing.Any,
    tmp_path: pathlib.Path,
    child: str,
    payload: dict[str, typing.Any],
    error_match: str,
    expected_got: list[dict[str, str]],
) -> None:
    """Failed children end the iteration; the final stays unavailable."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        report = _parent_report(
            await wm_client.request(
                "actions/run",
                _run_params(project_dir, PARENT, {"child": child, **payload}),
                timeout=120.0,
            ),
            project_dir,
        )
        assert report["iter_error"] is not None
        assert error_match in report["iter_error"]
        assert report["got"] == expected_got
        assert "unavailable" in report["final"]
    finally:
        await _teardown(wm_client)


@pytest.mark.parametrize(
    ("ref_kind", "child", "error_match", "check_receipt"),
    [
        ("none", "ProbeAction", "ProbeDelta", True),
        ("ok", "ProbeResultAction", "probe_result", False),
        ("unrelated", "ProbeAction", "ProbeOtherDelta", True),
    ],
)
async def test_wm_path_ref_mismatch_kinds(
    wm_client: typing.Any,
    tmp_path: pathlib.Path,
    ref_kind: str,
    child: str,
    error_match: str,
    check_receipt: bool,
) -> None:
    """Every check kind fails before any child handler runs."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        receipt = tmp_path / f"mismatch-{ref_kind}.json"
        report = _parent_report(
            await wm_client.request(
                "actions/run",
                _run_params(
                    project_dir,
                    PARENT,
                    {
                        "child": child,
                        "ref_kind": ref_kind,
                        "pieces": "a",
                        "mode": "return",
                        "receipt_a": str(receipt),
                    },
                ),
                timeout=120.0,
            ),
            project_dir,
        )
        assert report["iter_error"] is not None
        assert error_match in report["iter_error"]
        assert report["got"] == []
        assert "unavailable" in report["final"]
        if check_receipt:
            assert not receipt.exists()
    finally:
        await _teardown(wm_client)


async def test_wm_path_reemit_subclass(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """A separate-type parent re-sends subclass partials and returns final."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        token = f"sep-reemit-{uuid.uuid4().hex}"
        result, error, values = await _run_and_collect(
            wm_client,
            "actions/run",
            _run_params(
                project_dir,
                REEMIT_PARENT,
                {"pieces": "a,b", "mode": "subclass", "final_output": "X"},
                token=token,
                merge=True,
            ),
            token,
        )
        assert error is None, error
        assert _texts_of_run_values(values) == ["a", "b"]
        assert (
            _slot_of(result, project_dir, REEMIT_PARENT)["resultByFormat"]["json"][
                "output"
            ]
            == "X"
        )
    finally:
        await _teardown(wm_client)


async def test_wm_path_large_final(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """A 5 MB child final reaches the parent unchanged, after its partials."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        big = "x" * 5_000_000
        report = _parent_report(
            await wm_client.request(
                "actions/run",
                _run_params(
                    project_dir,
                    PARENT,
                    {"pieces": "a", "mode": "big", "final_output": "unused"},
                ),
                timeout=180.0,
            ),
            project_dir,
        )
        assert report["iter_error"] is None
        assert report["got"] == []
        assert report["final"]["output"] == big
    finally:
        await _teardown(wm_client)


async def test_result_typed_child_unchanged(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """Result-typed children relay bare values, as today."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        payload = {"pieces": "", "mode": "ok", "final_output": "R"}
        report = _parent_report(
            await wm_client.request(
                "actions/run",
                _run_params(project_dir, RESULT_PARENT, payload),
                timeout=120.0,
            ),
            project_dir,
        )
        assert report["got"] == [
            {"status": "", "output": "R", "chunks": 1, "coverage": []}
        ]
        assert report["final"] == report["got"][0]
    finally:
        await _teardown(wm_client)


async def test_wm_path_batch_token_without_merge(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """Parent runs inside batches keep marked entries and final slots."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        token = f"sep-wm-batch-{uuid.uuid4().hex}"
        result, error, values = await _run_and_collect(
            wm_client,
            "actions/runBatch",
            _batch_params(
                project_dir,
                [PARENT],
                {"pieces": "a,b", "mode": "return", "final_output": "X"},
                token=token,
                merge=True,
            ),
            token,
        )
        assert error is None, error
        assert values, "no batch partials observed"
        batch_output = _slot_of(result, project_dir, PARENT)["resultByFormat"]["json"][
            "output"
        ]
        assert json.loads(batch_output)["final"]["output"] == "X"
    finally:
        await _teardown(wm_client)
