# docs: docs/concepts.md, docs/guides/creating-extension.md
from __future__ import annotations

import collections.abc
import contextlib
import dataclasses
import enum
import functools
import itertools
import typing
from typing import ClassVar, Generic, Protocol, TypeVar

from finecode_extension_api import partialresultscheduler, textstyler
from finecode_extension_api.resource_uri import ResourceUri


@dataclasses.dataclass
class ActionHandlerConfig: ...


@dataclasses.dataclass
class RunActionPayload: ...


@dataclasses.dataclass
class CallerRunContextKwargs:
    """Base class for caller-provided run context parameters.

    When a parent action delegates to a child action and needs to pass runtime
    state (e.g. a shared file editor session), it defines a concrete subclass
    of ``CallerRunContextKwargs`` with typed fields for those values.  The child
    action's ``RunActionContext`` declares a constructor parameter
    ``caller_kwargs: MyCallerRunContextKwargs | None = None`` to receive them.

    This separates **caller-provided** parameters (passed explicitly through
    ``IActionRunner.run_action(caller_kwargs=...)``) from
    **DI-resolved** parameters (injected automatically by the framework).

    See :doc:`docs/guides/designing-actions` for the full pattern.
    """

    def serialize(self) -> dict | None:
        """Serialize for cross-env transport. Return None to use default.

        Override this method when the default unstructuring is not sufficient
        (e.g. the state contains custom classes).
        """
        return None

    @classmethod
    def from_serialized(cls, data: dict) -> CallerRunContextKwargs:
        """Reconstruct from a serialized dict.

        Override this method when the default unstructuring is not sufficient
        (e.g. the state contains custom classes).
        """
        raise NotImplementedError


class RunActionTrigger(enum.StrEnum):
    USER = "user"
    SYSTEM = "system"
    SCHEDULED = "scheduled"
    UNKNOWN = "unknown"


class DevEnv(enum.StrEnum):
    IDE = "ide"
    CLI = "cli"
    AI = "ai"
    GIT_HOOK = "git_hook"
    CI = "ci"


@dataclasses.dataclass
class RunActionMeta:
    trigger: RunActionTrigger
    dev_env: DevEnv
    wal_run_id: str = ""
    orchestration_depth: int = 0  # incremented at each cross-boundary hop


class RunReturnCode(enum.IntEnum):
    SUCCESS = 0
    ERROR = 1


class CoverageStatus(enum.StrEnum):
    NO_SUBACTIONS = "no_subactions"
    NO_LANGUAGE_DETECTED = "no_language_detected"
    NO_SUBACTION_FOR_LANGUAGE = "no_subaction_for_language"
    ABSORBED = "absorbed"
    """A bridge handled the degradation itself and suppressed this miss (D-10).
    Outranks every miss, so the join suppresses it wherever the two meet —
    including across nesting and serialization."""
    HANDLED = "handled"
    """Retracts a sibling handler's miss. **No code in FineCode emits this**
    (D-4); it exists so the join stays sound if a catch-all handler is ever
    registered beside a dispatcher."""


_COVERAGE_RANK = {
    CoverageStatus.NO_SUBACTIONS: 1,
    CoverageStatus.NO_LANGUAGE_DETECTED: 2,
    CoverageStatus.NO_SUBACTION_FOR_LANGUAGE: 3,
    CoverageStatus.ABSORBED: 4,
    CoverageStatus.HANDLED: 5,
}  # Named "coverage" rather than "miss": it ranks two non-misses.


@dataclasses.dataclass(frozen=True)
class ItemCoverage:
    status: CoverageStatus
    item: ResourceUri | None = None
    """The input this is about. ``None`` means the call as a whole. Typed
    absence, not a sentinel (ADR-0088)."""
    detail: str = ""
    """Diagnosis: the detected language, the parent action name. Ties on
    ``status`` resolve by lexicographic minimum of this field, so the join
    stays total."""


def merge_coverage(
    *lists: collections.abc.Iterable[ItemCoverage],
) -> list[ItemCoverage]:
    """Join several coverage lists into one, rank-maximum entry per item.

    Deduplication is by ``item``; a duplicate ``(item, status, detail)``
    triple collapses to one entry. This is the *only* merge rule coverage
    has: the join installed into ``update()``, the sink union, and the
    recursive ``unhandled`` read all go through it. It is what keeps a
    per-yield deposit O(misses) rather than O(partials x misses).
    """
    best_by_item: dict[ResourceUri | None, ItemCoverage] = {}
    for entry in itertools.chain.from_iterable(lists):
        current = best_by_item.get(entry.item)
        if current is None:
            best_by_item[entry.item] = entry
            continue
        rank = _COVERAGE_RANK[entry.status]
        current_rank = _COVERAGE_RANK[current.status]
        if rank > current_rank or (
            rank == current_rank and entry.detail < current.detail
        ):
            best_by_item[entry.item] = entry
    return list(best_by_item.values())


