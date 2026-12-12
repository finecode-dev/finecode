"""Dispatch ``run_mutation_tests`` to language-specific mutation subactions.

The dispatcher never mutates anything itself: it routes each input file to
the registered subaction for its language and merges the per-language
results. ``file_paths=None`` means every subaction runs once over its own
configured sources; ``file_paths=[]`` short-circuits to an empty result.
"""

from __future__ import annotations

import dataclasses

from fine_src_artifacts import group_src_artifact_files_by_lang_action
from finecode_extension_api import code_action
from finecode_extension_api.interfaces import (
    ilogger,
    iprojectactionrunner,
    iuser_messenger,
)
from finecode_extension_api.resource_uri import ResourceUri

from fine_test import run_mutation_tests_action
from fine_test.run_mutation_tests_action import (
    RunMutationTestsRunPayload,
    RunMutationTestsRunResult,
)


@dataclasses.dataclass
class RunMutationTestsDispatchHandlerConfig(code_action.ActionHandlerConfig): ...


class RunMutationTestsDispatchHandler(
    code_action.ActionHandler[
        run_mutation_tests_action.RunMutationTestsAction,
        RunMutationTestsDispatchHandlerConfig,
    ]
):
    """Route ``run_mutation_tests`` to one subaction per language, sequentially.

    Mutation runs are machine-intensive and share one work budget, so language
    subactions run one after another rather than concurrently: two mutation
    runs at once on one machine would compete for the same budget for no gain.
    """

    def __init__(
        self,
        action_runner: iprojectactionrunner.IProjectActionRunner,
        logger: ilogger.ILogger,
        user_messenger: iuser_messenger.IUserMessenger,
    ) -> None:
        self.action_runner = action_runner
        self.logger = logger
        self.user_messenger = user_messenger

    async def _run_subaction(
        self,
        subaction: iprojectactionrunner.ActionRef,
        file_paths: list[ResourceUri] | None,
        meta: code_action.RunActionMeta,
    ) -> RunMutationTestsRunResult:
        result = await self.action_runner.run_action(
            action_type=subaction,
            payload=RunMutationTestsRunPayload(file_paths=file_paths),
            meta=meta,
        )
        if not isinstance(result, RunMutationTestsRunResult):
            raise code_action.ActionFailedException(
                "RunMutationTestsDispatchHandler: subaction returned "
                f"{type(result).__name__}, expected RunMutationTestsRunResult"
            )
        return result

    async def run(
        self,
        payload: RunMutationTestsRunPayload,
        run_context: run_mutation_tests_action.RunMutationTestsRunContext,
    ) -> RunMutationTestsRunResult:
        if payload.file_paths is not None and not payload.file_paths:
            return RunMutationTestsRunResult(messages={})

        subactions_by_lang = await self.action_runner.get_actions_for_parent(
            run_mutation_tests_action.RunMutationTestsAction
        )

        if payload.file_paths is None:
            if not subactions_by_lang:
                raise code_action.ActionFailedException(
                    "RunMutationTestsDispatchHandler: no run_mutation_tests "
                    "language subactions registered"
                )
            merged = RunMutationTestsRunResult(messages={})
            for lang in sorted(subactions_by_lang):
                merged.update(
                    await self._run_subaction(
                        subactions_by_lang[lang], None, run_context.meta
                    )
                )
            return merged

        files_by_lang_result = await self.action_runner.run_action(
            action_type=iprojectactionrunner.ActionRef.from_type(
                group_src_artifact_files_by_lang_action.GroupSrcArtifactFilesByLangAction
            ),
            payload=group_src_artifact_files_by_lang_action.GroupSrcArtifactFilesByLangRunPayload(
                file_paths=payload.file_paths,
                langs=list(subactions_by_lang.keys()),
            ),
            meta=run_context.meta,
        )
        files_by_lang = files_by_lang_result.files_by_lang

        merged = RunMutationTestsRunResult(messages={})
        routed: set[ResourceUri] = set()
        for lang in sorted(files_by_lang):
            file_uris = files_by_lang[lang]
            if not file_uris or lang not in subactions_by_lang:
                continue
            merged.update(
                await self._run_subaction(
                    subactions_by_lang[lang], list(file_uris), run_context.meta
                )
            )
            routed.update(file_uris)

        unrouted = [uri for uri in payload.file_paths if uri not in routed]
        if unrouted:
            merged.update(
                RunMutationTestsRunResult(
                    messages={uri: [] for uri in unrouted},
                    coverage=code_action.unmatched_coverage(
                        file_uris=unrouted,
                        files_by_lang=files_by_lang,
                        registered_langs=subactions_by_lang.keys(),
                    ),
                )
            )
        if not routed:
            message = (
                "RunMutationTestsDispatchHandler: none of the requested files "
                "matched a registered mutation-testing language -- no mutants "
                f"will be run. file_paths={payload.file_paths}"
            )
            if run_context.meta.trigger == code_action.RunActionTrigger.USER:
                self.user_messenger.warning(message)
            else:
                self.logger.debug(message)
        return merged
