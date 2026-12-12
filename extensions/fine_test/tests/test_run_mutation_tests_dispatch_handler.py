"""run_mutation_tests dispatch: routing, misses and the USER warning.

The dispatcher never mutates anything itself; it only routes. These tests pin
that an empty scope dispatches nothing, that a default scope reaches every
subaction unchanged, and that a file no subaction serves is reported as a
miss with an empty message list (so stale findings can be cleared) rather
than silently dropped.
"""

from __future__ import annotations

import pathlib
import typing

from fine_src_artifacts import group_src_artifact_files_by_lang_action
from finecode_extension_api import code_action
from finecode_extension_api.code_action import CoverageStatus, ItemCoverage
from finecode_extension_api.interfaces import iprojectactionrunner
from finecode_extension_api.resource_uri import ResourceUri, path_to_resource_uri

from fine_test import run_mutation_tests_action
from fine_test.run_mutation_tests_action import (
    RunMutationTestsRunPayload,
    RunMutationTestsRunResult,
)
from fine_test.run_mutation_tests_dispatch_handler import (
    RunMutationTestsDispatchHandler,
)

_PY_URI = path_to_resource_uri(pathlib.Path("/tmp/subject.py"))
_TOML_URI = path_to_resource_uri(pathlib.Path("/tmp/config.toml"))


class _FakeLogger:
    def debug(self, message: str) -> None: ...


class _FakeMessenger:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, message: str) -> None:
        self.warnings.append(message)

    def error(self, message: str) -> None: ...

    def info(self, message: str) -> None: ...


class _FakeActionRunner:
    """Serves canned subactions, grouping buckets and subaction results."""

    def __init__(
        self,
        subactions_by_lang: dict[str, iprojectactionrunner.ActionRef],
        files_by_lang: dict[str, list[ResourceUri]],
        subaction_results: list[RunMutationTestsRunResult] | None = None,
    ) -> None:
        self._subactions = subactions_by_lang
        self._files_by_lang = files_by_lang
        self._subaction_results = list(subaction_results or [])
        self.subaction_calls: list[ResourceUri | list[ResourceUri] | None] = []

    async def get_actions_for_parent(
        self, parent_action_type: type
    ) -> dict[str, iprojectactionrunner.ActionRef]:
        assert parent_action_type is run_mutation_tests_action.RunMutationTestsAction
        return self._subactions

    async def run_action(
        self,
        action_type: iprojectactionrunner.ActionRef,
        payload: typing.Any,
        meta: code_action.RunActionMeta,
        caller_kwargs: code_action.CallerRunContextKwargs | None = None,
    ) -> typing.Any:
        if isinstance(
            payload,
            group_src_artifact_files_by_lang_action.GroupSrcArtifactFilesByLangRunPayload,
        ):
            return group_src_artifact_files_by_lang_action.GroupSrcArtifactFilesByLangRunResult(
                files_by_lang=self._files_by_lang
            )
        self.subaction_calls.append(payload.file_paths)
        if self._subaction_results:
            return self._subaction_results.pop(0)
        return RunMutationTestsRunResult(messages={})


class _RunContextStub:
    def __init__(
        self, trigger: code_action.RunActionTrigger = code_action.RunActionTrigger.USER
    ) -> None:
        self.meta = code_action.RunActionMeta(
            trigger=trigger, dev_env=code_action.DevEnv.CLI
        )


def _handler(
    runner: _FakeActionRunner, messenger: _FakeMessenger | None = None
) -> tuple[RunMutationTestsDispatchHandler, _FakeMessenger]:
    messenger = messenger or _FakeMessenger()
    return (
        RunMutationTestsDispatchHandler(
            action_runner=typing.cast(
                iprojectactionrunner.IProjectActionRunner, runner
            ),
            logger=typing.cast(typing.Any, _FakeLogger()),
            user_messenger=typing.cast(
                typing.Any,
                messenger,
            ),
        ),
        messenger,
    )


