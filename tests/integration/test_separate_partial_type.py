"""Separate-partial-type slots end to end (plan 927, Phase 6).

Real WM + ER composition over a fixture project whose probe actions declare a
separate partial type. A token caller sees marked partial notifications and
the decided final in the response; a caller without a token sees the same
final and no partials.
"""

from __future__ import annotations

import asyncio
import pathlib
import shutil
import sys
import sysconfig
import typing
import uuid

import pytest

from finecode.wm_server import domain
from finecode.wm_server.services import shutdown_service

FIXTURE_MODULE = "separate_partial_probe"

SEP = "separate_partial_probe.ProbeAction"
SEQ = "separate_partial_probe.ProbeSeqAction"
CONC = "separate_partial_probe.ProbeConcAction"
RACE_CONC = "separate_partial_probe.ProbeRaceConcAction"
RACE_SEQ_STOP_FIRST = "separate_partial_probe.ProbeRaceSeqStopFirstAction"
RACE_SEQ_REFUSE_FIRST = "separate_partial_probe.ProbeRaceSeqRefuseFirstAction"
RESULT = "separate_partial_probe.ProbeResultAction"


def _repo_fixture_module() -> pathlib.Path:
    return pathlib.Path(__file__).parent / "fixtures" / f"{FIXTURE_MODULE}.py"


def _repair_copied_venv_path(
    venv_dir: pathlib.Path, old_venv_dir: pathlib.Path
) -> None:
    import sys as _sys

    if _sys.platform == "win32":
        activate_path = venv_dir / "Scripts" / "activate.bat"
    else:
        activate_path = venv_dir / "bin" / "activate"
    content = activate_path.read_text(encoding="utf-8")
    _ = activate_path.write_text(
        content.replace(str(old_venv_dir), str(venv_dir)), encoding="utf-8"
    )


def _copy_env(src: pathlib.Path, dst: pathlib.Path) -> None:
    def _ignore(_dir: str, names: list[str]) -> list[str]:
        return [
            name for name in names if name == "__pycache__" or name.endswith(".pyc")
        ]

    _ = shutil.copytree(src, dst, symlinks=True, ignore=_ignore)


