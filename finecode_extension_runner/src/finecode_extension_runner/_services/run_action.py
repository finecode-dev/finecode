import asyncio
import collections.abc
import contextlib
import dataclasses
import inspect
import time
import types
import typing

import cattrs
import deepmerge
from finecode_extension_api import code_action, service, textstyler
from finecode_extension_api.interfaces import (
    ilspclient,
    iprojectactionrunner,
    iprojectinfoprovider,
)
from loguru import logger

from finecode_extension_runner import (
    context,
    coverage_sink,
    delegation_ledger,
    domain,
    er_errors,
    er_telemetry,
    er_wal,
    global_state,
    run_utils,
    schemas,
)
from finecode_extension_runner import (
    partial_result_sender as partial_result_sender_module,
)
from finecode_extension_runner._converter import converter as _converter
from finecode_extension_runner._converter import payload_converter as _payload_converter
from finecode_extension_runner.di import resolver as di_resolver
from finecode_extension_runner.di.registry import Registry, ServiceNotFoundError

last_run_id: int = 0


def _unwired_partial_result_send(*_args: typing.Any) -> None:
    raise RuntimeError(
        "Partial result sender is not wired: call set_partial_result_sender() "
        "before running an action with a partial_result_token"
    )


# Bound at import so token-less runs (the test harness, nested calls) can pass it
# through without the ER server having wired a transport; only an actual send fails.
partial_result_sender: partial_result_sender_module.PartialResultSender = (
    partial_result_sender_module.PartialResultSender(
        sender=_unwired_partial_result_send, wait_time_ms=300
    )
)
handler_config_merger = deepmerge.Merger(
    [(list, ["override"]), (dict, ["merge"]), (set, ["override"])],
    #  all other types:
    ["override"],
    # strategies in the case where the types conflict:
    ["override"],
)


class ActionFailedException(Exception):
    def __init__(self, message: str) -> None:
        self.message = message


class ActionCancelledException(Exception):
    """Raised when a handler's own action-run — or a nested sub-action it
    dispatched — was cancelled rather than failing outright. Distinguished
    from ActionFailedException so callers can propagate a genuine
    cancellation signal instead of logging a crash trace.
    """

    def __init__(self, message: str) -> None:
        self.message = message


@contextlib.contextmanager
def public_run_errors() -> collections.abc.Generator[None]:
    """Re-raise this module's run exceptions as their public
    ``iprojectactionrunner`` counterparts.

    Wraps every in-process entry point that handler or extension-test code
    calls: ``ProjectActionRunnerImpl``'s same-env fast path and the
    ``testing`` harness. Callers then see the same exceptions whether a
    nested action ran locally or through the WM, and never need to import
    this private module.
    """
    try:
        yield
    except ActionCancelledException as exception:
        raise iprojectactionrunner.ActionRunCancelled(exception.message) from exception
    except ActionFailedException as exception:
        raise iprojectactionrunner.ActionRunFailed(exception.message) from exception


def _is_cancellation(exc: BaseException) -> bool:
    """True if *exc* signals a benign cancellation rather than a failure.

    Recognizes:
      - ``asyncio.CancelledError`` — a task was cancelled. CPython's
        ``asyncio.TaskGroup`` omits cancelled children from the group it
        raises, so this only matters for groups built elsewhere; there a
        CancelledError member must not be reported as a crash.
      - ilspclient.LspRequestCancelledError — a downstream LSP server
        cancelled a request.
      - code_action.ActionCancelledException — a handler cancelled
        itself for its own reasons.
      - ActionCancelledException (this module) — this module's own
        translation of either of the above.
      - iprojectactionrunner.ActionRunCancelled — a nested sub-action call
        that was cancelled, whether it ran in-process or through the WM.
    """
    return isinstance(
        exc,
        (
            asyncio.CancelledError,
            ilspclient.LspRequestCancelledError,
            code_action.ActionCancelledException,
            ActionCancelledException,
            iprojectactionrunner.ActionRunCancelled,
        ),
    )


def _is_known_failure(exc: BaseException) -> bool:
    """True if *exc* is an already-classified action/handler failure with a
    stable ``.message`` — i.e. something a deeper layer already logged and
    summarized, so it must not be re-logged here as an unhandled crash.

    Includes this module's own ``ActionFailedException`` because in-process
    ER code a handler reaches without ``IProjectActionRunner``, such as
    service-config resolution in ``impls/service_registry.py``, raises it
    directly. Nested sub-action failures arrive as
    ``iprojectactionrunner.ActionRunFailed`` (see ``public_run_errors``).
    """
    return isinstance(
        exc,
        (
            ActionFailedException,
            code_action.ActionFailedException,
            iprojectactionrunner.BaseRunActionException,
            iprojectinfoprovider.ProjectInfoUnavailableError,
        ),
    )


def _flatten_exception_group(eg: BaseExceptionGroup) -> list[BaseException]:
    """Flatten a (possibly nested) exception group down to its leaf exceptions.

    A TaskGroup's exception group nests rather than merges: a task that itself
    ran a TaskGroup (e.g. a dispatch handler's own ``asyncio.TaskGroup`` around
    sub-action runs) contributes its group as one member of the outer group.
    Classification and summarization want the leaves — the exceptions a human
    can act on.

    A leaf reachable through several nested groups is returned once (by
    identity); distinct exceptions with equal text are all kept, so the
    summary still shows how many tasks failed.
    """
    leaves: dict[int, BaseException] = {}

    def _collect(group: BaseExceptionGroup) -> None:
        for sub in group.exceptions:
            if isinstance(sub, BaseExceptionGroup):
                _collect(sub)
            else:
                leaves.setdefault(id(sub), sub)

    _collect(eg)
    return list(leaves.values())


def _exception_summary(exc: BaseException) -> str:
    """One-line description of *exc* in the classical ``Type: message`` form.

    Falls back to ``repr`` when the exception carries no message text (an empty
    ``str``), so the summary still names what was raised.
    """
    text = str(exc).strip()
    if not text:
        text = repr(exc)
    return f"{type(exc).__name__}: {text}"


def _classify_exception_group(eg: BaseExceptionGroup) -> tuple[bool, str]:
    """Classify every sub-exception of a TaskGroup's ExceptionGroup.

    Returns ``(is_cancelled, message)``. ``is_cancelled`` is True only when
    *every* sub-exception is a benign cancellation (see ``_is_cancellation``).
    A sub-exception that is neither a cancellation nor an already-classified
    failure (``_is_known_failure``) is genuinely unexpected — this is the
    ER's one chance to log its full traceback, since callers only see the
    summarized message from here on.

    The message names the underlying leaf exceptions in ``Type: message``
    form (``_flatten_exception_group`` recurses through nested groups first).
    An unexpected exception is not collapsed into the group's own summary —
    ``str(eg)`` would hide it behind the opaque ``unhandled errors in a
    TaskGroup (N sub-exception)`` text — because that message is what
    propagates through every wrapper up to the caller and the streamed logs.
    """
    msgs: list[str] = []
    has_unknown = False
    all_cancelled = True
    for sub in _flatten_exception_group(eg):
        if _is_cancellation(sub):
            msgs.append(getattr(sub, "message", None) or str(sub))
        elif _is_known_failure(sub):
            msgs.append(sub.message)
            all_cancelled = False
        else:
            msgs.append(_exception_summary(sub))
            has_unknown = True
            all_cancelled = False
    # Empty entries are message-less cancellations (``str(CancelledError())``
    # is "") — noise next to the messages that do say something.
    summary = "; ".join(m for m in msgs if m)
    if has_unknown:
        logger.error("Unhandled exception in action handler:")
        logger.exception(eg)
        return False, summary
    return all_cancelled, summary


class StopWithResponse(Exception):
    def __init__(self, response: schemas.RunActionResponse) -> None:
        self.response = response


class _PartialResultAccumulator:
    """Collects every result passed to ``send()``, and -- when a
    ``partial_result_token`` is present -- also forwards it to the client via
    ``partial_result_sender.schedule_sending``.

    Used as the handler-facing ``partial_result_sender`` for both streaming
    (tokened) and non-streaming callers. Handlers that call
    ``partial_result_sender.send()`` directly (instead of using
    ``partial_result_scheduler``) return ``None`` from ``run()``; ``accumulated``
    is how ``run_action`` reconstructs a final action_result -- and thus a
    correct ``return_code`` -- for those handlers, whether or not the caller
    streams.

    ``has_sent`` is a plain attribute rather than a property derived from
    ``accumulated`` because a few call sites (the async-generator handler path)
    set it directly, without going through ``send()``.
    """

    def __init__(
        self,
        token: int | str | None = None,
        send_func: collections.abc.Callable[
            [
                int | str,
                code_action.RunActionResult | code_action.RunActionPartialResult,
                list[str] | None,
            ],
            collections.abc.Awaitable[None],
        ]
        | None = None,
        result_formats: list[str] | None = None,
        observer: code_action.PartialResultSender | None = None,
        action_name: str | None = None,
        partial_result_type: type[code_action.RunActionPartialResult] | None = None,
        # Carries handler sends plus the caller's sentinel marker, so the
        # element type is genuinely open.
        partial_result_queue: asyncio.Queue[typing.Any] | None = None,
    ) -> None:
        self._token = token
        self._send_func = send_func
        self.result_formats = result_formats
        self._observer = observer
        self._action_name = action_name
        self._partial_result_type = partial_result_type
        self._partial_result_queue = partial_result_queue
        self.has_sent = False
        self.accumulated: code_action.RunActionResult | None = None

    async def send(
        self, result: code_action.RunActionResult | code_action.RunActionPartialResult
    ) -> None:
        if self._partial_result_type is not None:
            if not isinstance(result, self._partial_result_type):
                raise ActionFailedException(
                    f"Action '{self._action_name}' sent invalid partial result of type "
                    f"{_type_name(type(result))}: expected PARTIAL_RESULT_TYPE "
                    f"{_type_name(self._partial_result_type)}; the value was not forwarded"
                )
            # Separate-type sends are a side stream: never folded into the
            # final result. They go to the token sender and to the delegation
            # queue as sent, in send order.
            self.has_sent = True
            if self._observer is not None:
                await self._observer.send(result)
            if self._send_func is not None:
                assert self._token is not None
                await self._send_func(self._token, result, self.result_formats)
            if self._partial_result_queue is not None:
                await self._partial_result_queue.put(result)
            return
        if isinstance(result, code_action.RunActionPartialResult):
            raise ActionFailedException(
                f"Action '{self._action_name}' sent partial result of type "
                f"{_type_name(type(result))} but declares no PARTIAL_RESULT_TYPE; "
                "the value was not forwarded"
            )
        self.has_sent = True
        if self.accumulated is None:
            # The coalescer also retains this object (schedule_sending stores it
            # for the flush window), so keeping it here as well would merge
            # every later send into one object twice. Copy on first send, with
            # the same round-trip the async-generator path performs, so the two
            # accumulators stay independent.
            self.accumulated = typing.cast(
                code_action.RunActionResult,
                _converter.structure(_converter.unstructure(result), type(result)),
            )
        else:
            self.accumulated.update(result)
        if self._observer is not None:
            # The observer sees the handler's original object, not the
            # accumulation copy — the copies exist to keep the two accumulators
            # independent, not to hide the handler's object from a test.
            await self._observer.send(result)
        if self._send_func is not None:
            await self._send_func(self._token, result, self.result_formats)


