"""Routing `run_agent_task` to the pi backend with a real fake-pi subprocess."""

from __future__ import annotations

import collections.abc
import contextlib
import dataclasses
import json
import pathlib
import sys
import typing

import pytest
from fine_agent.history_types import AgentBackend
from fine_agent.route_agent_task_handler import RouteAgentTaskHandler
from fine_agent.run_agent_task_action import (
    AgentOutputDelta,
    AgentRunStatus,
    RunAgentTaskAction,
    RunAgentTaskRunPayload,
    RunAgentTaskRunResult,
)
from finecode_extension_api import code_action
from finecode_extension_api.interfaces import iprojectactionrunner
from finecode_extension_runner import partial_result_sender
from finecode_extension_runner._converter import converter
from finecode_extension_runner._services import run_action as run_action_service
from finecode_extension_runner.testing import Session, handler_test_session

from fine_agent_pi.pi_agent_handler import PiAgentHandler
from fine_agent_pi.run_pi_agent_task_action import RunPiAgentTaskAction

_FAKE_PI = pathlib.Path(__file__).parent / "fake_pi.py"
_LEAF_SOURCE = f"{RunPiAgentTaskAction.__module__}.{RunPiAgentTaskAction.__qualname__}"
_RECORD_NAME = "driver-pi.jsonl"


class _FakePiHandler(PiAgentHandler):
    def _executable(self, executable: pathlib.Path | None = None) -> list[str]:
        project_dir = self.project_info_provider.get_current_project_dir_path()
        scenario = {
            "record_path": str(project_dir / _RECORD_NAME),
            "record_driver": True,
            "session_dir": str(project_dir / "pi-sessions"),
            "steps": [
                {"do": "await_prompt"},
                {
                    "do": "emit",
                    "frame": {
                        "type": "message_update",
                        "assistantMessageEvent": {
                            "type": "text_delta",
                            "delta": "answer-pi",
                        },
                    },
                },
                {"do": "emit", "frame": {"type": "agent_settled"}},
            ],
        }
        return [sys.executable, str(_FAKE_PI), json.dumps(scenario)]


class DriverArgv(typing.TypedDict):
    argv: list[str]


class DriverPrompt(typing.TypedDict):
    prompt: str


NativeDriverLine = DriverArgv | DriverPrompt


@dataclasses.dataclass(frozen=True)
class HarnessTarget:
    session: Session
    action_name: str


@dataclasses.dataclass(frozen=True)
class HarnessDispatchCall:
    ref: iprojectactionrunner.ActionRef
    payload: RunAgentTaskRunPayload
    meta: code_action.RunActionMeta


class _HarnessIterator:
    def __init__(
        self,
        runner: _HarnessActionRunner,
        target: HarnessTarget,
        payload: RunAgentTaskRunPayload,
    ) -> None:
        self._runner_target = target
        self._payload = payload
        self._deltas: list[AgentOutputDelta] = []
        self._final: RunAgentTaskRunResult | None = None
        self._exhausted = False
        self._index = 0

    def __aiter__(self) -> _HarnessIterator:
        return self

    async def __anext__(self) -> AgentOutputDelta:
        if self._final is None:
            result = await self._runner_target.session.run_action(
                self._runner_target.action_name, self._payload
            )
            assert isinstance(result, RunAgentTaskRunResult)
            self._final = result
            self._exhausted = True
            raise StopAsyncIteration
        raise StopAsyncIteration

    async def aclose(self) -> None:
        return None

    def final_result(self) -> RunAgentTaskRunResult:
        if not self._exhausted or self._final is None:
            raise iprojectactionrunner.FinalResultUnavailable("not exhausted")
        return self._final