def _prepare_project(tmp_path: pathlib.Path) -> pathlib.Path:
    for mod in ("finecode", "finecode_extension_runner", "finecode_extension_api"):
        try:
            _ = __import__(mod)
        except ImportError as exc:
            raise RuntimeError(
                f"fixture setup failed: required module {mod!r} not importable "
                f"in {sys.executable}: {exc}"
            ) from exc
    source_env = pathlib.Path(sys.executable).parent.parent
    project_dir = tmp_path / "project"
    fixture_modules = tmp_path / "fixture_modules"
    project_dir.mkdir(parents=True, exist_ok=True)
    fixture_modules.mkdir(parents=True, exist_ok=True)
    _ = shutil.copy(_repo_fixture_module(), fixture_modules / f"{FIXTURE_MODULE}.py")
    venvs_dir = project_dir / ".venvs"
    _ = venvs_dir.mkdir(exist_ok=True)
    for env_name in ("dev_workspace", "dev_no_runtime"):
        _copy_env(source_env, venvs_dir / env_name)
        _repair_copied_venv_path(venvs_dir / env_name, source_env)
    purelib_relative = pathlib.Path(sysconfig.get_paths()["purelib"]).relative_to(
        source_env
    )
    for env_name in ("dev_workspace", "dev_no_runtime"):
        purelib = venvs_dir / env_name / purelib_relative
        _ = purelib.mkdir(parents=True, exist_ok=True)
        _ = (purelib / f"{FIXTURE_MODULE}.pth").write_text(
            f"{fixture_modules}\n", encoding="utf-8"
        )
    _ = project_dir.joinpath("pyproject.toml").write_text(
        f"""[project]
name = "separate-partial-probe"
version = "0.0.0"

[dependency-groups]
dev_workspace = ["finecode"]
dev_no_runtime = ["finecode_extension_runner"]

[tool.finecode.action.probe_sep]
source = "{FIXTURE_MODULE}.ProbeAction"
handlers = [{{ name = "probe", source = "{FIXTURE_MODULE}.ProbeHandler", env = "dev_no_runtime" }}]

[tool.finecode.action.probe_seq]
source = "{FIXTURE_MODULE}.ProbeSeqAction"
handlers = [
  {{ name = "ha", source = "{FIXTURE_MODULE}.HaHandler", env = "dev_workspace" }},
  {{ name = "hb", source = "{FIXTURE_MODULE}.HbHandler", env = "dev_no_runtime" }},
]

[tool.finecode.action.probe_conc]
source = "{FIXTURE_MODULE}.ProbeConcAction"
handlers = [
  {{ name = "c1", source = "{FIXTURE_MODULE}.C1Handler", env = "dev_workspace" }},
  {{ name = "c2", source = "{FIXTURE_MODULE}.C2Handler", env = "dev_no_runtime" }},
]

[tool.finecode.action.probe_race_conc]
source = "{FIXTURE_MODULE}.ProbeRaceConcAction"
handlers = [
  {{ name = "r1", source = "{FIXTURE_MODULE}.R1Handler", env = "dev_no_runtime" }},
  {{ name = "r2", source = "{FIXTURE_MODULE}.RefuseHandler", env = "dev_no_runtime" }},
]

[tool.finecode.action.probe_race_seq_stop_first]
source = "{FIXTURE_MODULE}.ProbeRaceSeqStopFirstAction"
handlers = [
  {{ name = "ha", source = "{FIXTURE_MODULE}.HaHandler", env = "dev_workspace" }},
  {{ name = "hb", source = "{FIXTURE_MODULE}.RaceSeqRefuseHandler", env = "dev_no_runtime" }},
]

[tool.finecode.action.probe_race_seq_refuse_first]
source = "{FIXTURE_MODULE}.ProbeRaceSeqRefuseFirstAction"
handlers = [
  {{ name = "ha", source = "{FIXTURE_MODULE}.RaceSeqRefuseHandler", env = "dev_workspace" }},
  {{ name = "hb", source = "{FIXTURE_MODULE}.HbHandler", env = "dev_no_runtime" }},
]

[tool.finecode.action.probe_result]
source = "{FIXTURE_MODULE}.ProbeResultAction"
handlers = [{{ name = "probe", source = "{FIXTURE_MODULE}.ProbeResultHandler", env = "dev_no_runtime" }}]

[tool.finecode.action.probe_parent]
source = "{FIXTURE_MODULE}.ProbeParentAction"
handlers = [{{ name = "parent", source = "{FIXTURE_MODULE}.ProbeParentHandler", env = "dev_workspace" }}]

[tool.finecode.action.probe_reemit_parent]
source = "{FIXTURE_MODULE}.ProbeReemitParentAction"
handlers = [{{ name = "parent", source = "{FIXTURE_MODULE}.ProbeReemitParentHandler", env = "dev_workspace" }}]

[tool.finecode.action.probe_result_parent]
source = "{FIXTURE_MODULE}.ProbeResultParentAction"
handlers = [{{ name = "parent", source = "{FIXTURE_MODULE}.ProbeResultParentHandler", env = "dev_workspace" }}]
""",
        encoding="utf-8",
    )
    return project_dir