class _ContextOut:
    """Mutable out-parameter for capturing the serialized context from run_action."""

    def __init__(self) -> None:
        self.context: dict | None = None


def _serialize_context(run_context: code_action.RunActionContext) -> dict | None:
    """Serialize run context state using cattrs, or the custom override if provided."""
    if run_context.STATE_TYPE is None:
        return None
    if (
        type(run_context).serialize_context
        is not code_action.RunActionContext.serialize_context
    ):
        return run_context.serialize_context()
    return _converter.unstructure(run_context.state)


def _restore_context(run_context: code_action.RunActionContext, data: dict) -> None:
    """Restore run context state using cattrs, or the custom override if provided."""
    if run_context.STATE_TYPE is None:
        return
    if (
        type(run_context).restore_context
        is not code_action.RunActionContext.restore_context
    ):
        run_context.restore_context(data)
    else:
        run_context.state = _converter.structure(data, run_context.STATE_TYPE)


def _serialize_caller_kwargs(kwargs: code_action.CallerRunContextKwargs) -> dict:
    custom = kwargs.serialize()
    if custom is not None:
        return custom
    return _converter.unstructure(kwargs)


def _find_caller_kwargs_type(
    run_context_type: type,
) -> type[code_action.CallerRunContextKwargs] | None:
    """Inspect run context __init__ to find the concrete CallerRunContextKwargs subtype."""
    annotations = inspect.get_annotations(run_context_type.__init__, eval_str=True)
    annotation = annotations.get("caller_kwargs")
    if annotation is None:
        return None
    # Unwrap T | None → T
    origin = typing.get_origin(annotation)
    if origin is typing.Union or isinstance(annotation, types.UnionType):
        args = [a for a in typing.get_args(annotation) if a is not type(None)]
        if len(args) == 1 and issubclass(args[0], code_action.CallerRunContextKwargs):
            return args[0]
    elif isinstance(annotation, type) and issubclass(
        annotation, code_action.CallerRunContextKwargs
    ):
        return annotation
    return None


def _restore_caller_kwargs(
    data: dict,
    kwargs_type: type[code_action.CallerRunContextKwargs],
) -> code_action.CallerRunContextKwargs:
    if "from_serialized" in kwargs_type.__dict__:
        return kwargs_type.from_serialized(data)
    return _converter.structure(data, kwargs_type)


def _structure_payload(
    action_name: str, params: dict, payload_type: type
) -> code_action.RunActionPayload:
    """Structure raw JSON-RPC params into the action's payload dataclass.

    Turns cattrs validation errors (e.g. a missing required field) into a
    per-field, human-readable ActionFailedException instead of letting the
    raw ClassValidationError/IterableValidationError propagate — those repr
    as an opaque "1 sub-exception" with the actual field errors nested
    inside, which is unreadable once flattened into a JSON-RPC error string.
    """
    try:
        return typing.cast(
            code_action.RunActionPayload,
            _payload_converter.structure(params, payload_type),
        )
    except cattrs.errors.BaseValidationError as exception:
        details = "; ".join(cattrs.transform_error(exception))
        raise ActionFailedException(
            f"Invalid payload for action {action_name}: {details}"
        ) from exception


def check_partial_type_names(
    action_name: str,
    declared: type[code_action.RunActionPartialResult] | None,
    expected: str | None,
) -> None:
    """Shared core of the partial-type match.

    ``declared`` is the child's declared separate type, ``expected`` the
    parent's expectation as a qualified name (or None for result-typed).
    A mismatch fails without running anything.
    """
    if expected is None:
        if declared is not None:
            raise ActionFailedException(
                f"Action '{action_name}' declares PARTIAL_RESULT_TYPE "
                f"{_type_name(declared)} but the caller expects a result-typed "
                "action (partialTypeCheck.expected is None)"
            )
        return
    if declared is None:
        raise ActionFailedException(
            f"Action '{action_name}' declares no PARTIAL_RESULT_TYPE but the "
            f"caller expects partial result type {expected}"
        )
    names = {
        f"{klass.__module__}.{klass.__qualname__}"
        for klass in declared.__mro__
        if isinstance(klass, type)
        and issubclass(klass, code_action.RunActionPartialResult)
        and klass is not code_action.RunActionPartialResult
    }
    if expected not in names:
        raise ActionFailedException(
            f"Action '{action_name}' declares PARTIAL_RESULT_TYPE "
            f"{_type_name(declared)} which does not match the caller's expected "
            f"partial result type {expected}"
        )


def _check_partial_type_check(
    action: domain.ActionDeclaration,
    action_exec_info: domain.ActionExecInfo,
    check: schemas.PartialTypeCheck | None,
) -> None:
    """Enforce the caller's partial-type expectation before any handler runs."""
    if check is None:
        return
    check_partial_type_names(
        action.name, action_exec_info.partial_result_type, check.expected
    )


def _check_separate_result_type(
    action_name: str,
    result_type: type[code_action.RunActionResult] | None,
    value: code_action.RunActionResult | None,
    *,
    source: str,
) -> None:
    """Fail a separate-type run whose value falls outside RESULT_TYPE.

    A wrong-typed return or stop is a framework type error, not a value the
    join may silently ignore. ``source`` names where the value came from.
    """
    if (
        value is not None
        and result_type is not None
        and not isinstance(value, result_type)
    ):
        raise ActionFailedException(
            f"Action '{action_name}' {source} invalid result "
            f"of type {_type_name(type(value))}: expected RESULT_TYPE "
            f"{_type_name(result_type)}"
        )


def _check_separate_returned_value(
    action_name: str,
    result_type: type[code_action.RunActionResult] | None,
    handler_name: str,
    value: code_action.RunActionResult | None,
) -> None:
    _check_separate_result_type(
        action_name,
        result_type,
        value,
        source=f"handler '{handler_name}' returned",
    )


FinalOutcomeKind = schemas.FinalOutcomeKind


@dataclasses.dataclass
class SeparateRunOutcome:
    """What ``run_action`` returns for a separate-type action.

    ``result`` is the final value for ``"stop"`` and ``"returned"``; it is
    ``None`` if and only if ``kind`` is ``"none"``.
    """

    kind: FinalOutcomeKind
    result: code_action.RunActionResult | None = None


def _decide_separate_outcome(
    action_name: str,
    stops: list[code_action.RunActionResult],
    action_result: code_action.RunActionResult | None,
) -> SeparateRunOutcome:
    """Apply ADR-0189's outcome order over one ER run, first match deciding."""
    if len(stops) > 1:
        raise ActionFailedException(
            f"Action '{action_name}' stopped {len(stops)} times: a separate-type "
            "action run must stop at most once"
        )
    if stops:
        return SeparateRunOutcome(kind="stop", result=stops[0])
    if action_result is not None:
        return SeparateRunOutcome(kind="returned", result=action_result)
    return SeparateRunOutcome(kind="none", result=None)


def separate_outcome_to_value(
    action_name: str, outcome: SeparateRunOutcome
) -> code_action.RunActionResult:
    """Turn a separate-type outcome into the in-process final value.

    ``"none"`` raises ``ActionFailedException``; the other kinds return the value.
    """
    if outcome.kind == "none":
        raise ActionFailedException(
            f"Action '{action_name}' produced no final result: no handler returned "
            "a value and the run did not stop"
        )
    assert outcome.result is not None
    return outcome.result


async def _flush_streaming_partials(
    action_name: str,
    partial_result_type: type[code_action.RunActionPartialResult] | None,
) -> None:
    """Flush the token sender's window, failing a separate-type run on send errors.

    A render or serialization failure while flushing a separate-type partial
    fails the run with ``ActionFailedException`` naming the action and the
    partial type — including a failure the detached timer flush stashed for
    this flush point. Result-typed runs re-raise unchanged.
    """
    try:
        await partial_result_sender.send_all_immediately()
    except ActionFailedException:
        raise
    except Exception as exception:
        if partial_result_type is not None:
            raise ActionFailedException(
                f"Action '{action_name}' failed to send partial result of type "
                f"{_type_name(partial_result_type)}: {exception}"
            ) from exception
        raise


def set_partial_result_sender(send_func: typing.Callable) -> None:
    global partial_result_sender
    partial_result_sender = partial_result_sender_module.PartialResultSender(
        sender=send_func, wait_time_ms=300
    )


progress_sender_func: typing.Callable | None = None


def set_progress_sender(send_func: typing.Callable) -> None:
    global progress_sender_func
    progress_sender_func = send_func


class _ERProgressSender:
    """Concrete ProgressSender that sends notifications via the ER LSP server."""

    def __init__(
        self,
        token: int | str,
        send_func: typing.Callable[[int | str, dict], None],
    ) -> None:
        self._token = token
        self._send_func = send_func

    async def begin(
        self,
        title: str,
        message: str | None = None,
        percentage: int | None = None,
        cancellable: bool = False,
        total: int | None = None,
    ) -> None:
        self._send_func(
            self._token,
            {
                "type": "begin",
                "title": title,
                "message": message,
                "percentage": percentage,
                "cancellable": cancellable,
                "total": total,
            },
        )

    async def report(
        self,
        message: str | None = None,
        percentage: int | None = None,
    ) -> None:
        self._send_func(
            self._token,
            {
                "type": "report",
                "message": message,
                "percentage": percentage,
            },
        )

    async def end(self, message: str | None = None) -> None:
        self._send_func(
            self._token,
            {
                "type": "end",
                "message": message,
            },
        )


class AsyncPlaceholderContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb): ...


async def run_action(
    action_def: domain.ActionDeclaration,
    payload: code_action.RunActionPayload | None,
    meta: code_action.RunActionMeta,
    runner_context: context.RunnerContext,
    partial_result_token: int | str | None = None,
    progress_token: int | str | None = None,
    run_id: int | None = None,
    partial_result_queue: asyncio.Queue | None = None,
    caller_kwargs: code_action.CallerRunContextKwargs | None = None,
    initial_result: code_action.RunActionResult | None = None,
    previous_context: dict | None = None,
    context_out: _ContextOut | None = None,
    traceparent: str | None = None,
    result_formats: list[str] | None = None,
    progress_sender: code_action.ProgressSender | None = None,
    partial_result_observer: code_action.PartialResultSender | None = None,
    ledger_out: list[delegation_ledger.DelegationLedger] | None = None,
) -> code_action.RunActionResult | SeparateRunOutcome | None:
    # design decisions:
    # - keep payload unchanged between all subaction runs.
    #   For intermediate data use run_context
    # - result is modifiable. Result of each subaction updates the previous result.
    #   In case of failure of subaction, at least result of all previous handlers is
    #   returned. (experimental)
    # - execution of handlers can be concurrent or sequential. But executions of handler
    #   on iterable payloads(single parts) are always concurrent.

    wal_run_id = meta.wal_run_id

    if run_id is None:
        global last_run_id
        run_id = last_run_id
        last_run_id += 1

    logger.trace(
        f"run_action: action='{action_def.name}', run_id={run_id}, partial_result_token={partial_result_token}"
    )

    start_time = time.time_ns()

    try:
        action_cache = runner_context.action_cache_by_name[action_def.name]
    except KeyError:
        action_cache = domain.ActionCache()
        runner_context.action_cache_by_name[action_def.name] = action_cache

    if action_cache.exec_info is not None:
        action_exec_info = action_cache.exec_info
    else:
        action_exec_info = create_action_exec_info(action_def)
        action_cache.exec_info = action_exec_info

    execute_handlers_concurrently = (
        action_exec_info.handler_execution == code_action.HandlerExecution.CONCURRENT
    )

    run_context: code_action.RunActionContext | AsyncPlaceholderContext
    run_context_info = code_action.RunContextInfoProvider(
        is_concurrent_execution=execute_handlers_concurrently
    )
    tracking_sender = _PartialResultAccumulator(
        token=partial_result_token,
        send_func=(
            partial_result_sender.schedule_sending
            if partial_result_token is not None
            else None
        ),
        # explicit injection bypasses the token/global-function forwarding below --
        # used e.g. by the test session to observe handler sends directly.
        observer=partial_result_observer,
        result_formats=result_formats,
        action_name=action_def.name,
        partial_result_type=action_exec_info.partial_result_type,
        partial_result_queue=partial_result_queue,
    )
    context_sender: code_action.PartialResultSender = tracking_sender

    if progress_sender is not None:
        # explicit injection bypasses the token/global-function forwarding below --
        # used e.g. by the test session to observe progress calls directly.
        er_progress_sender: code_action.ProgressSender = progress_sender
    elif progress_token is not None and progress_sender_func is not None:
        er_progress_sender = _ERProgressSender(
            token=progress_token,
            send_func=progress_sender_func,
        )
    else:
        er_progress_sender = code_action._NOOP_PROGRESS_SENDER

    if action_exec_info.run_context_type is not None:
        known_args: dict[str, typing.Callable[[typing.Any], typing.Any]] = {
            "run_id": lambda _: run_id,
            "initial_payload": lambda _: payload,
            "meta": lambda _: meta,
            "info_provider": lambda _: run_context_info,
            "partial_result_sender": lambda _: context_sender,
            "progress_sender": lambda _: er_progress_sender,
        }
        known_args["caller_kwargs"] = lambda _: caller_kwargs
        constructor_args = await resolve_func_args_with_di(
            action_exec_info.run_context_type.__init__,
            known_args=known_args,
            params_to_ignore=["self"],
            registry=runner_context.di_registry,
        )

        # developers can change run context constructor, handle all exceptions
        try:
            run_context = action_exec_info.run_context_type(**constructor_args)
        except Exception as exception:
            raise ActionFailedException(
                f"Failed to instantiate run context of action {action_def.name}(Run {run_id}): {exception!s}."
                + " See ER logs for more details"
            ) from exception
    else:
        # TODO: check run_context below, whether AsyncPlaceholder can really be used
        run_context = AsyncPlaceholderContext()

    action_result: code_action.RunActionResult | None = initial_result
    stops: list[code_action.RunActionResult] = []
    separate_outcome: SeparateRunOutcome | None = None
    if initial_result is not None:
        run_context_info.update(initial_result)

    # Restore context state from a prior ER segment (multi-env sequential runs).
    if previous_context is not None and isinstance(
        run_context, code_action.RunActionContext
    ):
        _restore_context(run_context, previous_context)

    # One delegation record per action run. Bound before the run context's
    # __aenter__ through the end of its __aexit__, so the context's init(),
    # every handler, and the tasks the run loop creates for concurrent
    # handlers all run inside it. A same-env child run binds its own record,
    # counted in its caller while it lasts.
    with delegation_ledger.bind_run() as run_ledger:
        if ledger_out is not None:
            ledger_out.append(run_ledger)
        if isinstance(run_context, code_action.RunActionContext):
            run_context._delegated_calls_source = run_ledger.outcome

        # to be able to catch source of exceptions in user-accessible code more precisely,
        # manually enter and exit run context
        try:
            run_context_instance = await run_context.__aenter__()
        except Exception as exception:
            raise ActionFailedException(
                f"Failed to enter run context of action {action_def.name}(Run {run_id}): {exception!s}."
                + " See ER logs for more details"
            ) from exception

        # Bind the run's coverage sink at run-loop entry. Per run — a nested
        # sub-action run binds its own sink, so attribution survives and no run
        # claims a sibling's misses. The unhandled-result type check below runs
        # after the fold, so a coverage-only result is still recognised.
        # The sink stays unbound before __aexit__; the delegation record must
        # not follow it — a call from __aexit__ belongs to this run.
        _sink_token = coverage_sink.bind()
        try:
            send_partial_results = partial_result_token is not None
            logger.trace(
                f"R{run_id} | send_partial_results={send_partial_results}, partial_result_token={partial_result_token}, payload_type={type(payload).__name__}, is_iterable={isinstance(payload, collections.abc.AsyncIterable)}"
            )
            with action_exec_info.process_executor.activate():
                # action payload can be iterable or not
                if isinstance(payload, collections.abc.AsyncIterable):
                    # Iterable payload: handlers may either
                    #   (a) call partial_result_scheduler.schedule() — classic path, or
                    #   (b) call partial_result_sender.send() directly — dispatch-style path,
                    #   (c) return a final result explicitly from run().
                    # After all handlers run we check which path was taken and handle accordingly.
                    # Priority for final result: explicit return > accumulated sends > scheduler.
                    logger.trace(
                        f"R{run_id} | Iterable payload, execute all handlers to schedule coros"
                    )
                    handler_results: list[code_action.RunActionResult | None] = []
                    for handler in action_def.handlers:
                        try:
                            handler_result = await execute_action_handler(
                                action_name=action_def.name,
                                handler=handler,
                                payload=payload,
                                run_context=run_context_instance,
                                run_id=run_id,
                                action_cache=action_cache,
                                action_exec_info=action_exec_info,
                                runner_context=runner_context,
                                partial_result_token=partial_result_token,
                                wal_run_id=wal_run_id,
                                traceparent=traceparent,
                                trigger=meta.trigger,
                                dev_env=meta.dev_env,
                                tracking_sender=tracking_sender,
                                partial_result_queue=partial_result_queue,
                            )
                        except code_action.StopActionRunWithResult as stop:
                            if action_exec_info.partial_result_type is None:
                                raise
                            _check_separate_result_type(
                                action_def.name,
                                action_exec_info.result_type,
                                stop.result,
                                source="stop carried",
                            )
                            stops.append(stop.result)
                            handler_results.append(None)
                            continue
                        handler_results.append(handler_result)

                    explicit_results = [r for r in handler_results if r is not None]
                    handler_used_direct_sends = tracking_sender.has_sent

                    if explicit_results:
                        # Handler returned a final result — use it directly.
                        for result in explicit_results:
                            if action_result is None:
                                action_result = result
                            else:
                                action_result.update(result)
                        if send_partial_results:
                            await _flush_streaming_partials(
                                action_def.name, action_exec_info.partial_result_type
                            )
                    elif handler_used_direct_sends:
                        # Handler sent results directly via partial_result_sender.send().
                        # Flush any buffered streaming sends, and surface the
                        # accumulated result either way so return_code reflects it.
                        logger.trace(
                            f"R{run_id} | Handler used direct sends, skipping scheduler"
                        )
                        if send_partial_results:
                            logger.trace(
                                f"R{run_id} | all subresults are ready, send them"
                            )
                            await _flush_streaming_partials(
                                action_def.name, action_exec_info.partial_result_type
                            )
                        action_result = tracking_sender.accumulated
                    else:
                        # Classic scheduler path.
                        if not isinstance(
                            run_context_instance,
                            code_action.RunActionWithPartialResultsContext,
                        ):
                            raise ActionFailedException(
                                f"Action '{action_def.name}' uses iterable payload but run context does not provide partial_result_scheduler"
                            )
                        scheduler = run_context_instance.partial_result_scheduler

                        parts = [part async for part in payload]
                        subresults_tasks: list[asyncio.Task] = []
                        logger.trace(
                            "R{run_id} | Run subresult coros {exec_type} {partials} partial results".format(
                                run_id=run_id,
                                exec_type=(
                                    "concurrently"
                                    if execute_handlers_concurrently
                                    else "sequentially"
                                ),
                                partials="with" if send_partial_results else "without",
                            )
                        )
                        er_wal.emit_run_event(
                            runner_context.wal_writer,
                            event_type=er_wal.ErWalEventType.HANDLER_PARTS_STARTED,
                            wal_run_id=wal_run_id or "",
                            action_name=action_def.name,
                            project_path=runner_context.project.dir_path,
                            trigger=meta.trigger,
                            dev_env=meta.dev_env,
                            payload={"run_id": run_id, "part_count": len(parts)},
                        )
                        er_telemetry.add_span_event(
                            "handler.parts_started",
                            {"run_id": run_id, "part_count": len(parts)},
                        )
                        parts_start_time = time.time_ns()
                        try:
                            async with asyncio.TaskGroup() as tg:
                                for part in parts:
                                    if part not in scheduler.coroutines_by_key:
                                        logger.warning(
                                            f"R{run_id} | No coroutines scheduled for part {part} "
                                            f"of action '{action_def.name}', skipping"
                                        )
                                        continue
                                    part_coros = scheduler.coroutines_by_key[part]
                                    del scheduler.coroutines_by_key[part]
                                    if execute_handlers_concurrently:
                                        coro = run_subresult_coros_concurrently(
                                            part_coros,
                                            send_partial_results,
                                            partial_result_token,
                                            partial_result_sender,
                                            action_def.name,
                                            run_id,
                                            runner_context=runner_context,
                                            partial_result_queue=partial_result_queue,
                                            tracking_sender=tracking_sender,
                                            wal_run_id=wal_run_id,
                                            trigger=meta.trigger,
                                            dev_env=meta.dev_env,
                                        )
                                    else:
                                        coro = run_subresult_coros_sequentially(
                                            part_coros,
                                            send_partial_results,
                                            partial_result_token,
                                            partial_result_sender,
                                            action_def.name,
                                            run_id,
                                            runner_context=runner_context,
                                            partial_result_queue=partial_result_queue,
                                            tracking_sender=tracking_sender,
                                            wal_run_id=wal_run_id,
                                            trigger=meta.trigger,
                                            dev_env=meta.dev_env,
                                        )
                                    subresult_task = tg.create_task(coro)
                                    subresults_tasks.append(subresult_task)
                        except ExceptionGroup as eg:
                            all_cancelled, message = _classify_exception_group(eg)
                            if all_cancelled:
                                raise ActionCancelledException(
                                    f"Running action handlers of '{action_def.name}' was cancelled"
                                    f"(Run {run_id}): {message}"
                                ) from eg
                            raise ActionFailedException(
                                f"Running action handlers of '{action_def.name}' failed(Run {run_id}): {message}."
                                " See ER logs for more details"
                            ) from eg
                        er_wal.emit_run_event(
                            runner_context.wal_writer,
                            event_type=er_wal.ErWalEventType.HANDLER_PARTS_COMPLETED,
                            wal_run_id=wal_run_id or "",
                            action_name=action_def.name,
                            project_path=runner_context.project.dir_path,
                            trigger=meta.trigger,
                            dev_env=meta.dev_env,
                            payload={
                                "run_id": run_id,
                                "part_count": len(parts),
                                "duration_ms": (time.time_ns() - parts_start_time)
                                / 1_000_000,
                            },
                        )
                        er_telemetry.add_span_event(
                            "handler.parts_completed",
                            {
                                "run_id": run_id,
                                "part_count": len(parts),
                                "duration_ms": (time.time_ns() - parts_start_time)
                                / 1_000_000,
                            },
                        )

                        if send_partial_results:
                            # all subresults are ready
                            logger.trace(
                                f"R{run_id} | all subresults are ready, send them"
                            )
                            await _flush_streaming_partials(
                                action_def.name, action_exec_info.partial_result_type
                            )
                        for subresult_task in subresults_tasks:
                            result = subresult_task.result()
                            if result is not None:
                                if action_result is None:
                                    action_result = result
                                else:
                                    action_result.update(result)
                else:
                    # action payload not iterable, just execute handlers on the whole payload
                    if execute_handlers_concurrently:
                        handlers_tasks: list[asyncio.Task] = []
                        try:
                            async with asyncio.TaskGroup() as tg:
                                for handler in action_def.handlers:
                                    handler_task = tg.create_task(
                                        execute_action_handler(
                                            action_name=action_def.name,
                                            handler=handler,
                                            payload=payload,
                                            run_context=run_context_instance,
                                            run_id=run_id,
                                            action_cache=action_cache,
                                            action_exec_info=action_exec_info,
                                            runner_context=runner_context,
                                            partial_result_token=partial_result_token,
                                            wal_run_id=wal_run_id,
                                            traceparent=traceparent,
                                            trigger=meta.trigger,
                                            dev_env=meta.dev_env,
                                            tracking_sender=tracking_sender,
                                            partial_result_queue=partial_result_queue,
                                        )
                                    )
                                    handlers_tasks.append(handler_task)
                        except ExceptionGroup as eg:
                            if action_exec_info.partial_result_type is not None:
                                # A stop inside the group is an outcome, not a
                                # failure: siblings cancelled by the group are its
                                # consequence (ADR-0189). Anything else fails the run.
                                leaves = _flatten_exception_group(eg)
                                stop_values = [
                                    leaf.result
                                    for leaf in leaves
                                    if isinstance(
                                        leaf,
                                        code_action.StopActionRunWithResult,
                                    )
                                ]
                                others = [
                                    leaf
                                    for leaf in leaves
                                    if not isinstance(
                                        leaf,
                                        code_action.StopActionRunWithResult,
                                    )
                                    and not _is_cancellation(leaf)
                                ]
                                if not stop_values or others:
                                    all_cancelled, message = _classify_exception_group(
                                        eg
                                    )
                                    if all_cancelled:
                                        raise ActionCancelledException(
                                            f"Running action handlers of '{action_def.name}' was cancelled"
                                            f"(Run {run_id}): {message}"
                                        ) from eg
                                    raise ActionFailedException(
                                        f"Running action handlers of '{action_def.name}' failed"
                                        f"(Run {run_id}): {message}. See ER logs for more details"
                                    ) from eg
                                for stop_value in stop_values:
                                    _check_separate_result_type(
                                        action_def.name,
                                        action_exec_info.result_type,
                                        stop_value,
                                        source="stop carried",
                                    )
                                    stops.append(stop_value)
                            else:
                                all_cancelled, message = _classify_exception_group(eg)
                                if all_cancelled:
                                    raise ActionCancelledException(
                                        f"Running action handlers of '{action_def.name}' was cancelled"
                                        f"(Run {run_id}): {message}"
                                    ) from eg
                                raise ActionFailedException(
                                    f"Running action handlers of '{action_def.name}' failed"
                                    f"(Run {run_id}): {message}. See ER logs for more details"
                                ) from eg

                        for handler, handler_task in zip(
                            action_def.handlers, handlers_tasks, strict=False
                        ):
                            if action_exec_info.partial_result_type is not None:
                                if handler_task.cancelled():
                                    # Cancelled as the stop's consequence; the
                                    # outcome carries the stop, not this task.
                                    continue
                                if isinstance(
                                    handler_task.exception(),
                                    code_action.StopActionRunWithResult,
                                ):
                                    # Recorded from the group above.
                                    continue
                            coro_result = handler_task.result()
                            if coro_result is not None:
                                if action_result is None:
                                    action_result = coro_result
                                else:
                                    action_result.update(coro_result)
                    else:
                        for handler in action_def.handlers:
                            try:
                                handler_result = await execute_action_handler(
                                    action_name=action_def.name,
                                    handler=handler,
                                    payload=payload,
                                    run_context=run_context_instance,
                                    run_id=run_id,
                                    action_cache=action_cache,
                                    action_exec_info=action_exec_info,
                                    runner_context=runner_context,
                                    partial_result_token=partial_result_token,
                                    wal_run_id=wal_run_id,
                                    traceparent=traceparent,
                                    trigger=meta.trigger,
                                    dev_env=meta.dev_env,
                                    tracking_sender=tracking_sender,
                                    partial_result_queue=partial_result_queue,
                                )
                            except code_action.StopActionRunWithResult as stop:
                                if action_exec_info.partial_result_type is None:
                                    raise
                                _check_separate_result_type(
                                    action_def.name,
                                    action_exec_info.result_type,
                                    stop.result,
                                    source="stop carried",
                                )
                                stops.append(stop.result)
                                continue
                            except ActionFailedException:
                                raise

                            if handler_result is not None:
                                if action_result is None:
                                    action_result = handler_result
                                    # Aliases run_context_info._current_result to this same
                                    # object (no copy) — see the else branch below.
                                    run_context_info.update(action_result)
                                else:
                                    # No run_context_info.update() call here: it already
                                    # aliases action_result (set above), so mutating
                                    # action_result in place is visible through
                                    # run_context_info.current_result automatically. Calling
                                    # update() again would merge action_result into itself,
                                    # doubling every value it already accumulated.
                                    action_result.update(handler_result)

                            # Flush partial results sent by this handler immediately so
                            # sequential handlers stream results one-by-one rather than
                            # buffering all of them until the 300 ms debounce fires.
                            if send_partial_results and tracking_sender.has_sent:
                                await _flush_streaming_partials(
                                    action_def.name,
                                    action_exec_info.partial_result_type,
                                )

                    # Surface results sent via run_context.partial_result_sender.send()
                    # -- these are not captured by handler return values but must
                    # contribute to the final result, whether the caller streams or not.
                    if (
                        tracking_sender.has_sent
                        and tracking_sender.accumulated is not None
                    ):
                        if action_result is None:
                            action_result = tracking_sender.accumulated
                        else:
                            action_result.update(tracking_sender.accumulated)
                    # Flush partial results sent via partial_result_sender.send() in
                    # streaming mode. Without this flush, scheduled sends are delayed
                    # 300 ms and arrive after the WM has already ended the stream.
                    if send_partial_results and tracking_sender.has_sent:
                        await _flush_streaming_partials(
                            action_def.name, action_exec_info.partial_result_type
                        )
            if action_exec_info.partial_result_type is not None:
                # Decide the outcome now so the sink below folds into
                # the final value — the stop value or the join — and
                # never into a partial.
                separate_outcome = _decide_separate_outcome(
                    action_def.name, stops, action_result
                )
                if separate_outcome.result is not None:
                    action_result = separate_outcome.result
        finally:
            # A partial sent by a handler that then raised would otherwise wait out
            # the 300 ms debounce and race the error response to the WM. Flush it
            # here, guarded: the wired sender runs handler-authored serialization,
            # and the unwired default raises by construction — a flush failure must
            # never replace the exception already unwinding.
            if send_partial_results and tracking_sender.has_sent:
                try:
                    await partial_result_sender.send_all_immediately()
                except Exception:
                    logger.exception("Flushing partial results on exit failed")
            # Fold the run's sink into the result before the sink is unbound,
            # through merge_coverage (never a list concat), so the sink union is the
            # same merge rule as the update() join. On the exception path the
            # partial result is discarded anyway; folding it is harmless.
            if isinstance(action_result, code_action.RunActionResult):
                coverage_sink.fold_into(action_result)
            coverage_sink.unbind(_sink_token)
            if context_out is not None and isinstance(
                run_context_instance, code_action.RunActionContext
            ):
                context_out.context = _serialize_context(run_context_instance)
            # exit run context
            try:
                await run_context_instance.__aexit__(None, None, None)
            except Exception as exception:
                raise ActionFailedException(
                    f"Failed to exit run context of action {action_def.name}(Run {run_id}): {exception!s}."
                    + " See ER logs for more details"
                ) from exception

    end_time = time.time_ns()
    duration = (end_time - start_time) / 1_000_000
    logger.trace(
        f"R{run_id} | Run action end '{action_def.name}', duration: {duration}ms"
    )

    if separate_outcome is not None:
        return separate_outcome

    if partial_result_token is not None and tracking_sender.has_sent:
        er_wal.emit_run_event(
            runner_context.wal_writer,
            event_type=er_wal.ErWalEventType.PARTIAL_RESULT_FINAL_SENT,
            wal_run_id=wal_run_id,
            action_name=action_def.name,
            project_path=runner_context.project.dir_path,
            trigger=meta.trigger,
            dev_env=meta.dev_env,
            payload={"run_id": run_id},
        )
        er_telemetry.add_span_event("partial_result.final_sent", {"run_id": run_id})

    # if partial results were sent, `action_result` may be None
    if action_result is not None and not isinstance(
        action_result, code_action.RunActionResult
    ):
        logger.error(
            f"R{run_id} | Unexpected result type: {type(action_result).__name__}"
        )
        raise ActionFailedException(
            f"Unexpected result type: {type(action_result).__name__}"
        )

    if partial_result_queue is not None and action_result is not None:
        await partial_result_queue.put(action_result)
        return None

    return action_result


