# docs: docs/reference/actions.md
"""
run_mutation_tests action — opt-in mutation testing with advice-only findings.

Design decisions
----------------
**The payload distinguishes "handler defaults" from "nothing to do".**
    ``file_paths=None`` (the default) means the language handler's configured
    sources; ``file_paths=[]`` means nothing is in scope, so the handler
    returns an empty result without starting any tool. A plain list cannot
    express this without a sentinel, so this action needs its own payload type
    (R-202) rather than reusing ``DiagnosticFilesRunPayload``.

**The result reuses the diagnostics shape.**
    Findings are ``INFO`` diagnostics keyed by file URI, exactly like
    ``DiagnosticFilesRunResult``. No field is added, so result merging,
    display and partial-result handling work unchanged.
"""

from __future__ import annotations

import dataclasses

from fine_inspect_code.diagnostic_types import DiagnosticFilesRunResult
from finecode_extension_api import code_action
from finecode_extension_api.resource_uri import ResourceUri


@dataclasses.dataclass
class RunMutationTestsRunPayload(code_action.RunActionPayload):
    """Payload for running mutation tests."""

    file_paths: list[ResourceUri] | None = None
    """Files to mutate. None means the language handler's configured sources; [] means nothing to mutate, so the handler returns an empty result without starting any tool."""


@dataclasses.dataclass
class RunMutationTestsRunResult(DiagnosticFilesRunResult):
    """Result of running mutation tests: one INFO diagnostic per reported mutant."""


class RunMutationTestsRunContext(
    code_action.RunActionContext[RunMutationTestsRunPayload]
): ...


class RunMutationTestsAction(
    code_action.Action[
        RunMutationTestsRunPayload,
        RunMutationTestsRunContext,
        RunMutationTestsRunResult,
    ]
):
    """Run mutation testing and report advice-only findings.

    Each surviving mutant (code ``survived``) and each function no test covers
    (code ``no-tests``) is reported as one ``INFO`` diagnostic that never fails
    the run. Absence of a finding is not a guarantee: every mutation tool
    leaves some code unmutated, and untested code there stays silent. Each
    language handler documents what its tool skips.
    """

    DESCRIPTION = (
        "Run mutation testing and report advice-only findings. "
        "Each surviving mutant (code `survived`) and each function no test "
        "covers (code `no-tests`) is reported as one `INFO` diagnostic that "
        "never fails the run. Absence of a finding is not a guarantee: every "
        "mutation tool leaves some code unmutated, and untested code there "
        "stays silent. Each language handler documents what its tool skips."
    )
    PAYLOAD_TYPE = RunMutationTestsRunPayload
    RUN_CONTEXT_TYPE = RunMutationTestsRunContext
    RESULT_TYPE = RunMutationTestsRunResult
