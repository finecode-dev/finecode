"""Run mutation testing with mutmut (Linux and macOS only).

mutmut's worker isolation imports ``resource``, which does not exist on
Windows, so this module never imports mutmut at module level and the handler
refuses on ``win32`` before starting any process.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import sys
import tomllib
import typing
from pathlib import Path

import tomli_w
from fine_inspect_code.diagnostic_types import (
    Diagnostic,
    DiagnosticSeverity,
    Position,
    Range,
)
from fine_python_lang.run_python_mutation_tests_action import (
    RunPythonMutationTestsAction,
    RunPythonMutationTestsRunContext,
    RunPythonMutationTestsRunPayload,
    RunPythonMutationTestsRunResult,
)
from finecode_extension_api import code_action
from finecode_extension_api.interfaces import (
    icommandrunner,
    iextensionrunnerinfoprovider,
    ilogger,
    iprojectinfoprovider,
)
from finecode_extension_api.resource_uri import (
    ResourceUri,
    path_to_resource_uri,
    resource_uri_to_path,
)

from fine_python_mutmut import mutant_position as mutant_position_module
from fine_python_mutmut import mutmut_results as mutmut_results_module
from fine_python_mutmut import work_dir as work_dir_module


@dataclasses.dataclass
class MutmutRunMutationTestsHandlerConfig(code_action.ActionHandlerConfig):
    """Config for MutmutRunMutationTestsHandler."""

    addopts: list[str] = dataclasses.field(default_factory=list)
    """Extra pytest CLI arguments forwarded to mutmut as its pytest_add_cli_args."""

    do_not_mutate_patterns: list[str] = dataclasses.field(default_factory=list)
    """Additional ``do_not_mutate`` patterns beyond mutmut's defaults (default: empty)."""

    also_copy: list[str] = dataclasses.field(default_factory=list)
    """Extra project-relative paths copied into the work dir, added to mutmut's defaults."""


class ResolvedMutmutConfig(typing.TypedDict):
    """What ``_resolve_config`` prints: mutmut's own inputs in the project dir."""

    source_paths: list[str]
    also_copy: list[str]


def _tail(text: str, limit: int = 3000) -> str:
    return text[-limit:] if len(text) > limit else text


def _is_under_source(relative_posix: str, source_paths: list[str]) -> bool:
    for source in source_paths:
        normalized = source.rstrip("/")
        if relative_posix == normalized or relative_posix.startswith(normalized + "/"):
            return True
    return False


def _list_source_py_files(project_dir: Path, source_paths: list[str]) -> list[Path]:
    files: list[Path] = []
    for source in source_paths:
        candidate = project_dir / source
        if candidate.is_file() and candidate.suffix == ".py":
            files.append(Path(source))
        elif candidate.is_dir():
            files.extend(
                child.relative_to(project_dir)
                for child in sorted(candidate.rglob("*.py"))
                if child.is_file()
            )
    return sorted(files)


def _first_changed_text(diff_text: str) -> str:
    for raw in diff_text.splitlines():
        if raw.startswith(("---", "+++")):
            continue
        if raw.startswith("-"):
            return raw[1:].strip()
    for raw in diff_text.splitlines():
        if raw.startswith(("---", "+++", "@@")):
            continue
        if raw.startswith("+"):
            return raw[1:].strip()
    return ""


def _unsupported_syntax_files(output: str) -> list[str]:
    found: list[str] = []
    for line in output.splitlines():
        marker = "Unsupported syntax in "
        index = line.find(marker)
        if index == -1:
            continue
        rest = line[index + len(marker) :].strip()
        token = rest.split()[0] if rest.split() else ""
        token = token.rstrip(",.:;")
        if token.startswith(("'", '"', "(")):
            token = token[1:]
        if token.endswith(("'", '"', ")")):
            token = token[:-1]
        if token:
            found.append(token)
    return found