def _separate_run_action_response(
    outcome: SeparateRunOutcome,
    result_formats: list[typing.Literal["json", "string"]],
) -> schemas.RunActionResponse:
    """Reply payload for a separate-type ``actions/run`` run.

    ``resultByFormat`` holds the final value in the requested formats for a
    stop or a returned join — including ``json`` for a stop — and is empty
    for ``"none"``. The WM decides ``"none"``; the ER never
    fails it here.
    """
    if outcome.kind == "none" or outcome.result is None:
        return schemas.RunActionResponse(
            return_code=code_action.RunReturnCode.SUCCESS.value,
            result_by_format={},
            separate_partial_type=True,
            final_outcome="none",
        )
    formatted = action_result_to_run_action_response(outcome.result, result_formats)
    return schemas.RunActionResponse(
        return_code=formatted.return_code,
        result_by_format=formatted.result_by_format or {},
        separate_partial_type=True,
        final_outcome=outcome.kind,
    )


def _separate_run_handlers_response(
    options: schemas.RunActionOptions,
    context_out: _ContextOut,
    outcome: SeparateRunOutcome,
) -> schemas.RunHandlersResponse:
    """Reply payload for a separate-type ``actions/runHandlers`` segment.

    ``result`` carries the final value's json for chaining — or the seed the
    segment was given when handlers returned nothing — and is empty for
    ``"none"``.
    """
    if outcome.kind == "none" or outcome.result is None:
        return schemas.RunHandlersResponse(
            return_code=code_action.RunReturnCode.SUCCESS.value,
            result={},
            result_by_format={},
            context=context_out.context,
            separate_partial_type=True,
            final_outcome="none",
        )
    formatted = action_result_to_run_action_response(
        outcome.result, options.result_formats
    )
    return schemas.RunHandlersResponse(
        return_code=formatted.return_code,
        result=_converter.unstructure(outcome.result),
        result_by_format=formatted.result_by_format or {},
        context=context_out.context,
        separate_partial_type=True,
        final_outcome=outcome.kind,
    )