async def _setup(wm_client: typing.Any, tmp_path: pathlib.Path) -> pathlib.Path:
    project_dir = _prepare_project(tmp_path)
    ctx = wm_client.ws_context
    ctx.wal_writer = None
    await wm_client.request(
        "client/initialize",
        {"clientId": f"separate-probe-{uuid.uuid4().hex}"},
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


async def _teardown(
    wm_client: typing.Any,
    pending: list[asyncio.Task[typing.Any]] | None = None,
) -> None:
    ctx = wm_client.ws_context
    for task in pending or []:
        if not task.done():
            _ = task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001, S110
                pass
    await shutdown_service.on_shutdown(ctx)


def _run_params(
    project_dir: pathlib.Path,
    source: str,
    payload: dict[str, typing.Any],
    *,
    token: str | None = None,
    merge: bool = False,
) -> dict[str, typing.Any]:
    params: dict[str, typing.Any] = {
        "actionSource": source,
        "project": str(project_dir),
        "params": payload,
        "options": {
            "resultFormats": ["json", "string"],
            "mergeResults": merge,
            "trigger": "user",
            "devEnv": "ci",
        },
    }
    if token is not None:
        params["partialResultToken"] = token
    return params


def _batch_params(
    project_dir: pathlib.Path,
    sources: list[str],
    payload: dict[str, typing.Any],
    *,
    token: str | None = None,
    merge: bool = False,
) -> dict[str, typing.Any]:
    params: dict[str, typing.Any] = {
        "actionSources": sources,
        "projects": [str(project_dir)],
        "params": payload,
        "options": {
            "resultFormats": ["json", "string"],
            "mergeResults": merge,
            "trigger": "user",
            "devEnv": "ci",
        },
    }
    if token is not None:
        params["partialResultToken"] = token
    return params


async def _run_and_collect(
    wm_client: typing.Any,
    method: str,
    params: dict[str, typing.Any],
    token: str | None,
    timeout: float = 120.0,
) -> tuple[typing.Any, str | None, list[dict[str, typing.Any]]]:
    """Run one request; collect this token's partial notifications.

    Returns ``(result, error, values)`` where only notifications received
    before the terminal response are in ``values``; a straggler check after
    the response keeps the ordering assertion honest.
    """
    task = asyncio.ensure_future(wm_client.request(method, params, timeout=timeout))
    values: list[dict[str, typing.Any]] = []
    while not task.done():
        try:
            msg = await asyncio.wait_for(wm_client._notifs.get(), timeout=1.0)
        except TimeoutError:
            continue
        if "id" in msg:
            continue
        if msg.get("method") != "actions/partialResult":
            continue
        msg_params = msg.get("params", {})
        if token is not None and msg_params.get("token") != token:
            continue
        values.append(msg_params.get("value", {}))
    result: typing.Any = None
    error: str | None = None
    try:
        result = task.result()
    except RuntimeError as exc:
        error = str(exc)
    stragglers = 0
    for _ in range(10):
        try:
            msg = await asyncio.wait_for(wm_client._notifs.get(), timeout=0.2)
        except TimeoutError:
            break
        if "id" in msg or msg.get("method") != "actions/partialResult":
            continue
        msg_params = msg.get("params", {})
        if token is not None and msg_params.get("token") != token:
            continue
        stragglers += 1
    assert stragglers == 0, f"{stragglers} partial(s) arrived after the response"
    return result, error, values


def _slot_of(
    result: typing.Any, project_dir: pathlib.Path, source: str
) -> dict[str, typing.Any]:
    return typing.cast(
        "dict[str, typing.Any]", result["results"][str(project_dir)][source]
    )


def _texts_of_run_values(values: list[dict[str, typing.Any]]) -> list[str]:
    texts = []
    for value in values:
        assert value.get("separatePartialType") is True
        texts.append(value["resultByFormat"]["json"]["text"])
    return texts


async def test_run_token_with_merge(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """A token caller with merge sees marked partials, then the final slot."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        token = f"sep-merge-{uuid.uuid4().hex}"
        result, error, values = await _run_and_collect(
            wm_client,
            "actions/run",
            _run_params(
                project_dir,
                SEP,
                {"pieces": "a,b,c", "mode": "return", "final_output": "done"},
                token=token,
                merge=True,
            ),
            token,
        )
        assert error is None, error
        assert _texts_of_run_values(values) == ["a", "b", "c"]
        slot = _slot_of(result, project_dir, SEP)
        assert slot["resultByFormat"]["json"]["output"] == "done"
        assert slot["resultByFormat"]["string"] == "done"
        assert result["returnCode"] == 0
    finally:
        await _teardown(wm_client)


async def test_run_token_without_merge(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """Without merge the token response still carries the final slot."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        token = f"sep-nomerge-{uuid.uuid4().hex}"
        result, error, values = await _run_and_collect(
            wm_client,
            "actions/run",
            _run_params(
                project_dir,
                SEP,
                {"pieces": "a,b,c", "mode": "return", "final_output": "done"},
                token=token,
                merge=False,
            ),
            token,
        )
        assert error is None, error
        assert _texts_of_run_values(values) == ["a", "b", "c"]
        slot = _slot_of(result, project_dir, SEP)
        assert slot["resultByFormat"]["json"]["output"] == "done"
        for value in values:
            assert "output" not in value["resultByFormat"]["json"]
    finally:
        await _teardown(wm_client)


async def test_batch_token_without_merge(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """A batch token response carries the final; no partial carries it."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        token = f"sep-batch-{uuid.uuid4().hex}"
        result, error, values = await _run_and_collect(
            wm_client,
            "actions/runBatch",
            _batch_params(
                project_dir,
                [SEP],
                {"pieces": "a,b,c", "mode": "return", "final_output": "done"},
                token=token,
                merge=False,
            ),
            token,
        )
        assert error is None, error
        assert len(values) == 3
        entries = [v["results"][SEP] for v in values]
        assert all(e.get("separatePartialType") is True for e in entries)
        assert [e["resultByFormat"]["json"]["text"] for e in entries] == [
            "a",
            "b",
            "c",
        ]
        slot = _slot_of(result, project_dir, SEP)
        assert slot["resultByFormat"]["json"]["output"] == "done"
    finally:
        await _teardown(wm_client)


async def test_no_token_equals_token(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """Token, token+merge and no-token callers observe the same final."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        payload = {"pieces": "a,b,c", "mode": "return", "final_output": "done"}
        token = f"sep-eq-{uuid.uuid4().hex}"
        with_merge, error, _ = await _run_and_collect(
            wm_client,
            "actions/run",
            _run_params(project_dir, SEP, payload, token=token, merge=True),
            token,
        )
        assert error is None, error
        token_only, error, _ = await _run_and_collect(
            wm_client,
            "actions/run",
            _run_params(project_dir, SEP, payload, token=f"{token}-2", merge=False),
            f"{token}-2",
        )
        assert error is None, error
        direct = await wm_client.request(
            "actions/run", _run_params(project_dir, SEP, payload), timeout=120.0
        )
        assert (
            direct["resultByFormat"]["json"]
            == (_slot_of(with_merge, project_dir, SEP)["resultByFormat"]["json"])
        )
        assert (
            direct["resultByFormat"]["json"]
            == (_slot_of(token_only, project_dir, SEP)["resultByFormat"]["json"])
        )
        assert direct["resultByFormat"]["json"]["output"] == "done"
    finally:
        await _teardown(wm_client)


async def test_batch_marker_and_mixed_batch_bytes(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """The separate entry is marked; the result-typed entry is untouched."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        token = f"sep-mixed-{uuid.uuid4().hex}"
        result, error, values = await _run_and_collect(
            wm_client,
            "actions/runBatch",
            _batch_params(
                project_dir,
                [SEP, RESULT],
                {"pieces": "a,b", "mode": "late", "final_output": "res-out"},
                token=token,
                merge=False,
            ),
            token,
        )
        assert error is None, error
        sep_entries = [v["results"][SEP] for v in values if SEP in v.get("results", {})]
        assert sep_entries, "no separate partials observed"
        assert all(e.get("separatePartialType") is True for e in sep_entries)
        result_entries = [
            v["results"][RESULT] for v in values if RESULT in v.get("results", {})
        ]
        assert result_entries, "no result-typed partials observed"
        solo_token = f"sep-solo-{uuid.uuid4().hex}"
        _solo, solo_error, solo_values = await _run_and_collect(
            wm_client,
            "actions/runBatch",
            _batch_params(
                project_dir,
                [RESULT],
                {"pieces": "a,b", "mode": "late", "final_output": "res-out"},
                token=solo_token,
                merge=False,
            ),
            solo_token,
        )
        assert solo_error is None, solo_error
        solo_entries = [
            v["results"][RESULT] for v in solo_values if RESULT in v.get("results", {})
        ]
        assert [dict(e) for e in result_entries] == [dict(e) for e in solo_entries]
        # The shared payload drives both actions: the separate slot's final
        # carries the same final_output as the result-typed action's.
        assert (
            _slot_of(result, project_dir, SEP)["resultByFormat"]["json"]["output"]
            == "res-out"
        )
    finally:
        await _teardown(wm_client)


async def test_no_partial_run(wm_client: typing.Any, tmp_path: pathlib.Path) -> None:
    """A run with no sends returns its final and emits zero partials."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        token = f"sep-nopart-{uuid.uuid4().hex}"
        result, error, values = await _run_and_collect(
            wm_client,
            "actions/run",
            _run_params(
                project_dir,
                SEP,
                {"pieces": "", "mode": "return", "final_output": "done"},
                token=token,
                merge=True,
            ),
            token,
        )
        assert error is None, error
        assert values == []
        assert (
            _slot_of(result, project_dir, SEP)["resultByFormat"]["json"]["output"]
            == "done"
        )
    finally:
        await _teardown(wm_client)


async def test_none_outcome_fails(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """A run with sends but no value fails the same way for every caller."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        payload = {"pieces": "a,b", "mode": "none"}
        token = f"sep-none-{uuid.uuid4().hex}"
        _, token_error, token_values = await _run_and_collect(
            wm_client,
            "actions/run",
            _run_params(project_dir, SEP, payload, token=token, merge=True),
            token,
        )
        assert token_error is not None
        assert "produced no final result" in token_error
        assert [v["resultByFormat"]["json"]["text"] for v in token_values] == [
            "a",
            "b",
        ]
        with pytest.raises(RuntimeError, match="produced no final result"):
            await wm_client.request(
                "actions/run",
                _run_params(project_dir, SEP, payload),
                timeout=120.0,
            )
        with pytest.raises(RuntimeError, match="produced no final result"):
            await wm_client.request(
                "actions/runBatch",
                _batch_params(project_dir, [SEP], payload),
                timeout=120.0,
            )
    finally:
        await _teardown(wm_client)


@pytest.mark.parametrize("tokenized", [False, True])
async def test_two_env_concurrent_join(
    wm_client: typing.Any, tmp_path: pathlib.Path, tokenized: bool
) -> None:
    """Concurrent envs join in env order, alike with or without a token."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        payload = {"c1": "send_return:A", "c2": "return:B", "pieces": "a"}
        if tokenized:
            token = f"sep-join-{uuid.uuid4().hex}"
            result, error, values = await _run_and_collect(
                wm_client,
                "actions/run",
                _run_params(project_dir, CONC, payload, token=token, merge=True),
                token,
            )
            assert error is None, error
            assert _texts_of_run_values(values) == ["a"]
            final = _slot_of(result, project_dir, CONC)["resultByFormat"]["json"]
        else:
            result = await wm_client.request(
                "actions/run",
                _run_params(project_dir, CONC, payload),
                timeout=120.0,
            )
            final = result["resultByFormat"]["json"]
        assert final["output"] == "AB"
    finally:
        await _teardown(wm_client)


async def test_two_env_concurrent_one_sends_only(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """One sending-only env contributes partials; the other's value is final."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        payload = {"c1": "return:A", "c2": "send_none", "pieces": "x,y"}
        token = f"sep-one-{uuid.uuid4().hex}"
        result, error, values = await _run_and_collect(
            wm_client,
            "actions/run",
            _run_params(project_dir, CONC, payload, token=token, merge=True),
            token,
        )
        assert error is None, error
        assert _texts_of_run_values(values) == ["x", "y"]
        assert (
            _slot_of(result, project_dir, CONC)["resultByFormat"]["json"]["output"]
            == "A"
        )
    finally:
        await _teardown(wm_client)


async def test_two_env_concurrent_both_none(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """Two valueless envs fail the slot."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        payload = {"c1": "none", "c2": "none", "pieces": ""}
        with pytest.raises(RuntimeError, match="produced no final result"):
            await wm_client.request(
                "actions/run",
                _run_params(project_dir, CONC, payload),
                timeout=120.0,
            )
    finally:
        await _teardown(wm_client)


@pytest.mark.parametrize("tokenized", [False, True])
async def test_two_env_sequential_chain(
    wm_client: typing.Any, tmp_path: pathlib.Path, tokenized: bool
) -> None:
    """The second segment reads the first's result, on both caller paths."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        payload = {"a": "send_return:X", "b": "chain:Y", "pieces": "p"}
        if tokenized:
            token = f"sep-chain-{uuid.uuid4().hex}"
            result, error, values = await _run_and_collect(
                wm_client,
                "actions/run",
                _run_params(project_dir, SEQ, payload, token=token, merge=True),
                token,
            )
            assert error is None, error
            assert _texts_of_run_values(values) == ["p"]
            final = _slot_of(result, project_dir, SEQ)["resultByFormat"]["json"]
        else:
            result = await wm_client.request(
                "actions/run",
                _run_params(project_dir, SEQ, payload),
                timeout=120.0,
            )
            final = result["resultByFormat"]["json"]
        # The seed joins into the segment final (3.2): the last reply is the
        # seed X updated with B's return, proving B read the first result.
        assert final["output"] == "XX>Y"
    finally:
        await _teardown(wm_client)


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("return:X", "none", "X"),
        ("none", "return:Y", "Y"),
        ("none", "none", None),
    ],
)
async def test_two_env_sequential_returns_matrix(
    wm_client: typing.Any,
    tmp_path: pathlib.Path,
    a: str,
    b: str,
    expected: str | None,
) -> None:
    """A seeded segment replays the seed; two empty segments fail the slot."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        payload = {"a": a, "b": b, "pieces": ""}
        if expected is None:
            with pytest.raises(RuntimeError, match="produced no final result"):
                await wm_client.request(
                    "actions/run",
                    _run_params(project_dir, SEQ, payload),
                    timeout=120.0,
                )
        else:
            result = await wm_client.request(
                "actions/run",
                _run_params(project_dir, SEQ, payload),
                timeout=120.0,
            )
            assert result["resultByFormat"]["json"]["output"] == expected
    finally:
        await _teardown(wm_client)


async def test_two_env_sequential_stop_first(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """A first-segment stop is final; the later segment never runs."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        receipt = tmp_path / "hb-ran.json"
        payload = {
            "a": "stop:X",
            "b": "return:Y",
            "pieces": "",
            "receipt_b": str(receipt),
        }
        result = await wm_client.request(
            "actions/run", _run_params(project_dir, SEQ, payload), timeout=120.0
        )
        assert result["resultByFormat"]["json"]["output"] == "X"
        assert not receipt.exists()
    finally:
        await _teardown(wm_client)


async def test_two_env_sequential_stop_then_raise(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """A first-segment stop wins; a later raising segment never runs."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        receipt = tmp_path / "hb-raise-ran.json"
        payload = {
            "a": "stop:X",
            "b": "raise",
            "pieces": "",
            "receipt_b": str(receipt),
        }
        result = await wm_client.request(
            "actions/run", _run_params(project_dir, SEQ, payload), timeout=120.0
        )
        assert result["resultByFormat"]["json"]["output"] == "X"
        assert not receipt.exists()
    finally:
        await _teardown(wm_client)


async def test_two_env_concurrent_one_stop(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """One concurrent stop replaces the other env's value."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        payload = {"c1": "stop:X", "c2": "return:Y", "pieces": ""}
        result = await wm_client.request(
            "actions/run", _run_params(project_dir, CONC, payload), timeout=120.0
        )
        assert result["resultByFormat"]["json"]["output"] == "X"
    finally:
        await _teardown(wm_client)


async def test_two_env_concurrent_two_stops(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """Two concurrent stops fail the run."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        payload = {"c1": "stop:X", "c2": "stop:Y", "pieces": ""}
        with pytest.raises(RuntimeError, match="stop at most once"):
            await wm_client.request(
                "actions/run",
                _run_params(project_dir, CONC, payload),
                timeout=120.0,
            )
    finally:
        await _teardown(wm_client)


async def test_refusal_races_stop_two_env_sequential(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """Stop-first ends the run; refusal-first fails it before handlers run."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        result = await wm_client.request(
            "actions/run",
            _run_params(
                project_dir,
                RACE_SEQ_STOP_FIRST,
                {"a": "stop:X", "pieces": ""},
            ),
            timeout=120.0,
        )
        assert result["resultByFormat"]["json"]["output"] == "X"
        with pytest.raises(RuntimeError, match="probe_race_seq_refuse_first"):
            await wm_client.request(
                "actions/run",
                _run_params(
                    project_dir,
                    RACE_SEQ_REFUSE_FIRST,
                    {"b": "return:Y", "pieces": ""},
                ),
                timeout=120.0,
            )
    finally:
        await _teardown(wm_client)


async def test_refusal_races_stop_one_env(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """A same-env stop/refusal race settles as a stop or a refusal failure."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        try:
            forced = await wm_client.request(
                "actions/run",
                _run_params(
                    project_dir,
                    RACE_CONC,
                    {"c1": "stop:X", "delay_1": 1.5, "pieces": ""},
                ),
                timeout=120.0,
            )
            assert forced["resultByFormat"]["json"]["output"] == "X"
        except RuntimeError as exc:
            assert "probe_race_conc" in str(exc), str(exc)
        try:
            raced = await wm_client.request(
                "actions/run",
                _run_params(
                    project_dir,
                    RACE_CONC,
                    {"c1": "stop:X", "delay_1": 0.0, "pieces": ""},
                ),
                timeout=120.0,
            )
            assert raced["resultByFormat"]["json"]["output"] == "X"
        except RuntimeError as exc:
            assert "probe_race_conc" in str(exc), str(exc)
    finally:
        await _teardown(wm_client)


async def test_large_final_token_and_no_token(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """A 5 MB final round-trips unchanged on both caller paths."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        payload = {"pieces": "", "mode": "big"}
        token = f"sep-big-{uuid.uuid4().hex}"
        result, error, values = await _run_and_collect(
            wm_client,
            "actions/run",
            _run_params(project_dir, SEP, payload, token=token, merge=True),
            token,
        )
        assert error is None, error
        assert values == []
        big = "x" * 5_000_000
        assert (
            _slot_of(result, project_dir, SEP)["resultByFormat"]["json"]["output"]
            == big
        )
        direct = await wm_client.request(
            "actions/run", _run_params(project_dir, SEP, payload), timeout=180.0
        )
        assert direct["resultByFormat"]["json"]["output"] == big
    finally:
        await _teardown(wm_client)


async def test_coverage_miss_token_and_no_token(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """A sink miss lands on the final for token and no-token callers."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        payload = {"pieces": "", "mode": "sink", "final_output": "v"}
        token = f"sep-miss-{uuid.uuid4().hex}"
        result, error, values = await _run_and_collect(
            wm_client,
            "actions/run",
            _run_params(project_dir, SEP, payload, token=token, merge=True),
            token,
        )
        assert error is None, error
        assert _texts_of_run_values(values) == ["p"]
        final = _slot_of(result, project_dir, SEP)["resultByFormat"]["json"]
        assert any(
            entry.get("status") == "no_subactions"
            for entry in final.get("coverage", [])
        )
        direct = await wm_client.request(
            "actions/run", _run_params(project_dir, SEP, payload), timeout=120.0
        )
        assert any(
            entry.get("status") == "no_subactions"
            for entry in direct["resultByFormat"]["json"].get("coverage", [])
        )
    finally:
        await _teardown(wm_client)


async def test_mcp_receives_each_partial(
    wm_client: typing.Any, tmp_path: pathlib.Path
) -> None:
    """Every partial text reaches an MCP-shape caller before the final."""
    project_dir = await _setup(wm_client, tmp_path)
    try:
        token = f"sep-mcp-{uuid.uuid4().hex}"
        result, error, values = await _run_and_collect(
            wm_client,
            "actions/run",
            _run_params(
                project_dir,
                SEP,
                {"pieces": "m1,m2,m3", "mode": "return", "final_output": "fin"},
                token=token,
                merge=True,
            ),
            token,
        )
        assert error is None, error
        assert [v["resultByFormat"]["json"]["text"] for v in values] == [
            "m1",
            "m2",
            "m3",
        ]
        assert (
            _slot_of(result, project_dir, SEP)["resultByFormat"]["json"]["output"]
            == "fin"
        )
    finally:
        await _teardown(wm_client)
