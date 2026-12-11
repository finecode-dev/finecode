from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sys
import tempfile
from pathlib import Path

from fine_test.run_tests_action import (
    RunTestsAction,
    RunTestsRunContext,
    RunTestsRunPayload,
    RunTestsRunResult,
    TestCaseResult,
    TestOutcome,
)
from fine_test.test_id import TestId
from finecode_extension_api import code_action
from finecode_extension_api.interfaces import (
    icommandrunner,
    ilogger,
    iprojectinfoprovider,
)
from finecode_extension_api.resource_uri import (
    ResourceUri,
    path_to_resource_uri,
    resource_uri_to_path,
)

from fine_python_pytest._default_targets import resolve_default_targets


@dataclasses.dataclass
class PytestRunTestsHandlerConfig(code_action.ActionHandlerConfig):
    # Extra pytest CLI arguments forwarded verbatim (e.g. ["-x", "--timeout=30"])
    addopts: list[str] = dataclasses.field(default_factory=list)
    # Paths passed to pytest when the payload gives none (relative to project_dir).
    # A directory holding only placeholders (empty `__init__.py`, hidden files)
    # counts as missing. If none of these exists and nothing pytest would collect is
    # found in the project, pytest is not run; set `[]` to always defer to pytest's
    # own discovery.
    default_test_dirs: list[str] = dataclasses.field(default_factory=lambda: ["tests"])


class PytestRunTestsHandler(
    code_action.ActionHandler[RunTestsAction, PytestRunTestsHandlerConfig]
):
    def __init__(
        self,
        config: PytestRunTestsHandlerConfig,
        logger: ilogger.ILogger,
        command_runner: icommandrunner.ICommandRunner,
        project_info_provider: iprojectinfoprovider.IProjectInfoProvider,
    ) -> None:
        self.config = config
        self.logger = logger
        self.command_runner = command_runner
        self.project_info_provider = project_info_provider
        self.pytest_bin = str(Path(sys.executable).parent / "pytest")

    async def run(
        self,
        payload: RunTestsRunPayload,
        run_context: RunTestsRunContext,
    ) -> RunTestsRunResult:
        project_dir = self.project_info_provider.get_current_project_dir_path()

        # Skip pytest before any temp file or progress scope is created, when
        # nothing could be collected.
        targets: list[str] | None = None
        if not payload.test_ids and not payload.file_paths:
            targets = await asyncio.to_thread(
                resolve_default_targets,
                project_dir,
                self.config.default_test_dirs,
                self.config.addopts,
            )
            if targets is None:
                self.logger.debug(
                    f"Skipping pytest in {project_dir}: none of default_test_dirs"
                    f" {self.config.default_test_dirs} exists and nothing else pytest"
                    " would collect was found."
                )
                return RunTestsRunResult(test_results=[])

        fd, report_path_str = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        report_path = Path(report_path_str)

        try:
            cmd_parts = [
                self.pytest_bin,
                "--json-report",
                f"--json-report-file={report_path}",
            ]

            # test_ids take priority over file_paths
            if payload.test_ids:
                selection = [
                    _test_id_to_node_id(t, project_dir) for t in payload.test_ids
                ]
            elif payload.file_paths:
                selection = [
                    str(resource_uri_to_path(uri)) for uri in payload.file_paths
                ]
            else:
                assert targets is not None  # the skip path returned above
                selection = targets
            cmd_parts.extend(selection)

            if payload.markers:
                cmd_parts.extend(["-m", " or ".join(payload.markers)])

            cmd_parts.extend(self.config.addopts)

            self.logger.debug(f"Running pytest: {cmd_parts!r}")

            async with run_context.progress("Running tests") as progress:
                async with self.command_runner.run(
                    cmd_parts, cwd=project_dir
                ) as process:
                    await progress.report("Tests running")
                    await process.wait_for_end()

            exit_code = process.get_exit_code()
            stdout = process.get_output()
            stderr = process.get_error_output()

            self.logger.debug(f"pytest exit code: {exit_code}")
            if stdout:
                self.logger.debug(f"pytest stdout:\n{stdout}")
            if stderr:
                self.logger.debug(f"pytest stderr:\n{stderr}")

            # Exit codes 0 (all passed), 1 (some failed), 5 (no tests collected) are
            # expected outcomes that produce a valid JSON report.  2 = interrupted,
            # 3 = internal error, 4 = usage error — report may be absent or partial.
            # Exit 2 is also how pytest reports collection errors (e.g. an
            # ImportError in a test module); those are test outcomes, returned
            # as ERROR results below, so exit 2 only fails the action when the
            # report shows no failed collector.
            if exit_code not in (0, 1, 5) and not (
                exit_code == 2 and _report_has_failed_collector(report_path)
            ):
                descriptions: dict[int | None, str] = {
                    2: "interrupted (collection error, --exitfirst/-x or signal)",
                    3: "internal error in pytest",
                    4: "command-line usage error — check addopts config",
                }
                reason = descriptions.get(
                    exit_code, f"unexpected exit code {exit_code}"
                )
                raise code_action.ActionFailedException(
                    f"pytest exited with code {exit_code}: {reason}."
                    f"\n{_format_output(stdout, stderr)}"
                )

            if not report_path.exists() or report_path.stat().st_size == 0:
                raise code_action.ActionFailedException(
                    f"pytest did not produce a JSON report (exit code {exit_code})."
                    f"\n{_format_output(stdout, stderr)}"
                )

            report_data = json.loads(report_path.read_text(encoding="utf-8"))
            summary = report_data.get("summary", {})
            self.logger.debug(f"pytest report summary: {summary}")
        finally:
            report_path.unlink(missing_ok=True)

        test_results: list[TestCaseResult] = []

        for test in report_data.get("tests", []):
            test_results.append(_map_test(test, project_dir))

        # Collection errors (e.g. import errors) appear as failed collectors;
        # module-level pytest.skip() produces skipped collectors.
        for collector in report_data.get("collectors", []):
            outcome = collector.get("outcome")
            if outcome == "failed":
                test_results.append(_map_collector_error(collector, project_dir))
            elif outcome == "skipped":
                test_results.append(_map_collector_skipped(collector, project_dir))

        if not test_results:
            searched = ", ".join(selection) or "pytest's default discovery"
            self.logger.warning(
                _explain_no_tests(project_dir, searched, summary.get("deselected", 0))
            )

        return RunTestsRunResult(test_results=test_results)


