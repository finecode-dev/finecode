from fine_test.run_mutation_tests_action import RunMutationTestsAction
from fine_test.run_mutation_tests_action import (
    RunMutationTestsRunContext as RunPythonMutationTestsRunContext,
)
from fine_test.run_mutation_tests_action import (
    RunMutationTestsRunPayload as RunPythonMutationTestsRunPayload,
)
from fine_test.run_mutation_tests_action import (
    RunMutationTestsRunResult as RunPythonMutationTestsRunResult,
)
from finecode_extension_api import code_action

__all__ = [
    "RunPythonMutationTestsAction",
    "RunPythonMutationTestsRunContext",
    "RunPythonMutationTestsRunPayload",
    "RunPythonMutationTestsRunResult",
]


class RunPythonMutationTestsAction(
    code_action.Action[
        RunPythonMutationTestsRunPayload,
        RunPythonMutationTestsRunContext,
        RunPythonMutationTestsRunResult,
    ]
):
    """Run mutation testing on Python sources and report advice-only findings."""

    DESCRIPTION = (
        "Run mutation testing on Python sources and report advice-only findings."
    )
    PAYLOAD_TYPE = RunPythonMutationTestsRunPayload
    RUN_CONTEXT_TYPE = RunPythonMutationTestsRunContext
    RESULT_TYPE = RunPythonMutationTestsRunResult
    LANGUAGE = "python"
    PARENT_ACTION = RunMutationTestsAction
