"""Same-environment delegation for separate-type actions (plan 927, Phase 5).

A parent handler iterates a same-env separate-type child through
``run_action_iter``: sends arrive unchanged in send order, the final value
never appears on the queue, and ``final_result()`` exposes the outcome only
after a normal end.
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from pathlib import Path
from typing import Any

import pytest
from finecode_extension_api import code_action
from finecode_extension_api.code_action import CoverageStatus, ItemCoverage
from finecode_extension_api.interfaces import iprojectactionrunner
from finecode_extension_api.resource_uri import ResourceUri

from finecode_extension_runner import coverage_sink
from finecode_extension_runner.testing import handler_test_session


@dataclasses.dataclass
class _Delta(code_action.RunActionPartialResult):
    text: str = ""

    def update(self, other: code_action.RunActionPartialResult) -> None:
        if isinstance(other, _Delta):
            self.text += other.text

    def to_text(self) -> str:
        return self.text


@dataclasses.dataclass
class _FancyDelta(_Delta):
    extra: str = ""


@dataclasses.dataclass
class _OtherDelta(code_action.RunActionPartialResult):
    blob: str = ""

    def update(self, other: code_action.RunActionPartialResult) -> None:
        if isinstance(other, _OtherDelta):
            self.blob += other.blob


@dataclasses.dataclass
class _Out(code_action.RunActionResult):
    output: str = ""

    def update(self, other: code_action.RunActionResult) -> None:
        if isinstance(other, _Out):
            self.output += other.output

    def to_text(self) -> str:
        return self.output


class _Payload(code_action.RunActionPayload): ...


class _Context(code_action.RunActionContext[_Payload]): ...


class _ChildAction(code_action.Action[_Payload, _Context, _Out]):
    PAYLOAD_TYPE = _Payload
    RUN_CONTEXT_TYPE = _Context
    RESULT_TYPE = _Out
    PARTIAL_RESULT_TYPE = _Delta


class _FancyChildAction(code_action.Action[_Payload, _Context, _Out]):
    PAYLOAD_TYPE = _Payload
    RUN_CONTEXT_TYPE = _Context
    RESULT_TYPE = _Out
    PARTIAL_RESULT_TYPE = _FancyDelta


class _ResultChildAction(code_action.Action[_Payload, _Context, _Out]):
    PAYLOAD_TYPE = _Payload
    RUN_CONTEXT_TYPE = _Context
    RESULT_TYPE = _Out


class _ParentAction(code_action.Action[_Payload, _Context, _Out]):
    PAYLOAD_TYPE = _Payload
    RUN_CONTEXT_TYPE = _Context
    RESULT_TYPE = _Out
    PARTIAL_RESULT_TYPE = _Delta


_MISS = ItemCoverage(
    status=CoverageStatus.NO_SUBACTIONS, item=ResourceUri("file:///input.py")
)


class _NestedParentAction(code_action.Action[_Payload, _Context, _Out]):
    PAYLOAD_TYPE = _Payload
    RUN_CONTEXT_TYPE = _Context
    RESULT_TYPE = _Out
    PARTIAL_RESULT_TYPE = _Delta


class _NestedChildAction(code_action.Action[_Payload, _Context, _Out]):
    PAYLOAD_TYPE = _Payload
    RUN_CONTEXT_TYPE = _Context
    RESULT_TYPE = _Out
    PARTIAL_RESULT_TYPE = _Delta
    PARENT_ACTION = _NestedParentAction
    LANGUAGE = "test-lang"


async def _send_three_then_return(payload: _Payload, run_context: _Context) -> _Out:
    _ = payload
    for piece in ("a", "b", "c"):
        await run_context.partial_result_sender.send(_Delta(text=piece))
    return _Out(output="final")


async def _return_only(payload: _Payload, run_context: _Context) -> _Out:
    _ = payload, run_context
    return _Out(output="joined")


async def _send_only_child(payload: _Payload, run_context: _Context) -> None:
    _ = payload, run_context
    await run_context.partial_result_sender.send(_Delta(text="only"))


async def _raise_after_send(payload: _Payload, run_context: _Context) -> None:
    _ = payload
    await run_context.partial_result_sender.send(_Delta(text="p"))
    raise RuntimeError("boom")


async def _stop_first(payload: _Payload, run_context: _Context) -> None:
    _ = payload, run_context
    raise code_action.StopActionRunWithResult(_Out(output="first"))


async def _stop_second(payload: _Payload, run_context: _Context) -> None:
    _ = payload, run_context
    raise code_action.StopActionRunWithResult(_Out(output="second"))


async def _refused_generator(
    payload: _Payload, run_context: _Context
) -> AsyncIterator[_Delta]:
    _ = payload, run_context
    yield _Delta(text="x")


async def _send_fancy_then_return(payload: _Payload, run_context: _Context) -> _Out:
    _ = payload
    await run_context.partial_result_sender.send(_FancyDelta(text="f", extra="e"))
    return _Out(output="final")


async def _send_then_return_sink_miss(payload: _Payload, run_context: _Context) -> _Out:
    _ = payload
    await run_context.partial_result_sender.send(_Delta(text="p"))
    coverage_sink.deposit_from(_Out(coverage=[_MISS]))
    return _Out(output="v")


async def _slow_send_then_wait(payload: _Payload, run_context: _Context) -> _Out:
    _ = payload
    await run_context.partial_result_sender.send(_Delta(text="p"))
    await asyncio.sleep(30.0)
    return _Out(output="late")


def _actions_for(
    handler: Callable[..., Any],
    action: type[code_action.Action[Any, Any, Any]],
    *,
    name: str = "h",
    extra_handlers: list[tuple[str, Callable[..., Any]]] | None = None,
) -> dict[str, dict[str, Any]]:
    action_name = action.__name__
    handlers = [
        {
            "name": name,
            "source": f"{handler.__module__}.{handler.__qualname__}",
            "env": "test",
        }
    ]
    for extra_name, extra_handler in extra_handlers or []:
        handlers.append(
            {
                "name": extra_name,
                "source": f"{extra_handler.__module__}.{extra_handler.__qualname__}",
                "env": "test",
            }
        )
    return {
        action_name: {
            "source": f"{action.__module__}.{action.__qualname__}",
            "handlers": handlers,
        }
    }


def _actions_for_two(
    parent_handler: Callable[..., Any],
    parent_action: type[code_action.Action[Any, Any, Any]],
    child_handler: Callable[..., Any],
    child_action: type[code_action.Action[Any, Any, Any]],
) -> dict[str, dict[str, Any]]:
    actions = _actions_for(parent_handler, parent_action)
    actions.update(_actions_for(child_handler, child_action))
    return actions


def _meta() -> code_action.RunActionMeta:
    return code_action.RunActionMeta(
        trigger=code_action.RunActionTrigger.SYSTEM,
        dev_env=code_action.DevEnv.CI,
        wal_run_id=str(uuid.uuid4()),
    )


async def _parent_reemit_handler(
    payload: _Payload,
    run_context: _Context,
    action_runner: iprojectactionrunner.IProjectActionRunner,
) -> _Out:
    _ = payload
    ref = iprojectactionrunner.ActionRef.from_type(_ChildAction)
    iterator = action_runner.run_action_iter(ref, _Payload(), run_context.meta)
    async with aclosing(iterator):
        async for part in iterator:
            await run_context.partial_result_sender.send(part)
    final = iterator.final_result()
    assert isinstance(final, _Out)
    return final


async def _parent_reemit_handler(
    payload: _Payload,
    run_context: _Context,
    action_runner: iprojectactionrunner.IProjectActionRunner,
) -> _Out:
    _ = payload
    ref = iprojectactionrunner.ActionRef.from_type(_ChildAction)
    iterator = action_runner.run_action_iter(ref, _Payload(), run_context.meta)
    async with aclosing(iterator):
        async for part in iterator:
            await run_context.partial_result_sender.send(part)
    final = iterator.final_result()
    assert isinstance(final, _Out)
    return final


async def _parent_ignore_final_handler(
    payload: _Payload,
    run_context: _Context,
    action_runner: iprojectactionrunner.IProjectActionRunner,
) -> _Out:
    """Iterate the child fully but never read ``final_result()``."""
    _ = payload
    ref = iprojectactionrunner.ActionRef.from_type(_ChildAction)
    iterator = action_runner.run_action_iter(ref, _Payload(), run_context.meta)
    async with aclosing(iterator):
        async for _ in iterator:
            pass
    return _Out(output="parent")


async def test_parent_iter_receives_sends_not_final(tmp_path: Path) -> None:
    """Same-env sends arrive unchanged in send order; the final is not yielded."""
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_actions_for(_send_three_then_return, _ChildAction),
    ) as session:
        runner = await session.service(iprojectactionrunner.IProjectActionRunner)
        ref = iprojectactionrunner.ActionRef.from_type(_ChildAction)
        seen: list[code_action.RunActionPartialResult] = []
        iterator = runner.run_action_iter(ref, _Payload(), _meta())
        async with aclosing(iterator):
            async for part in iterator:
                seen.append(part)
        assert [type(part) for part in seen] == [_Delta] * 3
        texts = [part.text for part in seen if isinstance(part, _Delta)]
        assert "".join(texts) == "abc"
        assert not any(isinstance(part, _Out) for part in seen)
        assert iterator.final_result() == _Out(output="final")


async def test_final_result_states(tmp_path: Path) -> None:
    """``final_result()`` is available only after a normal end."""
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_actions_for(_send_three_then_return, _ChildAction),
    ) as session:
        runner = await session.service(iprojectactionrunner.IProjectActionRunner)
        ref = iprojectactionrunner.ActionRef.from_type(_ChildAction)

        early = runner.run_action_iter(ref, _Payload(), _meta())
        with pytest.raises(iprojectactionrunner.FinalResultUnavailable):
            early.final_result()
        await early.aclose()

        broken = runner.run_action_iter(ref, _Payload(), _meta())
        first = await broken.__anext__()
        assert isinstance(first, _Delta)
        await broken.aclose()
        with pytest.raises(iprojectactionrunner.FinalResultUnavailable):
            broken.final_result()

        done = runner.run_action_iter(ref, _Payload(), _meta())
        async with aclosing(done):
            async for _ in done:
                pass
        assert done.final_result() == _Out(output="final")
        await done.aclose()
        assert done.final_result() == _Out(output="final")


async def test_final_result_unavailable_for_result_typed_child(
    tmp_path: Path,
) -> None:
    """A child without a separate type never offers ``final_result()``."""
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_actions_for(_return_only, _ResultChildAction),
    ) as session:
        runner = await session.service(iprojectactionrunner.IProjectActionRunner)
        ref = iprojectactionrunner.ActionRef.from_type(_ResultChildAction)
        assert ref.partial_result_type is None
        iterator = runner.run_action_iter(ref, _Payload(), _meta())
        async with aclosing(iterator):
            async for _ in iterator:
                pass
        with pytest.raises(iprojectactionrunner.FinalResultUnavailable):
            iterator.final_result()


async def test_cancelled_iteration_has_no_final(tmp_path: Path) -> None:
    """Cancelling a pending ``__anext__`` leaves ``final_result()`` unavailable."""
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_actions_for(_slow_send_then_wait, _ChildAction),
    ) as session:
        runner = await session.service(iprojectactionrunner.IProjectActionRunner)
        ref = iprojectactionrunner.ActionRef.from_type(_ChildAction)
        iterator = runner.run_action_iter(ref, _Payload(), _meta())
        try:
            first = await iterator.__anext__()
            assert isinstance(first, _Delta)
            pending = asyncio.ensure_future(iterator.__anext__())
            await asyncio.sleep(0.1)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            with pytest.raises(iprojectactionrunner.FinalResultUnavailable):
                iterator.final_result()
        finally:
            await iterator.aclose()


@pytest.mark.parametrize(
    "handler",
    [_raise_after_send, _stop_first, _refused_generator, _send_only_child],
    ids=["raise", "stop", "refused", "none"],
)
async def test_child_failure_kinds(tmp_path: Path, handler: Callable[..., Any]) -> None:
    """A failed child raises the iteration and keeps partials, without a final."""
    if handler is _stop_first:
        actions = _actions_for(
            _stop_first, _ChildAction, extra_handlers=[("h2", _stop_second)]
        )
    else:
        actions = _actions_for(handler, _ChildAction)
    async with handler_test_session(
        project_dir=tmp_path,
        actions=actions,
    ) as session:
        runner = await session.service(iprojectactionrunner.IProjectActionRunner)
        ref = iprojectactionrunner.ActionRef.from_type(_ChildAction)
        seen: list[code_action.RunActionPartialResult] = []
        iterator = runner.run_action_iter(ref, _Payload(), _meta())
        with pytest.raises(iprojectactionrunner.BaseRunActionException):
            async with aclosing(iterator):
                async for part in iterator:
                    seen.append(part)
        with pytest.raises(iprojectactionrunner.FinalResultUnavailable):
            iterator.final_result()


async def test_no_partial_child(tmp_path: Path) -> None:
    """Nothing is yielded when the child never sends; the final is the join."""
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_actions_for(_return_only, _ChildAction),
    ) as session:
        runner = await session.service(iprojectactionrunner.IProjectActionRunner)
        ref = iprojectactionrunner.ActionRef.from_type(_ChildAction)
        seen: list[code_action.RunActionPartialResult] = []
        iterator = runner.run_action_iter(ref, _Payload(), _meta())
        async with aclosing(iterator):
            async for part in iterator:
                seen.append(part)
        assert seen == []
        assert iterator.final_result() == _Out(output="joined")


def _ref_for(
    action: type[code_action.Action[Any, Any, Any]],
    partial: type | None,
) -> iprojectactionrunner.ActionRef:
    source = f"{action.__module__}.{action.__qualname__}"
    return iprojectactionrunner.ActionRef(
        source=source,
        result_type=action.RESULT_TYPE,
        action_type=action,
        partial_result_type=partial,
    )


@pytest.mark.parametrize(
    "action,handler,partial",
    [
        (_ChildAction, _send_three_then_return, None),
        (_ResultChildAction, _return_only, _Delta),
        (_ChildAction, _send_three_then_return, _OtherDelta),
        (_ChildAction, _send_three_then_return, _FancyDelta),
        (
            _ChildAction,
            _send_three_then_return,
            code_action.RunActionPartialResult,
        ),
    ],
    ids=["none-for-separate", "set-for-result", "unrelated", "subtype", "base"],
)
async def test_ref_mismatch_same_env(
    tmp_path: Path,
    action: type[code_action.Action[Any, Any, Any]],
    handler: Callable[..., Any],
    partial: type | None,
) -> None:
    """A ref/child partial-type mismatch fails before any handler runs."""
    ran: list[str] = []

    async def _watched(payload: _Payload, run_context: _Context) -> Any:
        _ = payload, run_context
        ran.append("ran")
        return await handler(payload, run_context)

    async with handler_test_session(
        project_dir=tmp_path,
        actions=_actions_for(_watched, action),
    ) as session:
        runner = await session.service(iprojectactionrunner.IProjectActionRunner)
        iterator = runner.run_action_iter(
            _ref_for(action, partial), _Payload(), _meta()
        )
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as exc_info:
            async with aclosing(iterator):
                async for _ in iterator:
                    pass
    assert action.__name__ in exc_info.value.message
    assert ran == []


async def test_supertype_ref_yields_subclass_instance(tmp_path: Path) -> None:
    """A supertype ref yields the child's subclass instances unchanged."""
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_actions_for(_send_fancy_then_return, _FancyChildAction),
    ) as session:
        runner = await session.service(iprojectactionrunner.IProjectActionRunner)
        ref = _ref_for(_FancyChildAction, _Delta)
        seen: list[code_action.RunActionPartialResult] = []
        iterator = runner.run_action_iter(ref, _Payload(), _meta())
        async with aclosing(iterator):
            async for part in iterator:
                seen.append(part)
        assert [type(part) for part in seen] == [_FancyDelta]
        first = seen[0]
        assert isinstance(first, _FancyDelta)
        assert first.extra == "e"
        assert iterator.final_result() == _Out(output="final")


