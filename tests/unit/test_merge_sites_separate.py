"""Separate-type slots never merge (plan 927, Phase 6b/6c).

One test per merge-call site: the merge entry points are never invoked for a
marked slot, and the slot carries the reply's final. An old ER reply without
the new fields fails the slot instead of merging.
"""

from __future__ import annotations

import collections.abc
import contextlib
import pathlib
import tempfile
import typing
from unittest.mock import Mock

import pytest

import finecode.wm_server.services.partial_results_service as prs
from finecode.wm_server import context, domain
from finecode.wm_server import testing as wm_testing
from finecode.wm_server._api_handlers import _streaming
from finecode.wm_server.config.interpreter_matrix import Interpreter
from finecode.wm_server.runner import runner_client
from finecode.wm_server.services import run_service
from finecode.wm_server.services.run_service import (
    matrix_streaming,
    proxy_utils,
    run_selection,
    separate_final,
)
from finecode.wm_server.services.run_service.exceptions import ActionRunFailed
from finecode.wm_server.services.run_service.merge_helpers import (
    merge_slot_results,
)


def _separate_project(
    tmp_path: pathlib.Path, action_name: str = "test_action"
) -> tuple[domain.ResolvedProject, typing.Any]:
    project = wm_testing.make_single_action_project(
        dir_path=tmp_path, action_name=action_name
    )
    project.actions[0].separate_partial_type = True
    project.actions[0].canonical_source = "test.actions.TestAction"
    ws_context = wm_testing.make_workspace_context(
        project=project,
        runner=wm_testing.make_running_runner(working_dir_path=tmp_path),
    )
    return project, ws_context


def _slot(
    output: str = "done",
) -> separate_final.SlotFinal:
    return separate_final.SlotFinal(
        result_by_format={"json": {"output": output}, "string": output},
        return_code=0,
    )


async def test_merge_slot_results_guard_raises_for_separate() -> None:
    """The guard fires before the one-entry shortcut, for one or many."""
    with tempfile.TemporaryDirectory() as tmp:
        _, ws_context = _separate_project(pathlib.Path(tmp))
        with pytest.raises(ActionRunFailed, match="never merged"):
            await merge_slot_results(
                project_path=pathlib.Path(tmp),
                action_name="test_action",
                entries=[{"json": {"output": "x"}}],
                requested_formats=[runner_client.RunResultFormat.JSON],
                ws_context=ws_context,
            )
        with pytest.raises(ActionRunFailed, match="never merged"):
            await merge_slot_results(
                project_path=pathlib.Path(tmp),
                action_name="test_action",
                entries=[{"json": {"a": 1}}, {"json": {"a": 2}}],
                requested_formats=[runner_client.RunResultFormat.JSON],
                ws_context=ws_context,
            )


async def test_old_er_reply_fails_slot(tmp_path: pathlib.Path) -> None:
    """A reply without the new fields fails a marked slot, naming both."""
    project, ws_context = _separate_project(tmp_path)
    project.actions[0].canonical_source = "test.actions.TestAction"
    client = wm_testing.FakeErClient()
    client.configure_response(
        wm_testing.make_run_action_response(
            return_code=0,
            result_by_format={"json": {"output": "x"}},
            status="success",
        )
    )
    runner = wm_testing.make_running_runner(working_dir_path=tmp_path, client=client)
    ws_context.ws_projects_extension_runners[tmp_path] = {"test_env": runner}
    with pytest.raises(ActionRunFailed, match="test_action"):
        await proxy_utils.run_action(
            action_name="test_action",
            params={},
            project_def=project,
            ws_context=ws_context,
            run_trigger=runner_client.RunActionTrigger.USER,
            dev_env=runner_client.DevEnv.CI,
            result_formats=[runner_client.RunResultFormat.JSON],
            initialize_all_handlers=True,
            origin=None,
        )
    assert client.sent_requests, "the old reply never reached dispatch"