async def run_action_raw(
    request: schemas.RunActionRequest,
    options: schemas.RunActionOptions,
    runner_context: context.RunnerContext,
    ledger_out: list[delegation_ledger.DelegationLedger] | None = None,
) -> schemas.RunActionResponse:
    global last_run_id
    run_id = last_run_id
    last_run_id += 1
    logger.trace(
        f"Run action '{request.action_name}', run id: {run_id}, partial result token: {options.partial_result_token}"
    )

    project_def = runner_context.project

    try:
        action = project_def.actions[request.action_name]
    except KeyError as exception:
        logger.error(f"R{run_id} | Action {request.action_name} not found")
        raise ActionFailedException(
            f"R{run_id} | Action {request.action_name} not found"
        ) from exception

    # A matrixed action's declaration holds one copy of each handler per
    # interpreter variant, and `actions/run` names only the action. Execute
    # only this ER's variant so the others do not multiply the result.
    current_env = global_state.env_name
    if current_env != "":
        filtered_handlers = [
            handler
            for handler in action.handlers
            if handler.env is None or handler.env == current_env
        ]
        if len(filtered_handlers) == 0:
            raise ActionFailedException(
                f"R{run_id} | Action {request.action_name} has no handlers bound to env '{current_env}' in this runner"
            )
        action = domain.ActionDeclaration(
            name=action.name,
            config=action.config,
            handlers=filtered_handlers,
            source=action.source,
        )

    action_name = request.action_name

    try:
        action_cache = runner_context.action_cache_by_name[action_name]
    except KeyError:
        action_cache = domain.ActionCache()
        runner_context.action_cache_by_name[action_name] = action_cache

    if action_cache.exec_info is not None:
        action_exec_info = action_cache.exec_info
    else:
        action_exec_info = create_action_exec_info(action)
        action_cache.exec_info = action_exec_info

    payload: code_action.RunActionPayload | None = None
    if action_exec_info.payload_type is not None:
        payload = _structure_payload(
            action_name, request.params, action_exec_info.payload_type
        )

    # `run_id` is taken in this function by the ER's own per-run log counter, so
    # the WM's identifier keeps the name it is emitted under. They are different
    # things: one is local and sequential, this one is the WM's handle on the
    # whole logical run, and `RunActionMeta.wal_run_id` is where handlers see it.
    wal_run_id = getattr(options, "run_id", None)
    if not isinstance(wal_run_id, str) or wal_run_id.strip() == "":
        raise ActionFailedException("Missing required run_id in run options")

    traceparent = getattr(options, "traceparent", None)

    meta = dataclasses.replace(options.meta, wal_run_id=wal_run_id)

    _check_partial_type_check(action, action_exec_info, options.partial_type_check)

    er_wal.emit_run_event(
        runner_context.wal_writer,
        event_type=er_wal.ErWalEventType.RUN_DISPATCHED,
        wal_run_id=wal_run_id,
        action_name=request.action_name,
        project_path=runner_context.project.dir_path,
        trigger=options.meta.trigger,
        dev_env=options.meta.dev_env,
        payload={"run_id": run_id},
    )
    er_telemetry.add_span_event("run.dispatched", {"run_id": run_id})

    caller_kwargs: code_action.CallerRunContextKwargs | None = None
    if (
        options.caller_kwargs is not None
        and action_exec_info.run_context_type is not None
    ):
        kwargs_type = _find_caller_kwargs_type(action_exec_info.run_context_type)
        if kwargs_type is not None:
            caller_kwargs = _restore_caller_kwargs(options.caller_kwargs, kwargs_type)
        else:
            logger.warning(
                "callerKwargs received but run context has no caller_kwargs parameter — ignoring"
            )

    action_result = await run_action(
        action_def=action,
        payload=payload,
        meta=meta,
        runner_context=runner_context,
        partial_result_token=options.partial_result_token,
        progress_token=options.progress_token,
        run_id=run_id,
        caller_kwargs=caller_kwargs,
        traceparent=traceparent,
        result_formats=options.result_formats,
        ledger_out=ledger_out,
    )
    if isinstance(action_result, SeparateRunOutcome):
        return _separate_run_action_response(action_result, options.result_formats)

    response = action_result_to_run_action_response(
        action_result, options.result_formats
    )
    return response


def action_result_to_run_action_response(
    action_result: code_action.RunActionResult | None,
    asked_result_formats: list[typing.Literal["json", "string"]],
) -> schemas.RunActionResponse:
    result_by_format: dict[str, dict[str, typing.Any] | str] = {}
    run_return_code = code_action.RunReturnCode.SUCCESS
    if isinstance(action_result, code_action.RunActionResult):
        run_return_code = action_result.return_code
        for asked_result_format in asked_result_formats:
            if asked_result_format == "json":
                result_by_format["json"] = _converter.unstructure(action_result)
            elif asked_result_format == "string":
                result_text = action_result.to_text()
                # Append the bounded unhandled block around to_text() at the
                # ER sites that hold the typed result. Omitted when clean.
                unhandled_block = coverage_sink.render_unhandled_block(
                    action_result.unhandled
                )
                if isinstance(result_text, textstyler.StyledText):
                    if unhandled_block:
                        result_text.append(unhandled_block)
                    result_by_format["styled_text_json"] = result_text.to_json()
                else:
                    result_by_format["string"] = (
                        result_text + unhandled_block
                        if unhandled_block
                        else result_text
                    )
            else:
                raise ActionFailedException(
                    f"Unsupported result format: {asked_result_format}"
                )
    return schemas.RunActionResponse(
        result_by_format=result_by_format,
        return_code=run_return_code.value,
    )