def _explain_no_tests(project_dir: Path, searched: str, deselected: int) -> str:
    where = f"in {project_dir} (searched: {searched})"
    if deselected:
        return (
            f"pytest ran no tests {where}: {deselected} collected tests were"
            " deselected. Check the requested markers and any `-m` or `-k` in addopts."
        )
    return (
        f"pytest collected no tests {where}. Check that test files are named"
        " test_*.py or *_test.py, or check `testpaths` and `python_files` in your"
        " pytest config."
    )


def _report_has_failed_collector(report_path: Path) -> bool:
    """True when the JSON report exists, parses, and lists a failed collector."""
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return any(c.get("outcome") == "failed" for c in report.get("collectors", []))


def _format_output(stdout: str, stderr: str) -> str:
    """Both streams: pytest prints collection errors and tracebacks to stdout,
    while stderr may hold only unrelated plugin warnings."""
    return f"stdout:\n{stdout}\nstderr:\n{stderr}"


def _map_test(test: dict, project_dir: Path) -> TestCaseResult:
    nodeid: str = test["nodeid"]
    raw_outcome: str = test.get("outcome", "error")
    outcome = _map_outcome(raw_outcome)

    test_id = _parse_nodeid(nodeid, project_dir)
    file_uri = test_id.file_path

    # Sum wall-clock durations across all phases
    duration = sum(
        test.get(phase, {}).get("duration", 0.0)
        for phase in ("setup", "call", "teardown")
    )

    # Extract failure/error message from the first phase that has one
    message: str | None = None
    if outcome in (TestOutcome.FAILED, TestOutcome.ERROR):
        for phase in ("call", "setup", "teardown"):
            longrepr = test.get(phase, {}).get("longrepr")
            if longrepr:
                message = str(longrepr)
                break
    elif raw_outcome.lower() == "xfailed":
        message = "expected failure (xfail)"
        for phase in ("call", "setup"):
            crash = test.get(phase, {}).get("crash")
            if crash and crash.get("message"):
                message += f": {crash['message']}"
                break

    # pytest-json-report exposes item.location[1], which is 0-based — matches
    # the LSP/TestCaseResult convention directly, no adjustment needed.
    line: int | None = test.get("lineno")

    return TestCaseResult(
        test_id=test_id,
        outcome=outcome,
        duration_seconds=duration or None,
        message=message,
        file_path=file_uri,
        line=line,
    )