class _SlotCtx:
    def __init__(
        self,
        values: list[dict[str, typing.Any]],
        slot: separate_final.SlotFinal,
    ) -> None:
        self._values = values
        self.slot_final: separate_final.SlotFinal | None = slot
        self.responses: list[runner_client.RunActionResponse] = []
        self.progress: None = None

    def __aiter__(self) -> collections.abc.AsyncIterator[dict[str, typing.Any]]:
        async def _values() -> collections.abc.AsyncIterator[dict[str, typing.Any]]:
            for value in self._values:
                yield value

        return _values()


class _Writer:
    def __init__(self) -> None:
        self.drained = 0

    async def drain(self) -> None:
        self.drained += 1


def _patch_batch_seams(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    projects: dict[pathlib.Path, domain.ResolvedProject],
    values: list[dict[str, typing.Any]],
    slot: separate_final.SlotFinal,
    merge_spy: Mock,
) -> list[dict[str, typing.Any]]:
    notifications: list[dict[str, typing.Any]] = []

    async def _resolve_actions(
        *_: typing.Any, **__: typing.Any
    ) -> tuple[dict[pathlib.Path, list[str]], dict[str, str]]:
        return (
            {path: ["test_action"] for path in projects},
            {"test_action": "test.actions.TestAction"},
        )

    async def _noop_start(*_: typing.Any, **__: typing.Any) -> None:
        return None

    @contextlib.asynccontextmanager
    async def _run_with_partials(
        **kwargs: typing.Any,
    ) -> collections.abc.AsyncGenerator[_SlotCtx, None]:
        _ = kwargs
        yield _SlotCtx(values, slot)

    def _record_notification(
        _writer: typing.Any, _method: str, payload: dict[str, typing.Any]
    ) -> None:
        notifications.append(payload)

    monkeypatch.setattr(_streaming, "_resolve_actions_by_project", _resolve_actions)
    monkeypatch.setattr(_streaming, "_notify_client", _record_notification)
    monkeypatch.setattr(_streaming, "merge_slot_results", merge_spy)
    monkeypatch.setattr(run_service, "start_required_environments", _noop_start)
    monkeypatch.setattr(
        run_selection, "selection_for_matrixed_actions", _no_matrix_async
    )
    monkeypatch.setattr(run_selection, "check_variant_selection", _noop_async)
    monkeypatch.setattr(run_selection, "validate_run_selectors", lambda *_a, **_k: None)
    monkeypatch.setattr(proxy_utils, "run_with_partial_results", _run_with_partials)
    _ = tmp_path
    return notifications


def _batch_projects(
    tmp_path: pathlib.Path,
) -> dict[pathlib.Path, domain.ResolvedProject]:
    projects = {}
    for name in ("a", "b"):
        path = tmp_path / name
        project = wm_testing.make_single_action_project(
            dir_path=path, action_name="test_action"
        )
        project.actions[0].separate_partial_type = True
        project.actions[0].canonical_source = "test.actions.TestAction"
        projects[path] = project
    return projects


async def test_run_batch_never_merges_separate_slot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch slot carries the reply's final; merge is never invoked."""
    projects = _batch_projects(tmp_path)
    ws_context = context.WorkspaceContext(ws_dirs_paths=list(projects))
    ws_context.ws_projects.update(projects)
    merge_spy = Mock(side_effect=AssertionError("merge must not run"))
    notifications = _patch_batch_seams(
        monkeypatch,
        tmp_path,
        projects,
        [{"json": {"text": "p"}, "string": "p"}],
        _slot(),
        merge_spy,
    )
    result = await _streaming._handle_run_batch_with_partial_results(
        {
            "partialResultToken": "token",
            "actionSources": ["test.actions.TestAction"],
            "projects": [str(p) for p in projects],
            "options": {"resultFormats": ["json", "string"], "mergeResults": True},
        },
        ws_context,
        typing.cast(typing.Any, _Writer()),
    )
    assert merge_spy.call_count == 0
    for project_path in projects:
        slot = result["results"][str(project_path)]["test.actions.TestAction"]
        assert slot["resultByFormat"] == {
            "json": {"output": "done"},
            "string": "done",
        }
    assert notifications, "marked partial was not forwarded"
    for note in notifications:
        for entry in note["value"]["results"].values():
            assert entry.get("separatePartialType") is True