async def run_handlers_raw(
    request: schemas.RunHandlersRequest,
    options: schemas.RunActionOptions,
    runner_context: context.RunnerContext,
    ledger_out: list[delegation_ledger.DelegationLedger] | None = None,
) -> schemas.RunHandlersResponse:
    """Execute a named subset of an action's handlers for multi-env orchestration.

    Seeds context.current_result from request.previous_result before the first
    handler runs, so sequential handlers across env boundaries see a continuous
    result chain.  Returns both the raw serialized result (for chaining) and
    formatted output (populated only when options.result_formats is non-empty).
    """
    global last_run_id
    run_id = last_run_id
    last_run_id += 1

    project_def = runner_context.project

    try:
        action = project_def.actions[request.action_name]
    except KeyError as exc:
        raise ActionFailedException(
            f"R{run_id} | Action {request.action_name} not found"
        ) from exc

    try:
        action_cache = runner_context.action_cache_by_name[request.action_name]
    except KeyError:
        action_cache = domain.ActionCache()
        runner_context.action_cache_by_name[request.action_name] = action_cache

    if action_cache.exec_info is None:
        action_cache.exec_info = create_action_exec_info(action)
    action_exec_info = action_cache.exec_info

    # Build a filtered ActionDeclaration containing only the requested handlers,
    # in the order specified by handler_names (preserves WM segment ordering).
    handler_names_ordered = request.handler_names
    handlers_by_name = {h.name: h for h in action.handlers}
    filtered_handlers = [
        handlers_by_name[name]
        for name in handler_names_ordered
        if name in handlers_by_name
    ]
    filtered_action = domain.ActionDeclaration(
        name=action.name,
        config=action.config,
        handlers=filtered_handlers,
        source=action.source,
    )

    # Reconstruct the previous segment's result so handlers see a continuous
    # context.current_result across the env boundary.
    initial_result: code_action.RunActionResult | None = None
    if request.previous_result is not None and action_exec_info.result_type is not None:
        try:
            initial_result = _converter.structure(
                request.previous_result, action_exec_info.result_type
            )
        except Exception as exc:
            logger.warning(
                f"R{run_id} | Could not reconstruct previous_result for "
                f"{request.action_name}: {exc}. Handlers will see no prior context."
            )

    # Build payload from params.
    payload: code_action.RunActionPayload | None = None
    if action_exec_info.payload_type is not None and request.params:
        payload = _structure_payload(
            request.action_name, request.params, action_exec_info.payload_type
        )

    # `run_id` is taken in this function by the ER's own per-run log counter, so
    # the WM's identifier keeps the name it is emitted under. They are different
    # things: one is local and sequential, this one is the WM's handle on the
    # whole logical run, and `RunActionMeta.wal_run_id` is where handlers see it.
    wal_run_id = getattr(options, "run_id", None)
    if not isinstance(wal_run_id, str) or wal_run_id.strip() == "":
        raise ActionFailedException("Missing required run_id in run options")

    traceparent = getattr(options, "traceparent", None)

    meta = dataclasses.replace(options.meta, wal_run_id=wal_run_id)

    run_context_type = action_exec_info.run_context_type
    caller_kwargs: code_action.CallerRunContextKwargs | None = None
    if request.caller_kwargs is not None and run_context_type is not None:
        kwargs_type = _find_caller_kwargs_type(run_context_type)
        if kwargs_type is not None:
            caller_kwargs = _restore_caller_kwargs(request.caller_kwargs, kwargs_type)
        else:
            logger.warning(
                "callerKwargs received but run context has no caller_kwargs parameter — ignoring"
            )

    ctx_out = _ContextOut()
    _check_partial_type_check(
        filtered_action, action_exec_info, options.partial_type_check
    )
    action_result = await run_action(
        action_def=filtered_action,
        payload=payload,
        meta=meta,
        runner_context=runner_context,
        partial_result_token=options.partial_result_token,
        progress_token=options.progress_token,
        run_id=run_id,
        initial_result=initial_result,
        previous_context=request.previous_context,
        context_out=ctx_out,
        caller_kwargs=caller_kwargs,
        traceparent=traceparent,
        result_formats=options.result_formats,
        ledger_out=ledger_out,
    )
    if isinstance(action_result, SeparateRunOutcome):
        return _separate_run_handlers_response(options, ctx_out, action_result)

    # Raw serialized result for chaining to the next segment.
    raw_result: dict = (
        _converter.unstructure(action_result) if action_result is not None else {}
    )

    # Formatted result — only populated when the caller requests formats.
    formatted = action_result_to_run_action_response(
        action_result, options.result_formats
    )
    result_by_format: dict = formatted.result_by_format or {}

    return schemas.RunHandlersResponse(
        return_code=formatted.return_code,
        result=raw_result,
        result_by_format=result_by_format,
        context=ctx_out.context,
    )


def create_action_exec_info(action: domain.ActionDeclaration) -> domain.ActionExecInfo:
    try:
        action_type_def = run_utils.import_module_member_by_source_str(action.source)
    except ModuleNotFoundError as e:
        raise er_errors.PackageNotInstalledError(e.name or str(e)) from e
    except Exception as e:
        logger.error(f"Error importing action type: {e}")
        raise

    if not issubclass(action_type_def, code_action.Action):
        raise Exception(
            "Action class expected to be a subclass of finecode_extension_api.code_action.Action"
        )

    typed_action_type_def = typing.cast(
        type[code_action.Action[typing.Any, typing.Any, typing.Any]],
        action_type_def,
    )

    payload_type = typed_action_type_def.PAYLOAD_TYPE
    run_context_type = typed_action_type_def.RUN_CONTEXT_TYPE
    result_type = typed_action_type_def.RESULT_TYPE
    handler_execution = typed_action_type_def.HANDLER_EXECUTION

    partial_result_type = typed_action_type_def.PARTIAL_RESULT_TYPE
    _validate_separate_partial_type(
        action,
        typed_action_type_def,
        partial_result_type,
        result_type,
        run_context_type,
    )

    action_exec_info = domain.ActionExecInfo(
        payload_type=payload_type,
        run_context_type=run_context_type,
        result_type=result_type,
        handler_execution=handler_execution,
        partial_result_type=partial_result_type,
    )
    return action_exec_info


def _type_name(value: typing.Any) -> str:
    if isinstance(value, type):
        return f"{value.__module__}.{value.__qualname__}"
    return repr(value)


def _partial_type_defining_class(action_type: type) -> type | None:
    for klass in action_type.__mro__:
        if "PARTIAL_RESULT_TYPE" in klass.__dict__:
            return klass
    return None


def _validate_separate_partial_type(
    action: domain.ActionDeclaration,
    action_type: type,
    partial_result_type: typing.Any,
    result_type: typing.Any,
    run_context_type: typing.Any,
) -> None:
    parent_action_type = getattr(action_type, "PARENT_ACTION", None)
    has_parent = parent_action_type is not None
    parent_effective: typing.Any = None
    if (
        has_parent
        and isinstance(parent_action_type, type)
        and issubclass(parent_action_type, code_action.Action)
    ):
        parent_effective = parent_action_type.PARTIAL_RESULT_TYPE
    involves_separate = partial_result_type is not None or parent_effective is not None
    if has_parent and involves_separate:
        both = partial_result_type is not None and parent_effective is not None
        subclass_ok = (
            both
            and isinstance(partial_result_type, type)
            and isinstance(parent_effective, type)
            and issubclass(partial_result_type, parent_effective)
        )
        if not subclass_ok:
            defining = _partial_type_defining_class(action_type)
            defining_name = _type_name(defining) if defining is not None else "unknown"
            parent_defining = (
                _partial_type_defining_class(parent_action_type)
                if isinstance(parent_action_type, type)
                else None
            )
            parent_defining_name = (
                _type_name(parent_defining)
                if parent_defining is not None
                else "unknown"
            )
            raise ActionFailedException(
                f"Action '{action.source}' has incompatible PARTIAL_RESULT_TYPE: "
                f"child {_type_name(partial_result_type)} (defined in {defining_name}) "
                f"is not a subclass of parent {_type_name(parent_effective)} "
                f"(defined in {parent_defining_name})"
            )
    if partial_result_type is None:
        return
    action_name = action.source
    type_name = _type_name(partial_result_type)
    if not isinstance(partial_result_type, type):
        raise ActionFailedException(
            f"Action '{action_name}' declares invalid PARTIAL_RESULT_TYPE {type_name}: "
            "must be a dataclass subclassing RunActionPartialResult"
        )
    if "__dataclass_fields__" not in partial_result_type.__dict__ or not issubclass(
        partial_result_type, code_action.RunActionPartialResult
    ):
        raise ActionFailedException(
            f"Action '{action_name}' declares invalid PARTIAL_RESULT_TYPE {type_name}: "
            "must be a dataclass subclassing RunActionPartialResult"
        )
    if issubclass(partial_result_type, code_action.RunActionResult):
        raise ActionFailedException(
            f"Action '{action_name}' declares invalid PARTIAL_RESULT_TYPE {type_name}: "
            "must not subclass RunActionResult"
        )
    if isinstance(result_type, type) and issubclass(
        result_type, code_action.RunActionPartialResult
    ):
        raise ActionFailedException(
            f"Action '{action_name}' has invalid RESULT_TYPE {_type_name(result_type)}: "
            "RESULT_TYPE must not subclass RunActionPartialResult"
        )
    defines_update = False
    for klass in partial_result_type.__mro__:
        if klass is code_action.RunActionPartialResult:
            break
        if "update" in klass.__dict__:
            defines_update = True
            break
    if not defines_update:
        raise ActionFailedException(
            f"Action '{action_name}' declares PARTIAL_RESULT_TYPE {type_name} "
            "without an update() implementation"
        )
    if isinstance(run_context_type, type) and issubclass(
        run_context_type, code_action.RunActionWithPartialResultsContext
    ):
        raise ActionFailedException(
            f"Action '{action_name}' with separate PARTIAL_RESULT_TYPE {type_name} "
            "must not use RunActionWithPartialResultsContext"
        )


async def resolve_func_args_with_di(
    func: typing.Callable,
    registry: Registry,
    known_args: dict[str, typing.Callable[[typing.Any], typing.Any]] | None = None,
    params_to_ignore: list[str] | None = None,
) -> dict[str, typing.Any]:
    func_parameters = inspect.signature(func).parameters
    func_annotations = inspect.get_annotations(func, eval_str=True)
    args: dict[str, typing.Any] = {}
    for param_name in func_parameters:
        # default object constructor(__init__) has signature
        # __init__(self, *args, **kwargs)
        # args and kwargs have no annotation and should not be filled by DI resolver.
        # Ignore them.
        if (
            params_to_ignore is not None and param_name in params_to_ignore
        ) or func_parameters[param_name].kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        elif known_args is not None and param_name in known_args:
            param_type = func_annotations[param_name]
            # value in known args is a callable factory to instantiate param value
            args[param_name] = known_args[param_name](param_type)
        else:
            param_type = func_annotations[param_name]
            try:
                param_value = await di_resolver.get_service_instance(
                    param_type, registry
                )
            except ServiceNotFoundError as error:
                raise ActionFailedException(
                    f"Service not registered: {param_type}. "
                    "Check that the extension providing this service has a "
                    "registered activator and its entry points are installed."
                ) from error
            args[param_name] = param_value

    return args


