"""run_python_mutation_tests subaction: python binding of the shared contract.

The subaction carries no Python-specific shape: it reuses the parent's
payload, context and result types so the generic dispatcher can route to it
without knowing the language. This pins the binding (language key, parent
link, shared types) that routing depends on.
"""

from __future__ import annotations

from fine_test import (
    RunMutationTestsAction,
    RunMutationTestsRunContext,
    RunMutationTestsRunPayload,
    RunMutationTestsRunResult,
)

from fine_python_lang import RunPythonMutationTestsAction


def test_run_python_mutation_tests_declares_python_parent() -> None:
    """The Python subaction binds the shared mutation contract to `python`.

    A wrong language key would route Python files elsewhere; a different
    parent would detach it from the dispatcher; divergent types would break
    result merging.
    """
    assert RunPythonMutationTestsAction.LANGUAGE == "python"
    assert RunPythonMutationTestsAction.PARENT_ACTION is RunMutationTestsAction
    assert RunPythonMutationTestsAction.PAYLOAD_TYPE is RunMutationTestsRunPayload
    assert RunPythonMutationTestsAction.RUN_CONTEXT_TYPE is RunMutationTestsRunContext
    assert RunPythonMutationTestsAction.RESULT_TYPE is RunMutationTestsRunResult