async def test_get_actions_for_parent_refs() -> None:
    """Subaction refs carry the separate type, same env and other env."""
    from finecode_extension_runner import domain
    from finecode_extension_runner.impls import project_action_runner as par_module

    async def _never_run(*args: Any, **kwargs: Any) -> Any:
        _ = args, kwargs
        raise AssertionError("no child run expected")

    async def _fake_send(method: str, params: dict[str, Any]) -> Any:
        _ = params
        assert method == "finecode/getActionsForParent"
        return {"subactions": [{"language": "other", "canonicalSource": "some.Other"}]}

    runner = par_module.ProjectActionRunnerImpl(
        send_request_to_wm=_fake_send,
        run_action_func=_never_run,
        actions_getter=lambda: {
            "child": domain.ActionDeclaration(
                name="child",
                config={},
                handlers=[],
                source=(
                    f"{_NestedChildAction.__module__}.{_NestedChildAction.__qualname__}"
                ),
            )
        },
        current_env_name_getter=lambda: "test",
    )
    refs = await runner.get_actions_for_parent(_NestedParentAction)
    assert set(refs) == {"test-lang", "other"}
    assert refs["test-lang"].partial_result_type is _Delta
    assert refs["other"].partial_result_type is _Delta


async def test_parent_reemits_subclass_partial(tmp_path: Path) -> None:
    """A parent declaring P may re-send its child's subclass partials."""
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_actions_for_two(
            _parent_reemit_fancy_handler,
            _ParentAction,
            _send_fancy_then_return,
            _FancyChildAction,
        ),
    ) as session:
        result = await session.run_action(_ParentAction.__name__, _Payload())
        assert isinstance(result, _Out)
        assert result.output == "final"
        assert any(
            isinstance(event, _FancyDelta) for event in session.partial_results.events
        )