def _get_handler_raw_config(
    handler: domain.ActionHandlerDeclaration,
    runner_context: context.RunnerContext,
) -> dict[str, typing.Any]:
    handler_global_config = runner_context.project.action_handler_configs.get(
        handler.source, None
    )
    handler_raw_config = {}
    if handler_global_config is not None:
        handler_raw_config = handler_global_config
    if handler_raw_config == {}:
        # still empty, just assign
        handler_raw_config = handler.config
    else:
        # not empty anymore, deep merge
        handler_config_merger.merge(handler_raw_config, handler.config)
    return handler_raw_config


def _format_validation_error(exception: cattrs.BaseValidationError) -> str:
    """Render a cattrs validation error as the list of concrete problems.

    ``str()`` on these only reports the outer group ("... (1 sub-exception)"),
    which names the type being structured but not what was actually wrong with
    it. ``transform_error`` flattens the group into per-field messages such as
    ``required field missing @ $[0].upload_url``.
    """
    return "; ".join(cattrs.transform_error(exception))


async def ensure_handler_instantiated(
    handler: domain.ActionHandlerDeclaration,
    handler_cache: domain.ActionHandlerCache,
    action_exec_info: domain.ActionExecInfo,
    runner_context: context.RunnerContext,
) -> None:
    """Ensure handler is instantiated and initialized, populating handler_cache.

    If handler is already instantiated (handler_cache.instance is not None), this is
    a no-op. Otherwise, imports the handler class, resolves DI, instantiates it,
    calls on_initialize lifecycle hook if present, and caches the result.
    """
    if handler_cache.instance is not None:
        return

    handler_raw_config = _get_handler_raw_config(handler, runner_context)

    logger.trace(f"Load action handler {handler.name}")
    try:
        action_handler = run_utils.import_module_member_by_source_str(handler.source)
    except ImportError as error:
        logger.error(
            f"Source of action handler {handler.name} '{handler.source}'"
            " could not be imported"
        )
        logger.error(error)
        raise ActionFailedException(
            f"Import of action handler '{handler.name}' failed: "
            f"{handler.source}: {error}"
        ) from error

    def get_handler_config(param_type):
        try:
            return _converter.structure(handler_raw_config, param_type)
        # BaseValidationError, not ClassValidationError: a malformed entry in a
        # list- or dict-typed config field raises IterableValidationError, which
        # is a sibling of ClassValidationError rather than a subclass. Catching
        # only the latter let those escape as an uncaught exception instead of a
        # readable config error.
        except cattrs.BaseValidationError as exception:
            raise ActionFailedException(
                _format_validation_error(exception)
            ) from exception

    def get_process_executor(param_type):
        return action_exec_info.process_executor

    exec_info = domain.ActionHandlerExecInfo()
    # save immediately in context to be able to shutdown it if the first execution
    # is interrupted by stopping ER
    handler_cache.exec_info = exec_info
    if inspect.isclass(action_handler):
        args = await resolve_func_args_with_di(
            func=action_handler.__init__,
            known_args={
                "config": get_handler_config,
                "process_executor": get_process_executor,
            },
            params_to_ignore=["self"],
            registry=runner_context.di_registry,
        )

        if "lifecycle" in args:
            exec_info.lifecycle = args["lifecycle"]

        handler_instance = action_handler(**args)
        handler_cache.instance = handler_instance

        service_instances = [
            instance
            for instance in args.values()
            if isinstance(instance, service.Service)
        ]
        handler_cache.used_services = service_instances
        for service_instance in service_instances:
            if service_instance not in runner_context.running_services:
                runner_context.running_services[service_instance] = (
                    domain.RunningServiceInfo(used_by=[])
                )

            runner_context.running_services[service_instance].used_by.append(
                handler_instance
            )

    else:
        # handler is a plain function, not a class — nothing to instantiate
        handler_cache.exec_info = exec_info
        exec_info.status = domain.ActionHandlerExecInfoStatus.INITIALIZED
        return

    if (
        exec_info.lifecycle is not None
        and exec_info.lifecycle.on_initialize_callable is not None
    ):
        logger.trace(f"Initialize {handler.name} action handler")
        try:
            initialize_callable_result = exec_info.lifecycle.on_initialize_callable()
            if inspect.isawaitable(initialize_callable_result):
                await initialize_callable_result
        except Exception as e:
            logger.error(f"Failed to initialize action handler {handler.name}: {e}")
            raise ActionFailedException(
                f"Initialisation of action handler '{handler.name}' failed: {e}"
            ) from e

    exec_info.status = domain.ActionHandlerExecInfoStatus.INITIALIZED


async def execute_action_handler(
    action_name: str,
    handler: domain.ActionHandlerDeclaration,
    payload: code_action.RunActionPayload | None,
    run_context: code_action.RunActionContext | AsyncPlaceholderContext,
    run_id: int,
    action_exec_info: domain.ActionExecInfo,
    action_cache: domain.ActionCache,
    runner_context: context.RunnerContext,
    partial_result_token: int | str | None = None,
    wal_run_id: str | None = None,
    traceparent: str | None = None,
    trigger: str = "unknown",
    dev_env: str = "unknown",
    tracking_sender: _PartialResultAccumulator | None = None,
    partial_result_queue: asyncio.Queue | None = None,
) -> code_action.RunActionResult | None:
    logger.opt(lazy=True).trace(
        "R{run_id} | Run {name} payload={payload}",
        run_id=lambda: run_id,
        name=lambda: handler.name,
        payload=lambda: repr(payload),
    )
    if wal_run_id is not None:
        er_wal.emit_run_event(
            runner_context.wal_writer,
            event_type=er_wal.ErWalEventType.HANDLER_STARTED,
            wal_run_id=wal_run_id,
            action_name=action_name,
            project_path=runner_context.project.dir_path,
            trigger=trigger,
            dev_env=dev_env,
            payload={"run_id": run_id, "handler": handler.name},
        )
    er_telemetry.add_span_event(
        "handler.started", {"run_id": run_id, "handler": handler.name}
    )
    if handler.name in action_cache.handler_cache_by_name:
        handler_cache = action_cache.handler_cache_by_name[handler.name]
    else:
        handler_cache = domain.ActionHandlerCache()
        action_cache.handler_cache_by_name[handler.name] = handler_cache

    start_time = time.time_ns()
    execution_result: code_action.RunActionResult | None = None

    def get_run_payload(param_type):
        return payload

    def get_run_context(param_type):
        return run_context

    with er_telemetry.handler_span(
        handler.name, action_name, traceparent, trigger=trigger, dev_env=dev_env
    ):
        if handler_cache.instance is not None:
            handler_instance = handler_cache.instance
            handler_run_func = handler_instance.run
            # TODO: check status of exec_info?
            logger.trace(
                f"R{run_id} | Instance of action handler {handler.name} found in cache"
            )
        else:
            with er_telemetry.handler_initialize_span(handler.name, action_name):
                await ensure_handler_instantiated(
                    handler=handler,
                    handler_cache=handler_cache,
                    action_exec_info=action_exec_info,
                    runner_context=runner_context,
                )
            if handler_cache.instance is not None:
                handler_run_func = handler_cache.instance.run
            else:
                # handler is a plain function
                action_handler = run_utils.import_module_member_by_source_str(
                    handler.source
                )
                handler_run_func = action_handler

        # DI in `run` function is allowed only for action handlers in form of functions.
        # `run` in classes may not have additional parameters, constructor parameters should
        # be used instead. TODO: Validate?
        args = await resolve_func_args_with_di(
            func=handler_run_func,
            known_args={"payload": get_run_payload, "run_context": get_run_context},
            registry=runner_context.di_registry,
        )

        with er_telemetry.handler_metrics(handler.name, action_name):
            try:
                # TODO: cache parameters
                logger.trace(f"Call handler {handler.name}(run {run_id})")
                # there is also `inspect.iscoroutinefunction` but it cannot recognize coroutine
                # functions which are class methods. Use `isawaitable` on result instead.
                call_result = handler_run_func(**args)
                if inspect.isasyncgen(call_result):
                    if action_exec_info.partial_result_type is not None:
                        # Separate-type actions stream only explicit sends: folds
                        # of yielded values into a final result do not apply to
                        # them. Refuse before the first __anext__ so the body
                        # never runs and no partial is delivered.
                        await call_result.aclose()
                        raise ActionFailedException(
                            f"Action '{action_name}' handler '{handler.name}' is an async "
                            "generator, which separate partial result type "
                            f"{_type_name(action_exec_info.partial_result_type)} "
                            "does not support"
                        )
                    stream_result: code_action.RunActionResult | None = None
                    async for partial_result in call_result:
                        partial_result = typing.cast(
                            code_action.RunActionResult, partial_result
                        )
                        # Both paths below forward the partial to a caller — they differ only
                        # in transport.  partial_result_token sends to an LSP/MCP client via
                        # the WM notification channel; partial_result_queue delivers to a parent
                        # action handler that called run_action_iter().  These could be unified
                        # into a single PartialResultForwarder abstraction in the future.
                        if partial_result_token is not None:
                            if wal_run_id is not None and not tracking_sender.has_sent:
                                er_wal.emit_run_event(
                                    runner_context.wal_writer,
                                    event_type=er_wal.ErWalEventType.PARTIAL_RESULT_FIRST_SENT,
                                    wal_run_id=wal_run_id,
                                    action_name=action_name,
                                    project_path=runner_context.project.dir_path,
                                    trigger=trigger,
                                    dev_env=dev_env,
                                    payload={"run_id": run_id, "handler": handler.name},
                                )
                                er_telemetry.add_span_event(
                                    "partial_result.first_sent",
                                    {"run_id": run_id, "handler": handler.name},
                                )
                                tracking_sender.has_sent = True
                            await partial_result_sender.schedule_sending(
                                partial_result_token,
                                partial_result,
                                tracking_sender.result_formats,
                            )
                        if partial_result_queue is not None:
                            await partial_result_queue.put(partial_result)
                        if stream_result is None:
                            stream_result = typing.cast(
                                code_action.RunActionResult,
                                _converter.structure(
                                    _converter.unstructure(partial_result),
                                    type(partial_result),
                                ),
                            )
                        else:
                            stream_result.update(partial_result)
                    if partial_result_token is not None:
                        await _flush_streaming_partials(
                            action_name, action_exec_info.partial_result_type
                        )
                        execution_result = stream_result
                    elif partial_result_queue is not None:
                        execution_result = (
                            None  # each partial already forwarded to queue
                        )
                    else:
                        execution_result = stream_result
                elif inspect.isawaitable(call_result):
                    handler_result = await call_result
                    if action_exec_info.partial_result_type is not None:
                        # Send tracking is per handler for separate-type runs:
                        # every handler's return counts in the join, whether or
                        # not any handler sent.
                        _check_separate_returned_value(
                            action_name,
                            action_exec_info.result_type,
                            handler.name,
                            handler_result,
                        )
                        execution_result = handler_result
                    elif tracking_sender is not None and tracking_sender.has_sent:
                        # Do not flush here: let the caller flush at the right time.
                        # For concurrent handlers, flushing per-handler causes duplicate
                        # partial-result notifications (each handler's task flushes before
                        # the others have accumulated their results).  The caller flushes
                        # once after all concurrent handlers complete, or after each
                        # sequential handler via the sequential loop.
                        execution_result = None
                    else:
                        execution_result = handler_result
                else:
                    if action_exec_info.partial_result_type is not None:
                        _check_separate_returned_value(
                            action_name,
                            action_exec_info.result_type,
                            handler.name,
                            call_result,
                        )
                    execution_result = call_result
            except Exception as exception:
                if isinstance(exception, code_action.StopActionRunWithResult):
                    if action_exec_info.partial_result_type is not None:
                        # Separate-type stops stay raw: run_action collects them
                        # into the outcome instead of rendering a hard-coded
                        # ["string"] response here.
                        raise
                    action_result = exception.result
                    response = action_result_to_run_action_response(
                        action_result, ["string"]
                    )
                    raise StopWithResponse(response=response) from exception

                is_cancelled = False
                if _is_cancellation(exception):
                    is_cancelled = True
                    error_str = getattr(exception, "message", None) or str(exception)
                elif _is_known_failure(exception):
                    error_str = exception.message
                elif isinstance(exception, BaseExceptionGroup):
                    is_cancelled, error_str = _classify_exception_group(exception)
                else:
                    logger.error("Unhandled exception in action handler:")
                    error_str = str(exception)
                    logger.exception(exception)
                if wal_run_id is not None:
                    er_wal.emit_run_event(
                        runner_context.wal_writer,
                        event_type=er_wal.ErWalEventType.HANDLER_FAILED,
                        wal_run_id=wal_run_id,
                        action_name=action_name,
                        project_path=runner_context.project.dir_path,
                        trigger=trigger,
                        dev_env=dev_env,
                        payload={
                            "run_id": run_id,
                            "handler": handler.name,
                            "error": error_str,
                        },
                    )
                if is_cancelled:
                    logger.debug(
                        f"R{run_id} | Action handler '{handler.name}' was cancelled: {error_str}"
                    )
                    er_telemetry.add_span_event(
                        "handler.cancelled",
                        {"run_id": run_id, "handler": handler.name, "error": error_str},
                    )
                    raise ActionCancelledException(
                        f"Running action handler '{handler.name}' was cancelled(Run {run_id}): {error_str}"
                    ) from exception
                else:
                    er_telemetry.add_span_event(
                        "handler.failed",
                        {"run_id": run_id, "handler": handler.name, "error": error_str},
                    )
                    raise ActionFailedException(
                        f"Running action handler '{handler.name}' failed(Run {run_id}): {error_str}"
                    ) from exception

    end_time = time.time_ns()
    duration = (end_time - start_time) / 1_000_000
    logger.trace(
        f"R{run_id} | End of execution of action handler {handler.name}"
        f" on {str(payload)[:100]}..., duration: {duration}ms"
    )
    if wal_run_id is not None:
        er_wal.emit_run_event(
            runner_context.wal_writer,
            event_type=er_wal.ErWalEventType.HANDLER_COMPLETED,
            wal_run_id=wal_run_id,
            action_name=action_name,
            project_path=runner_context.project.dir_path,
            trigger=trigger,
            dev_env=dev_env,
            payload={
                "run_id": run_id,
                "handler": handler.name,
                "duration_ms": duration,
            },
        )
    er_telemetry.add_span_event(
        "handler.completed",
        {"run_id": run_id, "handler": handler.name, "duration_ms": duration},
    )
    return execution_result