async def test_none_file_paths_reaches_subaction_as_none() -> None:
    """A default scope must reach the language handler unmodified.

    ``None`` means "the handler's configured sources"; translating it to an
    empty or enumerated list would silently shrink the run.
    """
    runner = _FakeActionRunner(
        subactions_by_lang={"python": typing.cast(typing.Any, object())},
        files_by_lang={},
    )
    handler, _ = _handler(runner)
    await handler.run(
        payload=RunMutationTestsRunPayload(file_paths=None),
        run_context=typing.cast(typing.Any, _RunContextStub()),
    )
    assert runner.subaction_calls == [None]


async def test_empty_file_paths_dispatches_nothing() -> None:
    """An explicit empty scope short-circuits to an empty result.

    The dispatcher must not consult subactions at all: there is nothing to
    route, and even the grouping call would be wasted work.
    """
    runner = _FakeActionRunner(
        subactions_by_lang={"python": typing.cast(typing.Any, object())},
        files_by_lang={},
    )
    handler, _ = _handler(runner)
    result = await handler.run(
        payload=RunMutationTestsRunPayload(file_paths=[]),
        run_context=typing.cast(typing.Any, _RunContextStub()),
    )
    assert runner.subaction_calls == []
    assert result.messages == {}


async def test_unrouted_file_gets_coverage_miss() -> None:
    """A file no language subaction serves is a miss with empty messages.

    The empty message list lets callers clear stale findings for the file;
    the miss tells them the file was never handed to a mutation runner.
    """
    runner = _FakeActionRunner(
        subactions_by_lang={"python": typing.cast(typing.Any, object())},
        files_by_lang={"python": [_PY_URI], "toml": [_TOML_URI]},
    )
    handler, _ = _handler(runner)
    result = await handler.run(
        payload=RunMutationTestsRunPayload(file_paths=[_PY_URI, _TOML_URI]),
        run_context=typing.cast(typing.Any, _RunContextStub()),
    )
    assert result.messages[_TOML_URI] == []
    assert result.unhandled == [
        ItemCoverage(
            status=CoverageStatus.NO_SUBACTION_FOR_LANGUAGE,
            item=_TOML_URI,
            detail="toml",
        )
    ]


async def test_zero_routed_files_warns_only_under_user_trigger() -> None:
    """With nothing routed, the operator is warned on USER runs only.

    A system-triggered sweep routinely includes files outside any registered
    language; warning there would be noise, so it stays a debug log.
    """
    for trigger, expected_warnings in (
        (code_action.RunActionTrigger.USER, 1),
        (code_action.RunActionTrigger.SYSTEM, 0),
    ):
        runner = _FakeActionRunner(
            subactions_by_lang={"python": typing.cast(typing.Any, object())},
            files_by_lang={"toml": [_TOML_URI]},
        )
        handler, messenger = _handler(runner)
        result = await handler.run(
            payload=RunMutationTestsRunPayload(file_paths=[_TOML_URI]),
            run_context=typing.cast(typing.Any, _RunContextStub(trigger=trigger)),
        )
        assert result.messages[_TOML_URI] == []
        assert len(messenger.warnings) == expected_warnings


async def test_none_file_paths_without_subactions_fails() -> None:
    """A default scope with no language handler is a configuration error.

    There is no per-file miss to record against, so the run fails loudly and
    names the action the project must enable a handler for.
    """
    runner = _FakeActionRunner(subactions_by_lang={}, files_by_lang={})
    handler, _ = _handler(runner)
    try:
        await handler.run(
            payload=RunMutationTestsRunPayload(file_paths=None),
            run_context=typing.cast(typing.Any, _RunContextStub()),
        )
    except code_action.ActionFailedException as exc:
        assert "run_mutation_tests" in str(exc)
    else:
        raise AssertionError("expected ActionFailedException")
