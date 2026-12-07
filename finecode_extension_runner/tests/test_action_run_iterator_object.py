from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import time
import typing

from finecode_extension_api import code_action
from finecode_extension_api.interfaces import iprojectactionrunner

from finecode_extension_runner import domain
from finecode_extension_runner.impls import project_action_runner


@dataclasses.dataclass
class _Payload(code_action.RunActionPayload):
    marker: str = ""


@dataclasses.dataclass
class _Result(code_action.RunActionResult):
    text: str = ""

    def update(self, other: code_action.RunActionResult) -> None:
        if isinstance(other, _Result):
            self.text += other.text


class _Action(code_action.Action[_Payload, code_action.RunActionContext, _Result]):
    PAYLOAD_TYPE = _Payload
    RESULT_TYPE = _Result


def _source_of(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def _meta() -> code_action.RunActionMeta:
    return code_action.RunActionMeta(
        trigger=code_action.RunActionTrigger.USER,
        dev_env=code_action.DevEnv.CI,
        orchestration_depth=0,
    )


def _make_runner(
    run_action_func: typing.Any, env_name: str = "dev_workspace"
) -> project_action_runner.ProjectActionRunnerImpl:
    action_def = domain.ActionDeclaration(
        name="test_action",
        config={},
        handlers=[
            domain.ActionHandlerDeclaration(
                name="h", source="x.H", config={}, env=env_name
            )
        ],
        source=_source_of(_Action),
    )

    async def _never_wm(method: str, params: dict):
        _ = params
        raise AssertionError(f"unexpected WM call: {method}")

    return project_action_runner.ProjectActionRunnerImpl(
        send_request_to_wm=_never_wm,
        run_action_func=run_action_func,
        actions_getter=lambda: {"test_action": action_def},
        current_env_name_getter=lambda: env_name,
    )


def _ref() -> iprojectactionrunner.ActionRef:
    return iprojectactionrunner.ActionRef(
        source=_source_of(_Action),
        result_type=_Result,
        action_type=_Action,
    )


async def test_existing_iteration_contract() -> None:
    """Iterator streams partials, cleans up on early close, and has no final yet."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def _func(
        action_def: typing.Any,
        payload: typing.Any,
        meta: typing.Any,
        **kwargs: typing.Any,
    ) -> _Result:
        _ = (action_def, payload, meta)
        queue: asyncio.Queue[_Result] = kwargs["partial_result_queue"]
        started.set()
        await queue.put(_Result(text="a"))
        await queue.put(_Result(text="b"))
        # Stay running until cancelled so early-break cleanup is exercised.
        try:
            await release.wait()
        except asyncio.CancelledError:
            raise
        return _Result(text="done")

    runner = _make_runner(_func)

    # Plain async-for consumes everything.
    async def _quick() -> _Result:
        async def _f(
            action_def: typing.Any,
            payload: typing.Any,
            meta: typing.Any,
            **kwargs: typing.Any,
        ) -> _Result:
            _ = (action_def, payload, meta)
            queue: asyncio.Queue[_Result] = kwargs["partial_result_queue"]
            await queue.put(_Result(text="x"))
            return _Result(text="x")

        r2 = _make_runner(_f)
        got = [item async for item in r2.run_action_iter(_ref(), _Payload(), _meta())]
        assert [x.text for x in got] == ["x"]
        return _Result(text="x")

    await _quick()

    # Early break under aclosing cancels the child within the 5s bound.
    it = runner.run_action_iter(_ref(), _Payload(), _meta())
    assert isinstance(it, iprojectactionrunner.ActionRunIterator.__class__) or hasattr(
        it, "aclose"
    )
    t0 = time.monotonic()
    async with contextlib.aclosing(it):
        async for item in it:
            assert isinstance(item.text, str)
            break
        # final_result before the end is unavailable.
        try:
            it.final_result()
        except iprojectactionrunner.FinalResultUnavailable:
            pass
        else:
            raise AssertionError("expected FinalResultUnavailable")
    assert time.monotonic() - t0 < 5.0
    assert started.is_set()
    # After close, final_result still unavailable for now (Phase 5 completes it).
    try:
        it.final_result()
    except iprojectactionrunner.FinalResultUnavailable:
        pass
    else:
        raise AssertionError("expected FinalResultUnavailable after close")