def unmatched_coverage(
    file_uris: collections.abc.Iterable[ResourceUri],
    files_by_lang: collections.abc.Mapping[str, collections.abc.Sequence[ResourceUri]],
    registered_langs: collections.abc.Iterable[str],
) -> list[ItemCoverage]:
    """Miss entries for the *file_uris* no registered language subaction covered.

    The classification needs the grouping action's buckets: a file in a
    recognised bucket with no registered subaction is
    ``NO_SUBACTION_FOR_LANGUAGE`` (the bucket name is the diagnosis), a file
    in no bucket at all is ``NO_LANGUAGE_DETECTED``. Relies on the grouping
    handlers treating ``langs`` as advisory so an unregistered language still
    appears in its own bucket.
    """
    registered = set(registered_langs)
    lang_by_file: dict[ResourceUri, str] = {
        file_uri: lang
        for lang, file_uris in files_by_lang.items()
        for file_uri in file_uris
    }
    coverage: list[ItemCoverage] = []
    for uri in file_uris:
        detected = lang_by_file.get(uri)
        if detected is None:
            coverage.append(
                ItemCoverage(status=CoverageStatus.NO_LANGUAGE_DETECTED, item=uri)
            )
        elif detected not in registered:
            coverage.append(
                ItemCoverage(
                    status=CoverageStatus.NO_SUBACTION_FOR_LANGUAGE,
                    item=uri,
                    detail=detected,
                )
            )
    return coverage


def _with_coverage_join(
    update: typing.Callable[..., typing.Any],
) -> typing.Callable[..., typing.Any]:
    """Wrap an author's ``update()`` so the coverage join runs before it does.

    Installed by ``RunActionResult.__init_subclass__``. The join running
    *before* the author's body is what makes it survive a type-mismatch early
    return: an author can no longer discard a type-mismatched result's
    coverage wholesale, because coverage is type-independent metadata about
    dispatch, not domain data.
    """

    @functools.wraps(update)
    def wrapped(self: RunActionResult, other: RunActionResult) -> typing.Any:
        self.coverage = merge_coverage(self.coverage, other.coverage)
        return update(self, other)

    wrapped.__coverage_joined__ = True  # type: ignore[attr-defined]
    return wrapped


@dataclasses.dataclass
class RunActionResult:
    coverage: list[ItemCoverage] = dataclasses.field(default_factory=list, kw_only=True)

    def __init_subclass__(cls, **kwargs) -> None:
        """Wrap a subclass's own ``update()`` so every merge joins coverage.

        Fires inside ``type.__new__``, i.e. when the class body completes —
        before ``@dataclasses.dataclass`` is applied to the subclass. That is
        benign: the dataclass decorator generates ``__init__``/``__repr__``/
        ``__eq__`` and never ``update``.

        ``cls.__dict__.get("update")`` is evaluated once, at class creation:
        a class that gains an ``update`` afterwards (monkeypatching) is never
        wrapped. A subclass that defines no ``update()`` of its own inherits
        the wrapped one from its parent and still joins, without double
        wrapping (the ``__coverage_joined__`` marker makes re-wrapping a no-op).
        """
        super().__init_subclass__(**kwargs)
        own = cls.__dict__.get("update")
        if own is not None and not getattr(own, "__coverage_joined__", False):
            cls.update = _with_coverage_join(own)  # type: ignore[method-assign]

    def update(self, other: RunActionResult) -> None:
        """Merge ``other`` into ``self``.

        Merge scope is always a single project: partial-result streaming
        inside one action call, or delegated sub-action results consumed
        by a parent handler within the same project. Cross-project
        aggregation is handled at the WM API boundary, not here — see
        ADR-0017.
        """
        raise NotImplementedError()

    @property
    def unhandled(self) -> list[ItemCoverage]:
        """Entries whose status ranks **below ABSORBED** — i.e. live misses only.

        Not "everything that is not HANDLED": suppressing an absorbed miss by
        *replacing* it with an ``ABSORBED`` entry under the rank-max join
        means a not-HANDLED predicate would resurface exactly what absorption
        removed, so ``ABSORBED`` is never a rendered reason.

        Joins across nested results on read, so it is not O(1).
        """
        merged = _collect_coverage(self, set())
        return [
            entry
            for entry in merged
            if _COVERAGE_RANK[entry.status] < _COVERAGE_RANK[CoverageStatus.ABSORBED]
        ]

    def to_text(self) -> str | textstyler.StyledText:
        return str(self)

    @property
    def return_code(self) -> RunReturnCode:
        return RunReturnCode.SUCCESS


