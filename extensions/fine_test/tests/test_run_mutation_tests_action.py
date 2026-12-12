"""run_mutation_tests action contract: shape, severity, payload and scope notes."""

from __future__ import annotations

from fine_inspect_code.diagnostic_types import (
    Diagnostic,
    DiagnosticFilesRunResult,
    DiagnosticSeverity,
    Position,
    Range,
)
from finecode_extension_api import code_action
from finecode_extension_api.resource_uri import ResourceUri
from finecode_extension_runner._converter import converter

from fine_test import (
    RunMutationTestsAction,
    RunMutationTestsRunContext,
    RunMutationTestsRunPayload,
    RunMutationTestsRunResult,
)


def _info_diagnostic(code: str) -> Diagnostic:
    return Diagnostic(
        range=Range(
            start=Position(line=0, character=0), end=Position(line=0, character=1)
        ),
        message="mutant survived",
        code=code,
        source="mutmut",
        severity=DiagnosticSeverity.INFO,
    )


def test_run_mutation_tests_result_serializes_with_diagnostic_files_keys() -> None:
    """The mutation result stays wire-compatible with the diagnostics result.

    The WM keys results by file URI for this action family; an extra key would
    break result merging and display that assume the diagnostics shape.
    """
    result = RunMutationTestsRunResult(
        messages={ResourceUri("file:///proj/a.py"): [_info_diagnostic("survived")]}
    )
    wire = converter.unstructure(result)
    parent_wire = converter.unstructure(
        DiagnosticFilesRunResult(messages={ResourceUri("file:///proj/a.py"): []})
    )
    assert set(wire.keys()) == set(parent_wire.keys())
    revived = converter.structure(wire, RunMutationTestsRunResult)
    assert revived.messages == result.messages


def test_run_mutation_tests_result_with_info_findings_returns_success() -> None:
    """Survivor and untested findings are advice and never fail the run.

    Operators opt into mutation testing for signal, not gating; a failure exit
    would turn every surviving mutant into a broken build.
    """
    result = RunMutationTestsRunResult(
        messages={
            ResourceUri("file:///proj/a.py"): [
                _info_diagnostic("survived"),
                _info_diagnostic("no-tests"),
            ]
        }
    )
    assert result.return_code is code_action.RunReturnCode.SUCCESS


def test_run_mutation_tests_payload_file_paths_defaults_to_none() -> None:
    """Omitting file_paths means the handler's sources; [] means nothing to do.

    The distinction lets callers scope a run to the handler defaults without
    listing files, while an explicit empty list short-circuits to an empty
    result instead of mutating the world.
    """
    assert RunMutationTestsRunPayload().file_paths is None
    assert RunMutationTestsRunPayload(file_paths=[]).file_paths == []


def test_run_mutation_tests_description_states_absence() -> None:
    """The action description warns that silence is not a clean bill of health.

    Every mutation tool skips some constructs, so readers must learn from the
    action contract itself that missing findings can mean untested blind spots
    rather than well-tested code. Which constructs are skipped depends on the
    handler, so the action names none and points to the handler's docs.
    """
    description = RunMutationTestsAction.DESCRIPTION
    assert "not a guarantee" in description
    assert "handler documents" in description
    assert "@property" not in description


def test_run_mutation_tests_declares_project_scope_types() -> None:
    """The action binds the shared payload, context and result types.

    A mismatch here would route handler results into the wrong converter and
    surface as an unserializable run instead of a diagnostics report.
    """
    assert RunMutationTestsAction.PAYLOAD_TYPE is RunMutationTestsRunPayload
    assert RunMutationTestsAction.RUN_CONTEXT_TYPE is RunMutationTestsRunContext
    assert RunMutationTestsAction.RESULT_TYPE is RunMutationTestsRunResult
