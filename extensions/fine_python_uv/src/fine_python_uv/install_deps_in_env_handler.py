import dataclasses
import pathlib

from fine_envs import install_deps_in_env_action
from finecode_extension_api import code_action
from finecode_extension_api.interfaces import (
    icommandrunner,
    ilogger,
    imanagedenvlayout,
)
from finecode_extension_api.resource_uri import resource_uri_to_path

from ._uv_common import get_uv_executable


@dataclasses.dataclass
class UvInstallDepsInEnvHandlerConfig(code_action.ActionHandlerConfig):
    find_links: list[str] | None = None
    editable_mode: str | None = None


class UvInstallDepsInEnvHandler(
    code_action.ActionHandler[
        install_deps_in_env_action.InstallDepsInEnvAction,
        UvInstallDepsInEnvHandlerConfig,
    ]
):
    def __init__(
        self,
        config: UvInstallDepsInEnvHandlerConfig,
        command_runner: icommandrunner.ICommandRunner,
        logger: ilogger.ILogger,
        managed_env_layout: imanagedenvlayout.IManagedEnvLayout,
    ) -> None:
        self.config = config
        self.command_runner = command_runner
        self.logger = logger
        self.managed_env_layout = managed_env_layout

    async def run(
        self,
        payload: install_deps_in_env_action.InstallDepsInEnvRunPayload,
        run_context: install_deps_in_env_action.InstallDepsInEnvRunContext,
    ) -> install_deps_in_env_action.InstallDepsInEnvRunResult:
        env_name = payload.env_name
        dependencies = payload.dependencies
        venv_dir_path = resource_uri_to_path(payload.venv_dir_path)
        project_dir_path = resource_uri_to_path(payload.project_dir_path)
        try:
            managed = self.managed_env_layout.is_managed(project_dir_path)
        except imanagedenvlayout.LayoutDeclarationRefusedError as exc:
            return install_deps_in_env_action.InstallDepsInEnvRunResult(
                errors=[f"FineCode: {exc.case}: {exc.message}"]
            )

        cache_dir: pathlib.Path | None = None
        if managed:
            # prove hardlink reuse of the shared uv cache. The
            # managed state comes from the resolver, never from path shape.
            cache_dir = await self._effective_cache_dir(project_dir_path)
            if cache_dir is None:
                return install_deps_in_env_action.InstallDepsInEnvRunResult(
                    errors=[
                        (
                            f"Install in managed env '{env_name}' ({venv_dir_path}) "
                            "refused: cannot determine the effective uv cache "
                            "directory (condition cache-dir-missing)"
                        )
                    ]
                )
            try:
                await self.managed_env_layout.probe_cache_link(
                    cache_dir=cache_dir, env_dir=venv_dir_path
                )
            except imanagedenvlayout.CacheReuseUnprovenError as exc:
                return install_deps_in_env_action.InstallDepsInEnvRunResult(
                    errors=[
                        (
                            f"Install in managed env '{env_name}' "
                            f"({venv_dir_path}) refused: {exc.condition}: "
                            f"{exc.message}"
                        )
                    ]
                )

        uv_executable = get_uv_executable()
        cmd = self._construct_uv_install_cmd(
            uv_executable=uv_executable,
            venv_dir_path=venv_dir_path,
            dependencies=dependencies,
            link_mode_hardlink=managed,
        )
        error = await self._run_uv_cmd(
            cmd=cmd,
            env_name=env_name,
            project_dir_path=project_dir_path,
        )
        if error is not None:
            errors = [error]
        else:
            errors = []

        if error is None and managed:
            assert cache_dir is not None
            try:
                await self.managed_env_layout.verify_cache_reuse(
                    cache_dir=cache_dir, env_dir=venv_dir_path
                )
            except imanagedenvlayout.CacheReuseUnprovenError as exc:
                errors = [
                    (
                        f"Install in managed env '{env_name}' ({venv_dir_path}) "
                        f"failed hardlink-reuse verification: {exc.condition}: "
                        f"{exc.message}"
                    )
                ]

        return install_deps_in_env_action.InstallDepsInEnvRunResult(errors=errors)

    async def _effective_cache_dir(
        self, project_dir_path: pathlib.Path
    ) -> pathlib.Path | None:
        """Effective uv cache dir via ``uv cache dir`` (inherited env)."""
        uv_executable = get_uv_executable()
        process = await self.command_runner.run_to_completion(
            [str(uv_executable), "cache", "dir"], cwd=project_dir_path
        )
        if process.get_exit_code() != 0:
            self.logger.error(f"uv cache dir failed: {process.get_error_output()}")
            return None
        return pathlib.Path(process.get_output().strip())

    def _construct_uv_install_cmd(
        self,
        uv_executable: pathlib.Path,
        venv_dir_path: pathlib.Path,
        dependencies: list[install_deps_in_env_action.Dependency],
        link_mode_hardlink: bool = False,
    ) -> list[str]:
        cmd: list[str] = [
            str(uv_executable),
            # uv reads no pyproject.toml/uv.toml: the specs below are its complete input, so this
            # handler writes no config dump (create_env's `uv venv` does read one).
            "--no-config",
            "pip",
            "install",
            "--python",
            str(venv_dir_path),
        ]

        if link_mode_hardlink:
            cmd.append("--link-mode=hardlink")

        if self.config.find_links is not None:
            for link in self.config.find_links:
                cmd.append(f"--find-links={link}")

        if self.config.editable_mode is not None:
            cmd.append("-C")
            cmd.append(f"editable_mode={self.config.editable_mode}")

        for dependency in dependencies:
            if dependency.editable:
                cmd.append("-e")

            extras_str = ""
            if dependency.extras:
                extras_str = "[" + ",".join(dependency.extras) + "]"

            cmd.append(f"{dependency.name}{extras_str}{dependency.version_or_source}")

        return cmd

    async def _run_uv_cmd(
        self,
        cmd: list[str],
        env_name: str,
        project_dir_path: pathlib.Path,
    ) -> str | None:
        self.logger.debug(f"Running uv: {cmd!r}")
        process = await self.command_runner.run_to_completion(cmd, cwd=project_dir_path)
        process_stdout = process.get_output()
        process_stderr = process.get_error_output()
        if process_stdout:
            self.logger.trace(f"uv stdout:\n{process_stdout}")
        if process_stderr:
            self.logger.trace(f"uv stderr:\n{process_stderr}")
        if process.get_exit_code() != 0:
            logs = ""
            if process_stdout and process_stderr:
                logs = f"stdout: {process_stdout}\nstderr: {process_stderr}"
            elif process_stdout:
                logs = process_stdout
            else:
                logs = process_stderr

            error = (
                f"Installation of dependencies in env {env_name} for project "
                f"{project_dir_path} failed (cmd: {cmd!r}):\n{logs}"
            )
            self.logger.error(error)
            return error

        return None