@dataclasses.dataclass
class RunActionPartialResult:
    """Base class for an action's separate partial-result type."""

    def update(self, other: RunActionPartialResult) -> None:
        """Merge ``other`` into ``self``."""
        raise NotImplementedError()

    def to_text(self) -> str | textstyler.StyledText:
        return str(self)


def _iter_nested_results(
    value: typing.Any,
) -> collections.abc.Iterator[RunActionResult]:
    """Yield every ``RunActionResult`` reachable through ``value``'s fields."""
    if isinstance(value, RunActionResult):
        yield value
    elif isinstance(value, (list, tuple)):
        for element in value:
            yield from _iter_nested_results(element)
    elif isinstance(value, dict):
        for element in value.values():
            yield from _iter_nested_results(element)


def _collect_coverage(result: RunActionResult, seen: set[int]) -> list[ItemCoverage]:
    """Join ``result``'s own coverage with every nested result's.

    Joins across nesting levels via ``merge_coverage`` rather than
    concatenating — otherwise the rank-max never runs across levels and
    absorption could not suppress a miss recorded deeper in the tree. The
    ``seen`` set keeps the walk from re-reading the same object twice.
    """
    if id(result) in seen:
        return []
    seen.add(id(result))
    merged: list[ItemCoverage] = list(result.coverage)
    for field in dataclasses.fields(result):
        for nested in _iter_nested_results(getattr(result, field.name)):
            merged = merge_coverage(merged, _collect_coverage(nested, seen))
    return merged


RunPayloadType = TypeVar("RunPayloadType", bound=RunActionPayload, covariant=True)
RunResultType = TypeVar("RunResultType", bound=RunActionResult, covariant=True)


class RunContextInfoProvider:
    """
    Owned by the action runner, passed to RunActionContext.
    """

    def __init__(self, is_concurrent_execution: bool) -> None:
        self._current_result: RunActionResult | None = None
        self.is_concurrent_execution: bool = is_concurrent_execution

    @property
    def current_result(self) -> RunActionResult | None:
        """
        Access accumulated result from previously completed handlers.
        Only available in sequential execution mode.

        NOTE: it's highly discouraged to change the object, use it as readonly object.
        """
        return self._current_result

    def update(self, result: RunActionResult) -> None:
        """Called by action runner after each handler completes."""
        if self._current_result is None:
            self._current_result = result
        else:
            self._current_result.update(result)


class PartialResultSender(typing.Protocol):
    """Handler-facing interface for sending partial results to the client."""

    async def send(self, result: RunActionResult | RunActionPartialResult) -> None: ...


class _NoOpPartialResultSender(PartialResultSender):
    async def send(self, result: RunActionResult | RunActionPartialResult) -> None:
        pass


_NOOP_SENDER = _NoOpPartialResultSender()


class ProgressSender(typing.Protocol):
    """Framework-internal interface for sending progress notifications."""

    async def begin(
        self,
        title: str,
        message: str | None = None,
        percentage: int | None = None,
        cancellable: bool = False,
        total: int | None = None,
    ) -> None: ...

    async def report(
        self,
        message: str | None = None,
        percentage: int | None = None,
    ) -> None: ...

    async def end(self, message: str | None = None) -> None: ...


class _NoOpProgressSender(ProgressSender):
    async def begin(
        self,
        title: str,
        message: str | None = None,
        percentage: int | None = None,
        cancellable: bool = False,
        total: int | None = None,
    ) -> None:
        pass

    async def report(
        self,
        message: str | None = None,
        percentage: int | None = None,
    ) -> None:
        pass

    async def end(self, message: str | None = None) -> None:
        pass


_NOOP_PROGRESS_SENDER = _NoOpProgressSender()


