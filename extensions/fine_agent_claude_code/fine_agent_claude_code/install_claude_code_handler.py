import dataclasses
import os
import shutil
import sys
import tempfile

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
    ihttpclient,
    ilogger,
    isetupinstallations,
)

_TOOL_NAME = "claude-code"
_INSTALL_SH_URL = "https://claude.ai/install.sh"
_INSTALL_PS1_URL = "https://claude.ai/install.ps1"


@dataclasses.dataclass
class InstallClaudeCodeHandlerConfig(code_action.ActionHandlerConfig): ...


class InstallClaudeCodeHandler(
    code_action.ActionHandler[
        SetupSystemAction,
        InstallClaudeCodeHandlerConfig,
    ]
):
    """Install the Claude Code CLI via the native installer if not already present."""

    def __init__(
        self,
        logger: ilogger.ILogger,
        command_runner: icommandrunner.ICommandRunner,
        http_client: ihttpclient.IHttpClient,
        installations: isetupinstallations.ISetupInstallations,
    ) -> None:
        self.logger = logger
        self.command_runner = command_runner
        self.http_client = http_client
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
        if shutil.which("claude") is not None:
            self.logger.info("claude already installed, skipping")
            return SetupSystemRunResult(skipped=[_TOOL_NAME])
        return await self._download_and_install(run_context, env=None)

    async def _run_managed(
        self,
        paths: isetupinstallations.InstallationPaths,
        run_context: SetupSystemRunContext,
    ) -> SetupSystemRunResult:
        try:
            resolved = assistant_launch.resolve_assistant_executable(
                "claude", paths, os.environ.get("PATH", "")
            )
        except assistant_launch.InstallationsRecordChanged as error:
            return SetupSystemRunResult(failed=[f"{_TOOL_NAME}: {error}"])
        except assistant_launch.AssistantNotInstalled:
            resolved = None
        if resolved is not None:
            self.logger.info("claude already installed, skipping")
            return SetupSystemRunResult(skipped=[_TOOL_NAME])

        home = paths.installation_home
        try:
            is_dir = home.is_dir()
        except OSError:
            is_dir = False
        if not is_dir:
            self.logger.error(f"Install failed: installation home {home} is missing")
            return SetupSystemRunResult(
                failed=[
                    f"{_TOOL_NAME}: installation home {home} does not exist (run setup first)"
                ]
            )

        result = await self._download_and_install(
            run_context, env={**os.environ, "HOME": str(home)}
        )
        if result.failed:
            return result
        try:
            placed = assistant_launch.resolve_assistant_executable(
                "claude", paths, os.environ.get("PATH", "")
            )
        except (
            assistant_launch.AssistantNotInstalled,
            assistant_launch.InstallationsRecordChanged,
        ) as error:
            expected = home / ".local" / "bin"
            self.logger.error("Install failed: claude not in a recorded directory")
            return SetupSystemRunResult(
                failed=[
                    (
                        f"{_TOOL_NAME}: installer did not place claude in a recorded directory "
                        f"(expected {expected} to be recorded): {error}"
                    )
                ]
            )
        self.logger.debug(f"claude installed at {placed}")
        return result

    async def _download_and_install(
        self,
        run_context: SetupSystemRunContext,
        *,
        env: dict[str, str] | None,
    ) -> SetupSystemRunResult:
        if sys.platform == "win32":
            url = _INSTALL_PS1_URL
            suffix = ".ps1"
        else:
            url = _INSTALL_SH_URL
            suffix = ".sh"

        self.logger.info(f"Downloading installer from {url}")
        async with run_context.progress("Installing claude-code", total=2) as progress:
            await progress.report("Downloading installer")
            async with self.http_client.session() as session:
                response = await session.get(url)
                response.raise_for_status()
                script_content = response.text

            with tempfile.NamedTemporaryFile(
                mode="w", suffix=suffix, delete_on_close=False
            ) as f:
                _ = f.write(script_content)
                script_path = f.name
                f.close()  # flush and release the file before the subprocess opens it

                if sys.platform == "win32":
                    cmd = [
                        "powershell.exe",
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        script_path,
                    ]
                else:
                    cmd = ["bash", script_path]

                self.logger.info(f"Running installer: {cmd!r}")
                await progress.advance(1, "Running installer")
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

        self.logger.info("claude-code installed successfully")
        return SetupSystemRunResult(installed=[_TOOL_NAME])
