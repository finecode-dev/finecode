import dataclasses
import os
import shutil
from pathlib import Path

from fine_agent import assistant_launch, backend_support
from fine_system_setup.setup_system_action import (
    SetupSystemAction,
    SetupSystemRunContext,
    SetupSystemRunPayload,
    SetupSystemRunResult,
)
from finecode_extension_api import code_action
from finecode_extension_api.interfaces import (
    icommandrunner,
    ilogger,
    isetupinstallations,
)

_TOOL_NAME = "codex"
_NPM_PACKAGE = "@openai/codex"


@dataclasses.dataclass
class InstallCodexHandlerConfig(code_action.ActionHandlerConfig): ...


def _recorded_executable(name: str, directories: tuple[Path, ...]) -> Path | None:
    """The first recorded directory holding an executable `name`, else `None`."""
    for directory in directories:
        candidate = directory / name
        try:
            is_file = candidate.is_file()
        except OSError:
            continue
        if is_file and os.access(candidate, os.X_OK):
            return candidate
    return None


class InstallCodexHandler(
    code_action.ActionHandler[
        SetupSystemAction,
        InstallCodexHandlerConfig,
    ]
):
    """Install the OpenAI Codex CLI via npm if not already present."""

    def __init__(
        self,
        logger: ilogger.ILogger,
        command_runner: icommandrunner.ICommandRunner,
        installations: isetupinstallations.ISetupInstallations,
    ) -> None:
        self.logger = logger
        self.command_runner = command_runner
        self.installations = installations

    async def run(
        self,
        payload: SetupSystemRunPayload,
        run_context: SetupSystemRunContext,
    ) -> SetupSystemRunResult:
        try:
            paths = self.installations.paths()
        except isetupinstallations.InstallationsRecordError as error:
            return SetupSystemRunResult(failed=[f"{_TOOL_NAME}: {error}"])
        if paths is None:
            return await self._run_unmanaged(run_context)
        return await self._run_managed(paths, run_context)

    async def _run_unmanaged(
        self,
        run_context: SetupSystemRunContext,
    ) -> SetupSystemRunResult:
        if shutil.which("codex") is not None:
            self.logger.info("codex already installed, skipping")
            return SetupSystemRunResult(skipped=[_TOOL_NAME])

        if shutil.which("npm") is None:
            error = "npm not found in PATH, install Node.js first"
            self.logger.error(f"Install failed: {error}")
            return SetupSystemRunResult(failed=[f"{_TOOL_NAME}: {error}"])

        # --ignore-scripts: Codex declares no lifecycle scripts and ships its
        # native binary as an optional dependency, which --ignore-scripts still
        # installs, so skipping scripts avoids running arbitrary code from the
        # dependency tree without losing the binary
        cmd = ["npm", "install", "-g", "--ignore-scripts", _NPM_PACKAGE]
        return await self._run_npm(run_context, cmd, env=None)

    async def _run_managed(
        self,
        paths: isetupinstallations.InstallationPaths,
        run_context: SetupSystemRunContext,
    ) -> SetupSystemRunResult:
        try:
            resolved = assistant_launch.resolve_assistant_executable(
                "codex", paths, os.environ.get("PATH", "")
            )
        except assistant_launch.InstallationsRecordChanged as error:
            return SetupSystemRunResult(failed=[f"{_TOOL_NAME}: {error}"])
        except assistant_launch.AssistantNotInstalled:
            resolved = None
        if resolved is not None:
            self.logger.info("codex already installed, skipping")
            return SetupSystemRunResult(skipped=[_TOOL_NAME])

        npm = _recorded_executable("npm", paths.directories)
        if npm is None:
            listed = ", ".join(str(d) for d in paths.directories) or "none"
            self.logger.error("Install failed: npm not in a recorded directory")
            return SetupSystemRunResult(
                failed=[
                    f"{_TOOL_NAME}: npm not found in any recorded directory: {listed}"
                ]
            )

        # The explicit prefix wins over a hostile `.npmrc` in the workspace
        # home; the spawn inherits the environment unchanged.
        cmd = [
            str(npm),
            "install",
            "-g",
            "--prefix",
            str(npm.parent.parent),
            "--ignore-scripts",
            _NPM_PACKAGE,
        ]
        return await self._run_npm(run_context, cmd, env=None)

    async def _run_npm(
        self,
        run_context: SetupSystemRunContext,
        cmd: list[str],
        *,
        env: dict[str, str] | None,
    ) -> SetupSystemRunResult:
        async with run_context.progress("Installing codex", total=1) as progress:
            self.logger.info(f"Running installer: {cmd!r}")
            await progress.report("Running npm install")
            try:
                process = await self.command_runner.run_to_completion(cmd, env=env)
            except icommandrunner.CommandStartError as error:
                self.logger.error(f"Install failed: {error}")
                return SetupSystemRunResult(
                    failed=[
                        f"{_TOOL_NAME}: {backend_support.spawn_error(cmd[0], error)}"
                    ]
                )
            await progress.advance(1)

        exit_code = process.get_exit_code()
        if exit_code != 0:
            error = process.get_error_output().strip() or process.get_output().strip()
            self.logger.error(f"Install failed: {error}")
            return SetupSystemRunResult(failed=[f"{_TOOL_NAME}: {error}"])

        self.logger.info("codex installed successfully")
        return SetupSystemRunResult(installed=[_TOOL_NAME])