class ProgressContext:
    """Async context manager for reporting progress from handlers.

    Two methods serve different use cases:
    - ``advance(steps, message)`` — the common "N of M" pattern; auto-calculates percentage.
    - ``report(message, percentage)`` — freeform; for indeterminate progress or custom logic.
    """

    def __init__(
        self,
        sender: ProgressSender,
        title: str,
        *,
        total: int | None = None,
        cancellable: bool = False,
    ) -> None:
        self._sender = sender
        self._title = title
        self._total = total
        self._cancellable = cancellable
        self._completed = 0

    async def __aenter__(self) -> ProgressContext:
        if self._total is None:
            percentage = None
        elif self._total <= 0:
            percentage = 100
        else:
            percentage = 0
        await self._sender.begin(
            self._title,
            percentage=percentage,
            cancellable=self._cancellable,
            total=self._total,
        )
        return self

    async def __aexit__(self, *exc) -> bool:
        await self._sender.end()
        return False

    async def advance(self, steps: int = 1, message: str | None = None) -> None:
        """Step-based progress. Auto-calculates percentage from total."""
        self._completed += steps
        percentage = None
        if self._total is not None:
            if self._total <= 0:
                percentage = 100
            else:
                percentage = min(int(self._completed / self._total * 100), 100)
        await self._sender.report(message=message, percentage=percentage)

    async def report(
        self, message: str | None = None, percentage: int | None = None
    ) -> None:
        """Freeform progress. Caller controls the percentage directly."""
        await self._sender.report(message=message, percentage=percentage)


class DelegatedCallsOutcome(enum.StrEnum):
    """How the delegated calls of the handler's own action run ended."""

    STOPPED = "stopped"
    UNCONFIRMED = "unconfirmed"


class RunActionContext(typing.Generic[RunPayloadType]):
    # data object to save data between action steps(only during one run, after run data
    # is removed). Keep it simple, without business logic, just data storage, but you
    # still may initialize values in constructor using dependency injection if needed
    # to avoid handling in action cases when run context is not initialized and is
    # initialized already.

    STATE_TYPE: ClassVar[type | None] = None

    _delegated_calls_source: (
        collections.abc.Callable[[], DelegatedCallsOutcome] | None
    ) = None

    def __init__(
        self,
        run_id: int,
        initial_payload: RunPayloadType,
        meta: RunActionMeta,
        info_provider: RunContextInfoProvider,
        partial_result_sender: PartialResultSender = _NOOP_SENDER,
        progress_sender: ProgressSender = _NOOP_PROGRESS_SENDER,
    ) -> None:
        self.run_id = run_id
        self.initial_payload = initial_payload
        self.meta = meta
        self.exit_stack = contextlib.AsyncExitStack()
        self._info_provider = info_provider
        self.partial_result_sender = partial_result_sender
        self._progress_sender = progress_sender
        if self.STATE_TYPE is not None:
            self.state = self.STATE_TYPE()

    def delegated_calls_outcome(self) -> DelegatedCallsOutcome:
        """How the delegated calls of this handler's own action run ended.

        Synchronous; does no I/O and never raises. Returns ``STOPPED`` iff
        every delegated call of this run ended stopped; a pending call or one
        that ended unconfirmed reads ``UNCONFIRMED``; a run with no delegated
        call reads ``STOPPED``. Same-env child runs at any depth count in
        their caller's run; a still-running child counts as pending. A call
        counts in the run that is current in the task making it. Not counted:
        a call from a task that carries no run, and a call made after the run
        ended. A context the ER did not set up reads ``UNCONFIRMED``.
        """
        source = self._delegated_calls_source
        if source is None:
            return DelegatedCallsOutcome.UNCONFIRMED
        return source()

    def progress(
        self,
        title: str,
        *,
        total: int | None = None,
        cancellable: bool = False,
    ) -> ProgressContext:
        """Create a progress context manager for reporting progress to the client."""
        return ProgressContext(
            self._progress_sender, title, total=total, cancellable=cancellable
        )

    @property
    def current_result(self) -> RunActionResult | None:
        """
        Access accumulated result from previously completed handlers.
        Only available in sequential execution mode.

        NOTE: it's highly discouraged to change the object, use it as readonly object.
        """
        if self._info_provider.is_concurrent_execution:
            raise RuntimeError(
                "Cannot access current_result during concurrent handler execution. "
                "Results from other handlers are not reliably available in concurrent mode."
            )
        return self._info_provider.current_result

    def serialize_context(self) -> dict | None:
        """Override to customize context state serialization.

        By default the ER uses cattrs to unstructure the STATE_TYPE dataclass.
        Override this method when the default unstructuring is not sufficient
        (e.g. the state contains custom classes).
        """
        return None

    def restore_context(self, data: dict) -> None:
        """Override to customize context state deserialization.

        By default the ER uses cattrs to structure *data* into STATE_TYPE.
        Override this method when the default structuring is not sufficient.
        """

    async def init(self) -> None: ...

    async def __aenter__(self):
        await self.exit_stack.__aenter__()

        await self.init()

        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return await self.exit_stack.__aexit__(exc_type, exc_val, exc_tb)


RunContextType = TypeVar(
    "RunContextType", bound=RunActionContext[RunActionPayload], covariant=True
)


