"""mutmut handler runs: real mutmut on a fixture project, end to end.

Each test copies the fixture to its own directory, runs the real handler in
a test ER, and checks the boundary behaviour: finding counts and codes,
failure modes, isolation of the project dir, reuse rules, platform and
concurrency guards. Nothing here fakes mutmut itself.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import typing
from pathlib import Path

import pytest
from fine_python_lang.run_python_mutation_tests_action import (
    RunPythonMutationTestsAction,
    RunPythonMutationTestsRunPayload,
    RunPythonMutationTestsRunResult,
)
from fine_test.list_tests_action import ListTestsRunPayload
from finecode_extension_api import code_action
from finecode_extension_api.interfaces import iprojectactionrunner
from finecode_extension_api.resource_uri import path_to_resource_uri
from finecode_extension_runner.testing import handler_test_session

from fine_python_mutmut.mutmut_handler import MutmutRunMutationTestsHandler
from fine_python_mutmut.work_dir import for_project

FIXTURE = Path(__file__).resolve().parent / "data" / "handler_fixture"
ACTION = RunPythonMutationTestsAction.__name__
ACTION_SOURCE = (
    "fine_python_lang.run_python_mutation_tests_action.RunPythonMutationTestsAction"
)
HANDLER_SOURCE = "fine_python_mutmut.mutmut_handler.MutmutRunMutationTestsHandler"


def _actions(handler_config: dict | None = None) -> dict[str, dict]:
    return {
        ACTION: {
            "source": ACTION_SOURCE,
            "handlers": [
                {
                    "name": "mutmut",
                    "source": HANDLER_SOURCE,
                    "config": handler_config or {},
                }
            ],
        },
        "ListTestsAction": {
            "source": "fine_test.list_tests_action.ListTestsAction",
            "handlers": [
                {
                    "name": "pytest",
                    "source": "fine_python_pytest.list_tests_handler.PytestListTestsHandler",
                }
            ],
        },
    }


def _project(tmp_path: Path, name: str = "proj") -> Path:
    project_dir = tmp_path / name
    shutil.copytree(FIXTURE, project_dir)
    return project_dir


def _uri(project_dir: Path, *parts: str) -> str:
    return path_to_resource_uri(project_dir.joinpath(*parts))


def _mirror(project_dir: Path) -> Path:
    return for_project(project_dir / ".cache", project_dir).mirror


def _meta_counts(mirror: Path) -> dict[str, int]:
    counts = {"survived": 0, "no-tests": 0, "other": 0}
    for meta_path in sorted((mirror / "mutants").rglob("*.meta")):
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        for code in raw["exit_code_by_key"].values():
            if code == 0:
                counts["survived"] += 1
            elif code in (5, 33):
                counts["no-tests"] += 1
            else:
                counts["other"] += 1
    return counts


def _mirror_pids(mirror: Path) -> list[int]:
    """PIDs of live mutmut processes working in the mirror (Linux only)."""
    pids: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return pids
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            raw = Path(f"/proc/{entry}/cmdline").read_bytes().replace(b"\0", b" ")
            cmdline = raw.decode(errors="replace")
            cwd = os.readlink(f"/proc/{entry}/cwd")
        except OSError:
            continue
        if "mutmut" in cmdline and cwd == str(mirror):
            pids.append(int(entry))
    return pids


async def _wait_for_workers(
    mirror: Path, timeout: float = 180.0, task: asyncio.Task | None = None
) -> None:
    async def _two_workers() -> None:
        while len(_mirror_pids(mirror)) < 2:
            if task is not None and task.done():
                await task
                return
            await asyncio.sleep(0.5)

    await asyncio.wait_for(_two_workers(), timeout)


async def _wait_for_gone(mirror: Path, timeout: float = 120.0) -> None:
    async def _none_left() -> None:
        while _mirror_pids(mirror):
            await asyncio.sleep(0.5)

    await asyncio.wait_for(_none_left(), timeout)


def test_handler_docstring_names_what_mutmut_never_mutates() -> None:
    """The handler states mutmut's blind spots, since the action cannot.

    Silence on decorated functions, properties and functions inside ``if``
    blocks means mutmut skipped them, not that tests cover them.
    """
    doc = MutmutRunMutationTestsHandler.__doc__ or ""
    assert "not a guarantee" in doc
    assert "decorated" in doc
    assert "@property" in doc
    assert "``if``" in doc


async def test_fixture_reports_survivor_and_untested_only(tmp_path) -> None:
    """Survived and untested mutants are INFO findings; killed ones are not.

    The run exits 0 with exactly one diagnostic per survived and per
    untested mutant, each sourced from mutmut, and stays silent for the
    killed mutant. Counts are calibrated against mutmut's own `.meta`.
    """
    project_dir = _project(tmp_path)
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        result = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
    assert isinstance(result, RunPythonMutationTestsRunResult)
    counts = _meta_counts(_mirror(project_dir))
    assert counts["survived"] >= 1
    assert counts["no-tests"] >= 1
    diagnostics = [d for v in result.messages.values() for d in v]
    assert len(diagnostics) == counts["survived"] + counts["no-tests"]
    assert result.return_code is code_action.RunReturnCode.SUCCESS
    for diagnostic in diagnostics:
        assert diagnostic.severity is not None
        assert diagnostic.severity.value == 3
        assert diagnostic.code in ("survived", "no-tests")
        assert diagnostic.source == "mutmut"
    assert any(
        d.code == "survived" and "logger" in (d.message or "") for d in diagnostics
    )


async def test_failed_clean_run_fails_the_action(tmp_path) -> None:
    """A red test suite fails the run; no partial result is presented."""
    project_dir = _project(tmp_path)
    (project_dir / "tests" / "test_broken.py").write_text(
        "def test_broken():\n    assert False\n", encoding="utf-8"
    )
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as excinfo:
            await session.run_action(
                ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
            )
    assert "mutmut run failed" in str(excinfo.value)


async def test_missing_test_dependency_fails_with_clean_run_error(tmp_path) -> None:
    """A test-only dependency gap fails at the clean run, naming the cause.

    The project's own envs are untouched: only the missing import in the
    fixture's tests breaks, and mutmut's clean-run error is what surfaces.
    """
    project_dir = _project(tmp_path)
    (project_dir / "tests" / "test_missing_dep.py").write_text(
        "import definitely_missing_xyz_123  # noqa: F401\n"
        "\n\ndef test_missing():\n    assert True\n",
        encoding="utf-8",
    )
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as excinfo:
            await session.run_action(
                ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
            )
    assert "mutmut run failed" in str(excinfo.value)


async def test_project_without_mutation_group_and_async_test_runs(tmp_path) -> None:
    """A plain pytest project (async tests included) gets a clean run.

    The fixture has no `mutation` group and its async test carries no marker;
    the project's own pytest config still applies, so the run succeeds.
    """
    project_dir = _project(tmp_path)
    (project_dir / "tests" / "test_async_mod.py").write_text(
        "from app.victim import add\n"
        "\n\nasync def test_async_add():\n"
        "    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        result = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
    assert isinstance(result, RunPythonMutationTestsRunResult)
    assert result.return_code is code_action.RunReturnCode.SUCCESS


async def test_cancellation_leaves_no_mutmut_process(tmp_path) -> None:
    """Cancelling mid-run stops mutmut and every forked worker.

    The cancelled run raises cancellation itself instead of a result, and no
    process working in the mirror survives it.
    """
    project_dir = _project(tmp_path)
    lines = ['"""Helpers to prolong the run."""', "", ""]
    for i in range(40):
        lines.append(f"def helper_{i}(x):")
        lines.append(f"    return x + {i}")
        lines.append("")
        lines.append("")
    (project_dir / "app" / "big.py").write_text("\n".join(lines), encoding="utf-8")
    mirror = _mirror(project_dir)
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        task = asyncio.create_task(
            session.run_action(
                ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
            )
        )
        await _wait_for_workers(mirror, task=task)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _wait_for_gone(mirror)


async def test_rerun_after_cancellation_rebuilds_and_succeeds(tmp_path) -> None:
    """A cancelled run poisons nothing: the rerun rebuilds and succeeds."""
    project_dir = _project(tmp_path)
    lines = ['"""Helpers to prolong the run."""', "", ""]
    for i in range(40):
        lines.append(f"def helper_{i}(x):")
        lines.append(f"    return x + {i}")
        lines.append("")
        lines.append("")
    (project_dir / "app" / "big.py").write_text("\n".join(lines), encoding="utf-8")
    mirror = _mirror(project_dir)
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        task = asyncio.create_task(
            session.run_action(
                ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
            )
        )
        await _wait_for_workers(mirror, task=task)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _wait_for_gone(mirror)
        result = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
    assert isinstance(result, RunPythonMutationTestsRunResult)
    assert result.return_code is code_action.RunReturnCode.SUCCESS
    assert [d for v in result.messages.values() for d in v]


async def test_unchanged_rerun_reuses_verdicts_and_changed_function_gets_fresh_one(
    tmp_path,
) -> None:
    """Unchanged code reuses verdicts; an edited function is rescored.

    The rerun returns identical findings without rewriting the results, and
    after removing the surviving logger line the stale survivor is gone.
    """
    project_dir = _project(tmp_path)
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        first = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
        mirror = _mirror(project_dir)
        mtimes = {
            p.name: p.stat().st_mtime_ns
            for p in sorted((mirror / "mutants").rglob("*.meta"))
        }
        second = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
        assert {
            p.name: p.stat().st_mtime_ns
            for p in sorted((mirror / "mutants").rglob("*.meta"))
        } == mtimes
        assert second.messages == first.messages

        victim = project_dir / "app" / "victim.py"
        text = victim.read_text(encoding="utf-8")
        victim.write_text(
            text.replace('    logger.info("processing %d items", len(items))\n', ""),
            encoding="utf-8",
        )
        third = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
    assert third.return_code is code_action.RunReturnCode.SUCCESS
    assert third.messages != first.messages
    assert not [
        d for v in third.messages.values() for d in v if "logger" in (d.message or "")
    ]


async def test_added_test_refreshes_survivor_verdict(tmp_path) -> None:
    """Covering the survivor's line turns the survivor into a kill.

    The fingerprint covers test files precisely so the "add a test, rerun"
    loop cannot keep showing the old survivor.
    """
    project_dir = _project(tmp_path)
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        first = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
        survived = [
            d for v in first.messages.values() for d in v if d.code == "survived"
        ]
        assert survived
        (project_dir / "tests" / "test_logging.py").write_text(
            "import logging\n"
            "\n"
            "from app.victim import process\n"
            "\n\n"
            "def test_process_logs(caplog):\n"
            "    with caplog.at_level(logging.INFO):\n"
            "        assert process([1]) == [2]\n"
            '    assert "processing 1 items" in caplog.text\n',
            encoding="utf-8",
        )
        second = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
    assert second.return_code is code_action.RunReturnCode.SUCCESS
    assert len(
        [d for v in second.messages.values() for d in v if d.code == "survived"]
    ) < len(survived)


async def test_project_dir_has_no_mutants_after_run(tmp_path) -> None:
    """The project dir is untouched: no `mutants/`, same collected tests."""
    project_dir = _project(tmp_path)
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        before = await session.run_action("ListTestsAction", ListTestsRunPayload())
        result = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
        after = await session.run_action("ListTestsAction", ListTestsRunPayload())
    assert isinstance(result, RunPythonMutationTestsRunResult)
    assert [t.test_id for t in before.tests] == [t.test_id for t in after.tests]
    assert not [p for p in project_dir.rglob("mutants") if ".cache" not in p.parts]


async def test_file_outside_source_paths_fails_naming_it(tmp_path) -> None:
    """A listed file outside the mutated sources fails the run naming it."""
    project_dir = _project(tmp_path)
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as excinfo:
            await session.run_action(
                ACTION,
                RunPythonMutationTestsRunPayload(
                    file_paths=[_uri(project_dir, "tests", "test_victim.py")]
                ),
            )
    assert "test_victim.py" in str(excinfo.value)


async def test_unparseable_source_file_fails_the_run(tmp_path) -> None:
    """A source file mutmut cannot parse fails the run, never a partial."""
    project_dir = _project(tmp_path)
    (project_dir / "app" / "broken.py").write_text(
        "def broken(:\n    pass\n", encoding="utf-8"
    )
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as excinfo:
            await session.run_action(
                ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
            )
    assert "broken.py" in str(excinfo.value)


async def test_large_scope_reports_every_survivor(tmp_path) -> None:
    """A large scope is never silently truncated.

    Every verdict mutmut records appears as a diagnostic: the reported
    count equals the `.meta` count.
    """
    project_dir = _project(tmp_path)
    lines = ['"""Many uncovered helpers."""', "", ""]
    for i in range(100):
        lines.append(f"def helper_{i}(x):")
        lines.append(f"    return x + {i}")
        lines.append("")
        lines.append("")
    (project_dir / "app" / "big.py").write_text("\n".join(lines), encoding="utf-8")
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        result = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
    diagnostics = [d for v in result.messages.values() for d in v]
    counts = _meta_counts(_mirror(project_dir))
    assert len(diagnostics) == counts["survived"] + counts["no-tests"] >= 200


async def test_addopts_reach_pytest(tmp_path) -> None:
    """The handler's pytest options reach the test run.

    Selecting only `test_add` leaves the process mutants uncovered, turning
    their survived verdicts into untested ones.
    """
    project_dir = _project(tmp_path)
    async with handler_test_session(
        project_dir=project_dir,
        actions=_actions(handler_config={"addopts": ["-k", "test_add"]}),
    ) as session:
        result = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
    diagnostics = [d for v in result.messages.values() for d in v]
    assert diagnostics
    assert not [d for d in diagnostics if d.code == "survived"]
    assert [d for d in diagnostics if d.code == "no-tests"]


async def test_runs_with_one_worker(tmp_path) -> None:
    """mutmut gets ``--max-children 1``, so its one worker stays in the run's work slot.

    A run leases one work slot (ADR-0102); several slots for one process wait for #1124.
    """
    from finecode_extension_api.interfaces import icommandrunner

    project_dir = _project(tmp_path)
    recorded: list[list[str]] = []
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        runner = await session.service(icommandrunner.ICommandRunner)
        orig_run = runner.run

        def recording_run(
            cmd: list[str],
            cwd: Path | None = None,
            env: dict[str, str] | None = None,
            new_process_group: bool = True,
        ) -> typing.Any:
            recorded.append([str(part) for part in cmd])
            return orig_run(cmd, cwd=cwd, env=env, new_process_group=new_process_group)

        runner.run = recording_run  # type: ignore[method-assign]
        result = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
    assert isinstance(result, RunPythonMutationTestsRunResult)
    mutmut_runs = [cmd for cmd in recorded if "--max-children" in cmd]
    assert mutmut_runs
    for cmd in mutmut_runs:
        index = cmd.index("--max-children")
        assert cmd[index + 1] == "1"


async def test_default_patterns_mutate_logger_lines_and_configured_pattern_suppresses(
    tmp_path,
) -> None:
    """Logger lines mutate by default; a configured pattern suppresses them.

    With the default (empty) patterns the logger line produces a survivor;
    with a pattern matching logger lines no diagnostic points at it.
    """
    project_dir = _project(tmp_path)
    logger_line = next(
        index
        for index, text in enumerate(
            (project_dir / "app" / "victim.py").read_text(encoding="utf-8").splitlines()
        )
        if "logger.info" in text
    )
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        default = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
    assert [
        d
        for v in default.messages.values()
        for d in v
        if d.range.start.line == logger_line
    ]
    project_dir2 = _project(tmp_path, name="proj2")
    async with handler_test_session(
        project_dir=project_dir2,
        actions=_actions(
            handler_config={"do_not_mutate_patterns": [r".*\blogger\b.*"]}
        ),
    ) as session:
        suppressed = await session.run_action(
            ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
        )
    assert not [
        d
        for v in suppressed.messages.values()
        for d in v
        if d.range.start.line == logger_line
    ]


async def test_concurrent_run_on_same_project_fails(tmp_path) -> None:
    """A second concurrent run on one project fails at once naming it.

    The first run is unaffected and completes with its findings.
    """
    project_dir = _project(tmp_path)
    async with handler_test_session(
        project_dir=project_dir, actions=_actions()
    ) as session:
        first = asyncio.create_task(
            session.run_action(
                ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
            )
        )
        await _wait_for_lock(project_dir, task=first)
        with pytest.raises(iprojectactionrunner.ActionRunFailed) as excinfo:
            await session.run_action(
                ACTION, RunPythonMutationTestsRunPayload(file_paths=None)
            )
        result = await first
    assert "proj" in str(excinfo.value)
    assert isinstance(result, RunPythonMutationTestsRunResult)
    assert result.return_code is code_action.RunReturnCode.SUCCESS


async def _wait_for_lock(
    project_dir: Path, timeout: float = 180.0, task: asyncio.Task | None = None
) -> None:
    async def _locked() -> None:
        while not list((project_dir / ".cache").rglob("lock")):
            if task is not None and task.done():
                await task
                return
            await asyncio.sleep(0.5)

    await asyncio.wait_for(_locked(), timeout)