class MutmutRunMutationTestsHandler(
    code_action.ActionHandler[
        RunPythonMutationTestsAction, MutmutRunMutationTestsHandlerConfig
    ]
):
    """Run mutmut once in the single-interpreter ``mutation`` env.

    Absence of a finding is not a guarantee: mutmut never mutates decorated
    functions (except a lone ``@staticmethod``/``@classmethod``), ``@property``
    methods, functions defined more than once, or functions inside ``if``
    blocks, so untested code in them stays silent.
    """

    def __init__(
        self,
        config: MutmutRunMutationTestsHandlerConfig,
        logger: ilogger.ILogger,
        command_runner: icommandrunner.ICommandRunner,
        project_info_provider: iprojectinfoprovider.IProjectInfoProvider,
        extension_runner_info_provider: iextensionrunnerinfoprovider.IExtensionRunnerInfoProvider,
    ) -> None:
        self.config = config
        self.logger = logger
        self.command_runner = command_runner
        self.project_info_provider = project_info_provider
        self.extension_runner_info_provider = extension_runner_info_provider
        self.mutmut_bin = str(Path(sys.executable).parent / "mutmut")

    async def _run_helper_json(
        self, cmd: list[str], cwd: Path
    ) -> tuple[str, str, int | None]:
        try:
            async with self.command_runner.run(cmd, cwd=cwd) as process:
                await process.wait_for_end()
        except Exception as exc:
            raise code_action.ActionFailedException(
                f"MutmutRunMutationTestsHandler: could not start "
                f"{cmd[0] if cmd else '?'} in {cwd}: {exc}"
            ) from exc
        return process.get_output(), process.get_error_output(), process.get_exit_code()

    async def _resolve_mutmut_config(self, project_dir: Path) -> ResolvedMutmutConfig:
        cmd = [sys.executable, "-m", "fine_python_mutmut._resolve_config"]
        stdout, stderr, exit_code = await self._run_helper_json(cmd, cwd=project_dir)
        self.logger.debug(f"mutmut config resolve exit code: {exit_code}")
        if stdout:
            self.logger.debug(f"mutmut config resolve stdout:\n{stdout}")
        if stderr:
            self.logger.debug(f"mutmut config resolve stderr:\n{stderr}")
        if exit_code != 0:
            combined_config_output = stdout + "\n" + stderr
            raise code_action.ActionFailedException(
                f"MutmutRunMutationTestsHandler: could not resolve mutmut "
                f"config in {project_dir} (exit {exit_code}).\n"
                f"{_tail(combined_config_output)}"
            )
        try:
            raw = json.loads(stdout)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise code_action.ActionFailedException(
                f"MutmutRunMutationTestsHandler: unparseable mutmut config "
                f"in {project_dir}: {exc}\n{_tail(stdout)}"
            ) from exc
        if (
            not isinstance(raw, dict)
            or not isinstance(raw.get("source_paths"), list)
            or not isinstance(raw.get("also_copy"), list)
        ):
            raise code_action.ActionFailedException(
                f"MutmutRunMutationTestsHandler: unparseable mutmut config "
                f"in {project_dir}.\n{_tail(stdout)}"
            )
        return typing.cast(ResolvedMutmutConfig, raw)

    async def run(
        self,
        payload: RunPythonMutationTestsRunPayload,
        run_context: RunPythonMutationTestsRunContext,
    ) -> RunPythonMutationTestsRunResult:
        if sys.platform == "win32":
            raise code_action.ActionFailedException(
                "MutmutRunMutationTestsHandler: mutation testing is not supported "
                "on win32; Linux and macOS only."
            )
        if payload.file_paths is not None and not payload.file_paths:
            return RunPythonMutationTestsRunResult(messages={})

        project_dir = self.project_info_provider.get_current_project_dir_path()
        cache_dir = self.extension_runner_info_provider.get_cache_dir_path()
        work = work_dir_module.for_project(cache_dir, project_dir)

        resolved = await self._resolve_mutmut_config(project_dir)
        source_paths = list(resolved["source_paths"])
        resolved_also_copy = list(resolved["also_copy"])
        final_also_copy = list(
            dict.fromkeys([*resolved_also_copy, *self.config.also_copy])
        )

        requested_relative: list[Path] | None = None
        scope: list[str]
        if payload.file_paths is None:
            scope = []
        else:
            requested_relative = []
            for uri in payload.file_paths:
                path = resource_uri_to_path(uri)
                try:
                    relative = path.relative_to(project_dir)
                except ValueError as exc:
                    raise code_action.ActionFailedException(
                        f"MutmutRunMutationTestsHandler: file {path} is outside "
                        f"the mutated source paths {source_paths}."
                    ) from exc
                if path.suffix != ".py" or not _is_under_source(
                    relative.as_posix(), source_paths
                ):
                    raise code_action.ActionFailedException(
                        f"MutmutRunMutationTestsHandler: file {path} is outside "
                        f"the mutated source paths {source_paths}."
                    )
                requested_relative.append(relative)
            scope = sorted(p.as_posix() for p in requested_relative)

        if requested_relative is None:
            in_scope = _list_source_py_files(project_dir, source_paths)
        else:
            in_scope = sorted(requested_relative)

        only_mutate = list(scope)

        mutmut_table: dict[str, object] = {
            "source_paths": source_paths,
            "only_mutate": only_mutate,
            "pytest_add_cli_args": list(self.config.addopts),
            "do_not_mutate_patterns": list(self.config.do_not_mutate_patterns),
            "also_copy": final_also_copy,
            "use_git_change_detection": False,
            "on_dependency_change": "ignore",
        }
        mutmut_config_rendered = json.dumps(mutmut_table, sort_keys=True)

        with work_dir_module.hold_work_lock(
            work.lock_file, project_name=project_dir.name
        ):
            work_dir_module.sync_mirror(
                project_dir=project_dir,
                mirror_dir=work.mirror,
                source_paths=source_paths,
                also_copy=final_also_copy,
            )
            current = work_dir_module.compute_fingerprint(
                mutmut_version=work_dir_module.installed_mutmut_version(),
                mutmut_config=mutmut_config_rendered,
                scope=scope,
                source_paths=source_paths,
                mirror_dir=work.mirror,
                distributions=work_dir_module.current_distributions(),
            )
            if work_dir_module.needs_full_rebuild(work, current):
                shutil.rmtree(work.mutants, ignore_errors=True)
            self._write_mirror_pyproject(project_dir, work.mirror, mutmut_table)
            work_dir_module.mark_dirty(work)

            mutmut_cmd = [self.mutmut_bin, "run", "--max-children", "1"]
            self.logger.debug(f"Running mutmut: {mutmut_cmd!r} in {work.mirror}")
            try:
                async with self.command_runner.run(
                    mutmut_cmd, cwd=work.mirror
                ) as process:
                    await process.wait_for_end()
            except Exception as exc:
                raise code_action.ActionFailedException(
                    f"MutmutRunMutationTestsHandler: could not start mutmut "
                    f"in {work.mirror}: {exc}"
                ) from exc
            exit_code = process.get_exit_code()
            stdout = process.get_output()
            stderr = process.get_error_output()
            self.logger.debug(f"mutmut exit code: {exit_code}")
            if stdout:
                self.logger.debug(f"mutmut stdout:\n{stdout}")
            if stderr:
                self.logger.debug(f"mutmut stderr:\n{stderr}")
            combined = (stdout or "") + "\n" + (stderr or "")
            if exit_code != 0 or "Failed to run clean test" in combined:
                raise code_action.ActionFailedException(
                    f"MutmutRunMutationTestsHandler: mutmut run failed "
                    f"(exit {exit_code}) in {project_dir}.\n{_tail(combined)}"
                )
            for token in _unsupported_syntax_files(combined):
                normalized = token.removeprefix("./")
                candidates = [normalized, normalized.removeprefix("mutants/")]
                if any(
                    Path(c).as_posix() in {p.as_posix() for p in in_scope}
                    or _is_under_source(Path(c).as_posix(), scope or source_paths)
                    for c in candidates
                ) or any(
                    token.endswith(p.as_posix()) or p.as_posix().endswith(token)
                    for p in in_scope
                ):
                    raise code_action.ActionFailedException(
                        f"MutmutRunMutationTestsHandler: mutmut cannot mutate "
                        f"{token} ({project_dir}).\n{_tail(combined)}"
                    )

            try:
                verdicts = mutmut_results_module.read_verdicts(work.mirror, in_scope)
            except mutmut_results_module.MutmutResultError as exc:
                raise code_action.ActionFailedException(
                    f"MutmutRunMutationTestsHandler: incomplete mutmut result "
                    f"in {project_dir}: {exc}\n{_tail(combined)}"
                ) from exc

            reported = [
                v
                for v in verdicts
                if v.outcome
                in (
                    mutmut_results_module.MutantOutcome.SURVIVED,
                    mutmut_results_module.MutantOutcome.NO_TESTS,
                )
            ]
            diffs: dict[str, str] = {}
            if reported:
                diffs = await self._fetch_diffs(work.mirror, [v.name for v in reported])

            messages: dict[ResourceUri, list[Diagnostic]] = {}
            for relative in in_scope:
                messages[path_to_resource_uri(project_dir / relative)] = []
            for verdict in reported:
                try:
                    source_text = (project_dir / verdict.source_file).read_text(
                        encoding="utf-8"
                    )
                except (OSError, UnicodeDecodeError) as exc:
                    raise code_action.ActionFailedException(
                        f"MutmutRunMutationTestsHandler: cannot read "
                        f"{verdict.source_file} in {project_dir}: {exc}"
                    ) from exc
                diff_text = diffs.get(verdict.name, "")
                position = mutant_position_module.locate_mutant(
                    source_text, verdict.name, diff_text
                )
                lines = source_text.splitlines()
                end_character = (
                    len(lines[position.line]) if 0 <= position.line < len(lines) else 0
                )
                changed = _first_changed_text(diff_text)
                if position.kind is mutant_position_module.PositionKind.MUTATED_LINE:
                    if changed:
                        text = f"{verdict.name}: {changed}"
                    elif diff_text.strip():
                        text = f"{verdict.name}: {diff_text.strip().splitlines()[0]}"
                    else:
                        text = f"{verdict.name}"
                else:
                    base = f"{verdict.name}"
                    if changed:
                        base += f": {changed}"
                    text = (
                        f"{base} in {position.function_qualname} (not the mutated line)"
                    )
                code = (
                    "survived"
                    if verdict.outcome is mutmut_results_module.MutantOutcome.SURVIVED
                    else "no-tests"
                )
                uri = path_to_resource_uri(project_dir / verdict.source_file)
                messages[uri].append(
                    Diagnostic(
                        range=Range(
                            start=Position(line=position.line, character=0),
                            end=Position(line=position.line, character=end_character),
                        ),
                        message=text,
                        code=code,
                        source="mutmut",
                        severity=DiagnosticSeverity.INFO,
                    )
                )

            if not reported:
                self.logger.warning(
                    f"MutmutRunMutationTestsHandler: mutmut produced zero "
                    f"mutants in {project_dir} (command {mutmut_cmd!r}, "
                    f"{len(verdicts)} verdicts, {len(in_scope)} in-scope files)."
                )

            work_dir_module.save_fingerprint(work, current)
            work_dir_module.clear_dirty(work)
            return RunPythonMutationTestsRunResult(messages=messages)

    def _write_mirror_pyproject(
        self, project_dir: Path, mirror_dir: Path, mutmut_table: dict[str, object]
    ) -> None:
        data: dict[str, typing.Any] = {}
        project_toml = project_dir / "pyproject.toml"
        if project_toml.is_file():
            try:
                data = tomllib.loads(project_toml.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
                raise code_action.ActionFailedException(
                    f"MutmutRunMutationTestsHandler: cannot read {project_toml}: {exc}"
                ) from exc
        if not isinstance(data, dict):
            data = {}
        tool: dict[str, typing.Any]
        maybe_tool = data.get("tool")
        if isinstance(maybe_tool, dict):
            tool = maybe_tool
        else:
            tool = {}
            data["tool"] = tool
        tool["mutmut"] = dict(mutmut_table)
        _ = mirror_dir.mkdir(parents=True, exist_ok=True)
        _ = (mirror_dir / "pyproject.toml").write_text(
            tomli_w.dumps(data), encoding="utf-8"
        )

    async def _fetch_diffs(self, mirror_dir: Path, names: list[str]) -> dict[str, str]:
        cmd = [sys.executable, "-m", "fine_python_mutmut._mutant_diffs", *names]
        stdout, stderr, exit_code = await self._run_helper_json(cmd, cwd=mirror_dir)
        self.logger.debug(f"mutant diffs exit code: {exit_code}")
        if stdout:
            self.logger.debug(f"mutant diffs stdout:\n{stdout[:2000]}")
        if stderr:
            self.logger.debug(f"mutant diffs stderr:\n{stderr[:2000]}")
        if exit_code != 0:
            combined_diffs_output = (stdout or "") + "\n" + (stderr or "")
            raise code_action.ActionFailedException(
                f"MutmutRunMutationTestsHandler: could not read mutant diffs "
                f"(exit {exit_code}).\n{_tail(combined_diffs_output)}"
            )
        try:
            raw = json.loads(stdout)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise code_action.ActionFailedException(
                f"MutmutRunMutationTestsHandler: unparseable mutant diffs: "
                f"{exc}\n{_tail(stdout or '')}"
            ) from exc
        if not isinstance(raw, dict):
            raise code_action.ActionFailedException(
                "MutmutRunMutationTestsHandler: unparseable mutant diffs."
            )
        return {str(k): str(v) for k, v in raw.items()}