async def test_run_never_merges_separate_slot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token run carries the reply's final; merge is never invoked."""
    _, ws_context = _separate_project(tmp_path)

    async def _resolve_source(*_: typing.Any, **__: typing.Any) -> str:
        return "test_action"

    @contextlib.asynccontextmanager
    async def _run_stream(
        **kwargs: typing.Any,
    ) -> collections.abc.AsyncGenerator[_RunStreamCtx, None]:
        _ = kwargs
        yield _RunStreamCtx(str(tmp_path))

    notifications: list[dict[str, typing.Any]] = []

    def _record_notification(
        _writer: typing.Any, _method: str, payload: dict[str, typing.Any]
    ) -> None:
        notifications.append(payload)

    merge_spy = Mock(side_effect=AssertionError("merge must not run"))
    monkeypatch.setattr(_streaming, "_resolve_source_to_name", _resolve_source)
    monkeypatch.setattr(_streaming, "_notify_client", _record_notification)
    monkeypatch.setattr(_streaming, "merge_slot_results", merge_spy)
    monkeypatch.setattr(run_service, "start_required_environments", _noop_noop)
    monkeypatch.setattr(run_selection, "validate_run_selectors", lambda *_a, **_k: None)
    monkeypatch.setattr(
        run_selection,
        "selected_envs_for_project",
        lambda *_a, **_k: {"test_env"},
    )
    monkeypatch.setattr(run_selection, "check_variant_selection", _noop_async)

    monkeypatch.setattr(prs, "run_action_with_partial_results", _run_stream)

    result = await _streaming._handle_run_action_with_partial_results(
        {
            "actionSource": "test.actions.TestAction",
            "partialResultToken": "token",
            "project": str(tmp_path),
            "params": {},
            "options": {
                "resultFormats": ["json", "string"],
                "mergeResults": True,
            },
        },
        ws_context,
        typing.cast(typing.Any, _Writer()),
    )
    assert merge_spy.call_count == 0
    slot = result["results"][str(tmp_path)]["test.actions.TestAction"]
    assert slot["resultByFormat"] == {"json": {"output": "x"}}
    assert notifications, "marked partial was not forwarded"
    for note in notifications:
        assert note["value"].get("separatePartialType") is True


class _RunStreamCtx:
    def __init__(self, project_key: str) -> None:
        self.progress_stream: None = None
        self._project_key = project_key

    def __aiter__(self) -> collections.abc.AsyncIterator[dict[str, typing.Any]]:
        async def _values() -> collections.abc.AsyncIterator[dict[str, typing.Any]]:
            # Marked, as partial_results_service.run_one emits them (D4.marker).
            yield {
                "project": self._project_key,
                "resultByFormat": {"json": {"text": "p"}},
                "separatePartialType": True,
            }

        return _values()

    async def final_result(self) -> dict[str, typing.Any]:
        return {
            "returnCode": 0,
            "slotFinals": {
                self._project_key: {
                    "resultByFormat": {"json": {"output": "x"}},
                    "returnCode": 0,
                }
            },
        }


async def _noop_noop(*_: typing.Any, **__: typing.Any) -> None:
    return None


async def _noop_async(*_: typing.Any, **__: typing.Any) -> None:
    return None


async def _no_matrix_async(*_: typing.Any, **__: typing.Any) -> dict:
    return {}


class _StreamEvent:
    def __init__(self, value: dict[str, typing.Any]) -> None:
        self.value = value


class _FakePartials:
    def __init__(self, values: list[dict[str, typing.Any]]) -> None:
        self._values = values

    async def events(self) -> collections.abc.AsyncIterator[_StreamEvent]:
        for value in self._values:
            yield _StreamEvent(value)


class _VariantCtx:
    def __init__(
        self,
        values: list[dict[str, typing.Any]],
        slot: separate_final.SlotFinal,
    ) -> None:
        self.slot_final: separate_final.SlotFinal | None = slot
        self.responses: list[runner_client.RunActionResponse] = []
        self.partials = _FakePartials(values)