async def _parent_reemit_fancy_handler(
    payload: _Payload,
    run_context: _Context,
    action_runner: iprojectactionrunner.IProjectActionRunner,
) -> _Out:
    _ = payload
    ref = iprojectactionrunner.ActionRef.from_type(_FancyChildAction)
    iterator = action_runner.run_action_iter(ref, _Payload(), run_context.meta)
    async with aclosing(iterator):
        async for part in iterator:
            await run_context.partial_result_sender.send(part)
    final = iterator.final_result()
    assert isinstance(final, _Out)
    return final


async def test_coverage_deposit_once_final_only(tmp_path: Path) -> None:
    """The parent sink gets the final's coverage once, never partials'."""
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_actions_for_two(
            _parent_ignore_final_handler,
            _ParentAction,
            _send_then_return_sink_miss,
            _ChildAction,
        ),
    ) as session:
        result = await session.run_action(_ParentAction.__name__, _Payload())
        assert isinstance(result, _Out)
        assert result.unhandled == [_MISS]


_WRAPPER_CALLS: list[str] = []


async def _counting_child(payload: _Payload, run_context: _Context) -> _Out:
    _ = payload
    _WRAPPER_CALLS.append("ran")
    for piece in ("a", "b"):
        await run_context.partial_result_sender.send(_Delta(text=piece))
    return _Out(output="final")


async def test_wrapper_reemits_and_returns_child_final(tmp_path: Path) -> None:
    """A wrapper re-sends each partial and returns the child's final; one run."""
    _WRAPPER_CALLS.clear()
    async with handler_test_session(
        project_dir=tmp_path,
        actions=_actions_for_two(
            _parent_reemit_handler,
            _ParentAction,
            _counting_child,
            _ChildAction,
        ),
    ) as session:
        result = await session.run_action(_ParentAction.__name__, _Payload())
        assert result == _Out(output="final")
        assert _WRAPPER_CALLS == ["ran"]
        assert session.partial_results.events != []