def _map_collector_error(collector: dict, project_dir: Path) -> TestCaseResult:
    nodeid = collector.get("nodeid", "unknown")
    longrepr = collector.get("longrepr")

    test_id = _parse_nodeid(nodeid, project_dir)
    file_uri: ResourceUri | None = None
    file_path = resource_uri_to_path(test_id.file_path)
    if file_path.suffix == ".py":
        file_uri = test_id.file_path

    return TestCaseResult(
        test_id=test_id,
        outcome=TestOutcome.ERROR,
        message=str(longrepr) if longrepr else "Collection error",
        file_path=file_uri,
    )


def _map_collector_skipped(collector: dict, project_dir: Path) -> TestCaseResult:
    nodeid = collector.get("nodeid", "unknown")
    test_id = _parse_nodeid(nodeid, project_dir)
    file_uri: ResourceUri | None = None
    file_path = resource_uri_to_path(test_id.file_path)
    if file_path.suffix == ".py":
        file_uri = test_id.file_path
    return TestCaseResult(
        test_id=test_id,
        outcome=TestOutcome.SKIPPED,
        file_path=file_uri,
    )


def _map_outcome(outcome_str: str) -> TestOutcome:
    return {
        "passed": TestOutcome.PASSED,
        "failed": TestOutcome.FAILED,
        "skipped": TestOutcome.SKIPPED,
        "error": TestOutcome.ERROR,
        # pytest counts both as non-failing. A strict xpass is reported as "failed".
        "xfailed": TestOutcome.SKIPPED,
        "xpassed": TestOutcome.PASSED,
    }.get(outcome_str.lower(), TestOutcome.ERROR)


def _parse_nodeid(nodeid: str, project_dir: Path) -> TestId:
    """Convert a pytest node ID to a unified ``TestId``.

    For leaf test results (from ``_map_test``) the last segment is always
    a test function/method, never a class, so it is placed in ``test_name``.

    The relative file path from the node ID is resolved against *project_dir*
    to produce an absolute ``file://`` ResourceUri.
    """
    parts = nodeid.split("::")
    file_part = parts[0]
    file_uri = path_to_resource_uri(project_dir / file_part)
    if len(parts) == 1:
        return TestId(file_path=file_uri)
    if len(parts) == 2:
        test_name, variant = _split_variant(parts[1])
        return TestId(file_path=file_uri, test_name=test_name, variant=variant)
    # len >= 3: file::Class::method[variant]
    test_name, variant = _split_variant(parts[-1])
    return TestId(
        file_path=file_uri, class_name=parts[1], test_name=test_name, variant=variant
    )


def _split_variant(name: str) -> tuple[str, str | None]:
    """Split ``"test_bar[p1-p2]"`` into ``("test_bar", "[p1-p2]")``."""
    idx = name.find("[")
    if idx == -1:
        return name, None
    return name[:idx], name[idx:]


def _test_id_to_node_id(test_id: TestId, project_dir: Path) -> str:
    """Convert a unified ``TestId`` back to a pytest node ID string.

    The ``file://`` URI in ``test_id.file_path`` is converted to a path
    relative to *project_dir* so that pytest receives the format it expects.
    """
    file_path = resource_uri_to_path(test_id.file_path)
    try:
        rel_path = file_path.relative_to(project_dir)
    except ValueError:
        rel_path = file_path
    parts = [str(rel_path)]
    if test_id.class_name:
        parts.append(test_id.class_name)
    if test_id.test_name:
        name = test_id.test_name
        if test_id.variant:
            name += test_id.variant
        parts.append(name)
    return "::".join(parts)