async def test_matrix_variant_never_merges_separate_slot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A matrix variant's value is its decided slot; no merge runs."""
    merge_spy = Mock(side_effect=AssertionError("merge must not run"))
    monkeypatch.setattr(matrix_streaming, "merge_slot_results", merge_spy)

    @contextlib.asynccontextmanager
    async def _run_with_partials(
        **kwargs: typing.Any,
    ) -> collections.abc.AsyncGenerator[_VariantCtx, None]:
        _ = kwargs
        yield _VariantCtx([], _slot("variant-done"))

    monkeypatch.setattr(proxy_utils, "run_with_partial_results", _run_with_partials)
    project = wm_testing.make_single_action_project(
        dir_path=tmp_path, action_name="test_action"
    )
    project.actions[0].separate_partial_type = True
    project.actions[0].canonical_source = "test.actions.TestAction"
    seen: list[tuple[str, dict[str, typing.Any]]] = []

    async def _on_partial(interpreter: str, value: dict[str, typing.Any]) -> None:
        seen.append((interpreter, value))

    async def _on_prefix(fence: typing.Any) -> None:
        _ = fence

    response = await matrix_streaming._run_variant(
        interpreter=Interpreter("cpython", "3.14"),
        project=project,  # type: ignore[arg-type]
        action_name="test_action",
        params={},
        result_formats=[runner_client.RunResultFormat.JSON],
        partial_result_token="token",
        run_trigger=runner_client.RunActionTrigger.USER,
        dev_env=runner_client.DevEnv.CI,
        ws_context=typing.cast(typing.Any, None),
        merge_results=True,
        on_partial=_on_partial,
        on_prefix=_on_prefix,
        origin=None,
    )
    assert merge_spy.call_count == 0
    assert response.result_by_format == {
        "json": {"output": "variant-done"},
        "string": "variant-done",
    }


async def test_concurrent_merges_returned_values_not_partials(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent envs merge their returned values in env order, never their partials."""
    project = wm_testing.make_multi_env_action_project(
        dir_path=tmp_path,
        action_name="test_action",
        handler_envs=["env_a", "env_b"],
    )
    action = project.actions[0]
    action.separate_partial_type = True
    ws_context = context.WorkspaceContext(ws_dirs_paths=[tmp_path])
    ws_context.ws_projects[tmp_path] = project

    def _resp(output: str) -> runner_client.RunHandlersResponse:
        return runner_client.RunHandlersResponse(
            result_by_format={"json": {"output": output}},
            return_code=0,
            status="success",
            context=None,
            raw_result={"output": output},
            separate_partial_type=True,
            final_outcome="returned",
        )

    async def _fake_in_env(**kwargs: typing.Any) -> runner_client.RunHandlersResponse:
        return _resp("A") if kwargs["env_name"] == "env_a" else _resp("B")

    partial_merge_spy = Mock(side_effect=AssertionError("partials must not be merged"))
    monkeypatch.setattr(runner_client, "merge_results", partial_merge_spy)
    merged: list[list[dict[str, typing.Any]]] = []

    async def _fake_merge(
        ws_context: typing.Any,
        project_path: pathlib.Path,
        action_name: str,
        env_names: list[str],
        result_formats: list[runner_client.RunResultFormat],
        results: list[dict[str, typing.Any]],
    ) -> dict[str, runner_client.RunActionRawResult]:
        _ = (ws_context, project_path, action_name, result_formats)
        merged.append(results)
        assert env_names == ["env_a", "env_b"]
        return {"json": {"output": "AB"}, "string": "AB"}

    monkeypatch.setattr(proxy_utils, "_run_handlers_in_env_runner", _fake_in_env)
    monkeypatch.setattr(separate_final, "merge_with_runner", _fake_merge)

    response = await proxy_utils._run_multi_env_concurrent(
        action_name="test_action",
        action=action,
        payload={},
        project_def=project,
        ws_context=ws_context,
        run_trigger=runner_client.RunActionTrigger.USER,
        dev_env=runner_client.DevEnv.CI,
        result_formats=[runner_client.RunResultFormat.JSON],
        wal_run_id="test-wal",
        child_stops=None,
    )
    assert partial_merge_spy.call_count == 0
    assert merged == [[{"output": "A"}, {"output": "B"}]]
    assert response.result_by_format == {"json": {"output": "AB"}, "string": "AB"}
    assert response.separate_partial_type is True
    assert response.final_outcome == "returned"