class RunActionWithPartialResultsContext(RunActionContext[RunPayloadType]):
    def __init__(
        self,
        run_id: int,
        initial_payload: RunPayloadType,
        meta: RunActionMeta,
        info_provider: RunContextInfoProvider,
        partial_result_sender: PartialResultSender = _NOOP_SENDER,
        progress_sender: ProgressSender = _NOOP_PROGRESS_SENDER,
    ) -> None:
        super().__init__(
            run_id=run_id,
            initial_payload=initial_payload,
            meta=meta,
            info_provider=info_provider,
            partial_result_sender=partial_result_sender,
            progress_sender=progress_sender,
        )
        self.partial_result_scheduler = partialresultscheduler.PartialResultScheduler()


class HandlerExecution(enum.Enum):
    SEQUENTIAL = "sequential"
    CONCURRENT = "concurrent"


class ActionScope(enum.StrEnum):
    PROJECT = "project"
    WORKSPACE = "workspace"


@dataclasses.dataclass
class ActionConfig: ...


class Action(Generic[RunPayloadType, RunContextType, RunResultType]):
    PAYLOAD_TYPE: type[RunActionPayload] = RunActionPayload
    RUN_CONTEXT_TYPE: type[RunActionContext[RunPayloadType]] = RunActionContext
    RESULT_TYPE: type[RunActionResult] = RunActionResult
    PARTIAL_RESULT_TYPE: ClassVar[type[RunActionPartialResult] | None] = None
    CONFIG_TYPE: type[ActionConfig] = ActionConfig
    LANGUAGE: ClassVar[str | None] = None
    PARENT_ACTION: ClassVar[type[Action] | None] = None
    SCOPE: ClassVar[ActionScope] = ActionScope.PROJECT
    HANDLER_EXECUTION: ClassVar[HandlerExecution] = HandlerExecution.SEQUENTIAL
    DESCRIPTION: ClassVar[str] = ""


class StopActionRunWithResult(Exception):
    def __init__(self, result: RunActionResult) -> None:
        self.result = result


class ActionFailedException(Exception):
    def __init__(self, message: str) -> None:
        self.message = message


class ActionCancelledException(Exception):
    """Raised by a handler to signal a benign, non-error abort of its own
    accord — the action did not fail, it was deliberately not completed.

    Distinct from LspRequestCancelledError (finecode_extension_api.interfaces.
    ilspclient), which is specifically for a downstream LSP server cancelling
    a request. Both are treated identically by the ER (both become a
    cancelled outcome, not a failure) — this class is for any handler that
    wants the same treatment for its own reasons, unrelated to LSP.

    Also distinct from the IDE/WM-client cancelling its own outstanding
    request via `$/cancelRequest` — that case never becomes a named
    exception at all; it is handled via real `asyncio.CancelledError`/task
    cancellation inside finecode_jsonrpc's transport layer.
    """

    def __init__(self, message: str) -> None:
        self.message = message


InitializeCallable = collections.abc.Callable[[], None]
ShutdownCallable = collections.abc.Callable[[], None]
ExitCallable = collections.abc.Callable[[], None]


class ActionHandlerLifecycle:
    def __init__(self) -> None:
        self.on_initialize_callable: InitializeCallable | None = None
        self.on_shutdown_callable: ShutdownCallable | None = None
        self.on_exit_callable: ExitCallable | None = None

    def on_initialize(self, callable: InitializeCallable) -> None:
        self.on_initialize_callable = callable

    def on_shutdown(self, callable: ShutdownCallable) -> None:
        self.on_shutdown_callable = callable

    def on_exit(self, callable: ExitCallable) -> None:
        self.on_exit_callable = callable


ActionHandlerConfigType = TypeVar(
    "ActionHandlerConfigType", bound=ActionHandlerConfig, covariant=True
)
ActionType = TypeVar(
    "ActionType",
    bound=Action[RunActionPayload, RunActionContext[RunActionPayload], RunActionResult],
    covariant=True,
)


PayloadTypeVar = TypeVar("PayloadTypeVar", bound=RunActionPayload)


class ActionHandler(Protocol[ActionType, ActionHandlerConfigType]):
    """
    **Action config**
    Configuration can be set in following places by priority:
    - project definition, e.g. pyproject.toml
    - workspace definition (if action is enabled in workspace definition)
    - preset or composable action, it depends where action comes from

    In action implementation there is no action config as such, because config
    definition includes default values.
    """

    async def run(
        self, payload: PayloadTypeVar, run_context: RunActionContext[PayloadTypeVar]
    ) -> RunActionResult:
        raise NotImplementedError()