async def run_subresult_coros_concurrently(
    coros: list[collections.abc.Coroutine],
    send_partial_results: bool,
    partial_result_token: int | str | None,
    partial_result_sender: partial_result_sender_module.PartialResultSender,
    action_name: str,
    run_id: int,
    runner_context: context.RunnerContext,
    partial_result_queue: asyncio.Queue | None = None,
    tracking_sender: _PartialResultAccumulator | None = None,
    wal_run_id: str | None = None,
    trigger: str = "unknown",
    dev_env: str = "unknown",
) -> code_action.RunActionResult | None:
    coros_tasks: list[asyncio.Task] = []
    try:
        async with asyncio.TaskGroup() as tg:
            for coro in coros:
                coro_task = tg.create_task(coro)
                coros_tasks.append(coro_task)
    except ExceptionGroup as eg:
        all_cancelled, message = _classify_exception_group(eg)
        if all_cancelled:
            raise ActionCancelledException(
                f"Concurrent running action handlers of '{action_name}' was cancelled"
                f"(Run {run_id}): {message}"
            ) from eg
        raise ActionFailedException(
            f"Concurrent running action handlers of '{action_name}' failed(Run {run_id}): {message}"
        ) from eg

    action_subresult: code_action.RunActionResult | None = None
    for coro_task in coros_tasks:
        coro_result = coro_task.result()
        if coro_result is not None:
            if action_subresult is None:
                # copy the first result because all further subresults will be merged
                # in it and result from action handler must stay immutable (e.g. it can
                # reference to cache)
                action_subresult_type = type(coro_result)
                action_subresult_dict = dataclasses.asdict(coro_result)
                action_subresult = typing.cast(
                    code_action.RunActionResult,
                    _converter.structure(action_subresult_dict, action_subresult_type),
                )
            else:
                action_subresult.update(coro_result)

    if partial_result_queue is not None:
        if action_subresult is not None:
            # Queue side (scheduler path): each per-part result is a
            # separate serialization point with no final object behind it.
            coverage_sink.fold_into(action_subresult)
        await partial_result_queue.put(action_subresult)
        return None
    elif send_partial_results:
        if action_subresult is None:
            return None
        if (
            tracking_sender is not None
            and wal_run_id is not None
            and not tracking_sender.has_sent
        ):
            er_wal.emit_run_event(
                runner_context.wal_writer,
                event_type=er_wal.ErWalEventType.PARTIAL_RESULT_FIRST_SENT,
                wal_run_id=wal_run_id,
                action_name=action_name,
                project_path=runner_context.project.dir_path,
                trigger=trigger,
                dev_env=dev_env,
                payload={"run_id": run_id},
            )
            er_telemetry.add_span_event("partial_result.first_sent", {"run_id": run_id})
            tracking_sender.has_sent = True
        assert partial_result_token is not None
        await partial_result_sender.schedule_sending(
            partial_result_token,
            action_subresult,
            tracking_sender.result_formats if tracking_sender is not None else None,
        )
        return action_subresult
    else:
        return action_subresult


async def run_subresult_coros_sequentially(
    coros: list[collections.abc.Coroutine],
    send_partial_results: bool,
    partial_result_token: int | str | None,
    partial_result_sender: partial_result_sender_module.PartialResultSender,
    action_name: str,
    run_id: int,
    runner_context: context.RunnerContext,
    partial_result_queue: asyncio.Queue | None = None,
    tracking_sender: _PartialResultAccumulator | None = None,
    wal_run_id: str | None = None,
    trigger: str = "unknown",
    dev_env: str = "unknown",
) -> code_action.RunActionResult | None:
    action_subresult: code_action.RunActionResult | None = None
    for coro in coros:
        try:
            coro_result = await coro
        except Exception as e:
            if _is_cancellation(e):
                error_str = getattr(e, "message", None) or str(e)
                raise ActionCancelledException(
                    f"Running action handlers of '{action_name}' was cancelled"
                    f"(Run {run_id}): {error_str}"
                ) from e
            if not _is_known_failure(e):
                logger.error(
                    f"Unhandled exception in subresult coroutine({action_name}, run {run_id}):"
                )
                logger.exception(e)
            raise ActionFailedException(
                f"Running action handlers of '{action_name}' failed(Run {run_id}): {e}"
            ) from e

        if coro_result is not None:
            if action_subresult is None:
                action_subresult = coro_result
            else:
                action_subresult.update(coro_result)

    if partial_result_queue is not None:
        if action_subresult is not None:
            # Queue side (scheduler path): each per-part result is a
            # separate serialization point with no final object behind it.
            coverage_sink.fold_into(action_subresult)
        await partial_result_queue.put(action_subresult)
        return None
    elif send_partial_results:
        if action_subresult is None:
            return None
        if (
            tracking_sender is not None
            and wal_run_id is not None
            and not tracking_sender.has_sent
        ):
            er_wal.emit_run_event(
                runner_context.wal_writer,
                event_type=er_wal.ErWalEventType.PARTIAL_RESULT_FIRST_SENT,
                wal_run_id=wal_run_id,
                action_name=action_name,
                project_path=runner_context.project.dir_path,
                trigger=trigger,
                dev_env=dev_env,
                payload={"run_id": run_id},
            )
            er_telemetry.add_span_event("partial_result.first_sent", {"run_id": run_id})
            tracking_sender.has_sent = True
        assert partial_result_token is not None
        await partial_result_sender.schedule_sending(
            partial_result_token,
            action_subresult,
            tracking_sender.result_formats if tracking_sender is not None else None,
        )
        return action_subresult
    else:
        return action_subresult