class _HarnessActionRunner:
    def __init__(self, targets: dict[str, HarnessTarget]) -> None:
        self.targets = targets
        self.calls: list[HarnessDispatchCall] = []

    def run_action_iter(
        self,
        action_type: iprojectactionrunner.ActionRef,
        payload: RunAgentTaskRunPayload,
        meta: code_action.RunActionMeta,
        caller_kwargs: code_action.CallerRunContextKwargs | None = None,
        **prototype_options: object,
    ) -> _HarnessIterator:
        assert action_type.action_type is None
        assert action_type.result_type is RunAgentTaskRunResult
        assert action_type.partial_result_type is AgentOutputDelta
        assert caller_kwargs is None
        self.calls.append(
            HarnessDispatchCall(
                ref=action_type,
                payload=dataclasses.replace(payload),
                meta=meta,
            )
        )
        target = self.targets.get(action_type.source)
        if target is None:
            raise iprojectactionrunner.ActionNotFound(
                f"no harness target for {action_type.source!r}"
            )
        return _HarnessIterator(self, target, payload)


def _read(path: pathlib.Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


def _driver_evidence(before: bytes | None, path: pathlib.Path) -> tuple[list[str], str]:
    """Argv and prompt of the run that appended to the driver record."""
    text_before = before.decode("utf-8") if before is not None else ""
    text_after = path.read_bytes().decode("utf-8")
    assert text_after.startswith(text_before)
    assert len(text_after) > len(text_before)
    argv: list[str] | None = None
    prompt: str | None = None
    for line in text_after[len(text_before) :].splitlines():
        if not line.strip():
            continue
        entry: NativeDriverLine = json.loads(line)
        if "argv" in entry:
            argv = list(typing.cast(DriverArgv, entry)["argv"])
        if "prompt" in entry:
            prompt = str(typing.cast(DriverPrompt, entry)["prompt"])
    assert argv is not None, f"no argv row appended to {path.name}"
    assert prompt is not None, f"no prompt row appended to {path.name}"
    return argv, prompt


def _native_session_files(tmp_path: pathlib.Path) -> set[str]:
    base = tmp_path / "pi-sessions"
    if not base.is_dir():
        return set()
    return {str(p.relative_to(tmp_path)) for p in base.rglob("*") if p.is_file()}


async def _leaf_target(
    stack: contextlib.AsyncExitStack,
    tmp_path: pathlib.Path,
    config: dict[str, object],
) -> HarnessTarget:
    session = await stack.enter_async_context(
        handler_test_session(
            project_dir=tmp_path,
            project_name="pi-project",
            actions={
                "pi_leaf": {
                    "source": _LEAF_SOURCE,
                    "handlers": [
                        {
                            "name": "pi_leaf",
                            "source": (
                                f"{_FakePiHandler.__module__}"
                                f".{_FakePiHandler.__qualname__}"
                            ),
                            "config": config,
                        }
                    ],
                }
            },
        )
    )
    return HarnessTarget(session=session, action_name="pi_leaf")


async def _router_session(
    stack: contextlib.AsyncExitStack,
    tmp_path: pathlib.Path,
    adapter: _HarnessActionRunner,
    config: dict[str, object],
) -> Session:
    return await stack.enter_async_context(
        handler_test_session(
            project_dir=tmp_path,
            project_name="router-project",
            actions={
                "run_agent_task": {
                    "source": (
                        f"{RunAgentTaskAction.__module__}"
                        f".{RunAgentTaskAction.__qualname__}"
                    ),
                    "handlers": [
                        {
                            "name": "router",
                            "source": (
                                f"{RouteAgentTaskHandler.__module__}"
                                f".{RouteAgentTaskHandler.__qualname__}"
                            ),
                            "config": config,
                        }
                    ],
                }
            },
            service_overrides={iprojectactionrunner.IProjectActionRunner: adapter},
        )
    )


def test_canonical_source_matches_action_class() -> None:
    """The router's table string tracks the real action class location."""
    from fine_agent.route_agent_task_handler import _BACKEND_SOURCES

    assert _BACKEND_SOURCES[AgentBackend.PI] == _LEAF_SOURCE


async def test_router_selects_pi_with_real_process(tmp_path: pathlib.Path) -> None:
    """Role and default routes reach the pi leaf, verified by process records."""
    assert _FAKE_PI.exists()

    async with contextlib.AsyncExitStack() as stack:
        target = await _leaf_target(
            stack,
            tmp_path,
            {"model": "pi-default", "profiles": {"bundle": {"model": "pi-bundle"}}},
        )
        adapter = _HarnessActionRunner({_LEAF_SOURCE: target})
        router_session = await _router_session(
            stack,
            tmp_path,
            adapter,
            {
                "default_backend": "pi",
                "profiles": {"pi_role": {"backend": "pi", "profile": "bundle"}},
            },
        )

        record = tmp_path / _RECORD_NAME
        cases: list[tuple[str | None, str | None, str]] = [
            ("pi_role", "bundle", "pi-bundle"),
            (None, None, "pi-default"),
        ]
        for role, bundle, model in cases:
            prompt = f"prompt-{role}-{model}"
            before = _read(record)
            calls_before = len(adapter.calls)
            payload = RunAgentTaskRunPayload(prompt=prompt, profile=role)
            result = await router_session.run_action("run_agent_task", payload)
            assert isinstance(result, RunAgentTaskRunResult)
            assert result.status is AgentRunStatus.SETTLED
            assert result.output == "answer-pi"
            assert result.error is None
            assert payload.profile == role
            argv, recorded_prompt = _driver_evidence(before, record)
            assert recorded_prompt == prompt
            assert "--model" in argv
            assert argv[argv.index("--model") + 1] == model
            assert len(adapter.calls) == calls_before + 1
            call = adapter.calls[-1]
            assert call.ref.source == _LEAF_SOURCE
            assert call.ref.action_type is None
            assert call.ref.result_type is RunAgentTaskRunResult
            assert call.payload.profile == bundle
            assert call.payload.prompt == prompt

        unknown_before = _read(record)
        unknown_calls = len(adapter.calls)
        unknown_result = await router_session.run_action(
            "run_agent_task",
            RunAgentTaskRunPayload(
                prompt="prompt-unknown", profile="nope", capture_history=True
            ),
        )
        assert unknown_result.status is AgentRunStatus.FAILED
        assert unknown_result.duration_sec == 0.0
        assert len(adapter.calls) == unknown_calls
        assert _read(record) == unknown_before

        del adapter.targets[_LEAF_SOURCE]
        missing_before = _read(record)
        missing_calls = len(adapter.calls)
        missing_result = await router_session.run_action(
            "run_agent_task",
            RunAgentTaskRunPayload(prompt="prompt-missing", profile="pi_role"),
        )
        assert missing_result.status is AgentRunStatus.FAILED
        assert _LEAF_SOURCE in (missing_result.error or "")
        assert len(adapter.calls) == missing_calls + 1
        assert _read(record) == missing_before


async def test_direct_continuation_reuses_the_same_native_session(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second prompt resumes the reported session; no extra session appears."""
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(tmp_path / "pi-sessions"))
    async with contextlib.AsyncExitStack() as stack:
        target = await _leaf_target(stack, tmp_path, {"model": "pi-default"})
        first = await target.session.run_action(
            target.action_name, RunAgentTaskRunPayload(prompt="first")
        )
        assert isinstance(first, RunAgentTaskRunResult)
        assert first.status is AgentRunStatus.SETTLED
        assert first.output == "answer-pi"
        assert first.session is not None
        assert first.session.backend is AgentBackend.PI
        files_before = _native_session_files(tmp_path)
        assert files_before, "no native session file"
        second = await target.session.run_action(
            target.action_name,
            RunAgentTaskRunPayload(prompt="second", continue_session=first.session),
        )
        assert isinstance(second, RunAgentTaskRunResult)
        assert second.status is AgentRunStatus.SETTLED
        assert second.output == "answer-pi"
        assert second.session == first.session
        assert _native_session_files(tmp_path) == files_before
        third = await target.session.run_action(
            target.action_name,
            RunAgentTaskRunPayload(prompt="third", continue_session=second.session),
        )
        assert isinstance(third, RunAgentTaskRunResult)
        assert third.status is AgentRunStatus.SETTLED
        assert third.session == first.session
        assert _native_session_files(tmp_path) == files_before


async def test_router_continuation_forwards_the_reference_unchanged(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Routing preserves the session reference; the leaf session is reused."""
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(tmp_path / "pi-sessions"))
    async with contextlib.AsyncExitStack() as stack:
        target = await _leaf_target(stack, tmp_path, {"model": "pi-default"})
        adapter = _HarnessActionRunner({_LEAF_SOURCE: target})
        router_session = await _router_session(
            stack, tmp_path, adapter, {"default_backend": "pi"}
        )
        first = await router_session.run_action(
            "run_agent_task", RunAgentTaskRunPayload(prompt="first")
        )
        assert isinstance(first, RunAgentTaskRunResult)
        assert first.status is AgentRunStatus.SETTLED
        assert first.session is not None
        assert first.session.backend is AgentBackend.PI
        assert len(adapter.calls) == 1
        assert adapter.calls[-1].payload.continue_session is None
        revived = converter.structure(
            converter.unstructure(adapter.calls[-1].payload),
            RunAgentTaskRunPayload,
        )
        assert revived.continue_session is None
        files_before = _native_session_files(tmp_path)
        assert files_before
        second = await router_session.run_action(
            "run_agent_task",
            RunAgentTaskRunPayload(prompt="second", continue_session=first.session),
        )
        assert isinstance(second, RunAgentTaskRunResult)
        assert second.status is AgentRunStatus.SETTLED
        assert second.session == first.session
        assert _native_session_files(tmp_path) == files_before
        assert len(adapter.calls) == 2
        forwarded = adapter.calls[-1].payload
        assert forwarded.continue_session == first.session
        assert forwarded.prompt == "second"
        revived_forwarded = converter.structure(
            converter.unstructure(forwarded), RunAgentTaskRunPayload
        )
        assert revived_forwarded.continue_session == first.session
        revived_result = converter.structure(
            converter.unstructure(second), RunAgentTaskRunResult
        )
        assert revived_result.session == first.session


class _FailOnce:
    def __init__(self) -> None:
        self.failed = False
        self.texts: list[str] = []

    def __call__(self, token, value, formats) -> None:
        from fine_agent.run_agent_task_action import AgentOutputDelta as _D

        assert isinstance(value, _D)
        if not self.failed:
            self.failed = True
            raise RuntimeError("offline")
        self.texts.append(value.text)


async def test_routed_backend_delivery_failure_is_failed_without_output(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backend delivery failure while settling fails cleanly with no output.

    per-run isolation of a stored flush failure is not claimed; see #1041.
    """
    import contextlib as _ctx

    collector = _FailOnce()
    monkeypatch.setattr(
        run_action_service,
        "partial_result_sender",
        partial_result_sender.PartialResultSender(sender=collector, wait_time_ms=100),
    )
    async with _ctx.AsyncExitStack() as stack:
        target = await _leaf_target(stack, tmp_path, {"model": "pi-default"})
        adapter = _HarnessActionRunner({_LEAF_SOURCE: target})
        router_session = await _router_session(
            stack, tmp_path, adapter, {"default_backend": "pi"}
        )
        # leaf with token hits the failing sender
        with __import__("pytest").raises(Exception):
            await target.session.run_action(
                target.action_name,
                RunAgentTaskRunPayload(prompt="plain"),
                partial_result_token="tok",
            )
    # fresh sessions without the failing sender for the routed check
    async with _ctx.AsyncExitStack() as stack2:
        target2 = await _leaf_target(stack2, tmp_path, {"model": "pi-default"})

        # make the leaf fail on delivery by running it with token under failure,
        # then route without token: use a failing iterator double
        class _FailingIter:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise iprojectactionrunner.ActionRunFailed(
                    "Action 'run_pi_agent_task' failed to send partial result of type AgentOutputDelta"
                )

            async def aclose(self):
                return None

            def final_result(self):
                raise iprojectactionrunner.FinalResultUnavailable("no result")

        class _FailingRunner:
            def run_action_iter(self, *a, **k):
                return _FailingIter()

        router_session2 = await _router_session(
            stack2,
            tmp_path,
            _FailingRunner(),
            {"default_backend": "pi"},  # type: ignore[arg-type]
        )
        result = await router_session2.run_action(
            "run_agent_task", RunAgentTaskRunPayload(prompt="plain")
        )
        assert isinstance(result, RunAgentTaskRunResult)
        assert result.status is AgentRunStatus.FAILED
        assert result.output == ""
        assert (result.error or "").startswith("backend pi (")
