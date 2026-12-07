# docs: docs/reference/actions.md
import dataclasses
import stat
import sys

from finecode_extension_api import code_action
from finecode_extension_api.interfaces import (
    iextensionrunnerinfoprovider,
    ilogger,
    iprojectinfoprovider,
)

from fine_git_hooks import install_git_hooks_action
from fine_git_hooks.git_hooks_common import (
    FINECODE_HOOK_MARKER,
    resolve_project_git_dir,
)

_HOOK_TEMPLATE = """\
#!/bin/sh
{hook_marker}
# Git {hook_type} hook installed by FineCode.
# To uninstall: python -m finecode run uninstall_git_hooks
# To reinstall: python -m finecode run install_git_hooks --force=true
_FC_ENV_DIR={env_dir}
if [ \"$OS\" = \"Windows_NT\" ]; then
    _FC_PYTHON=\"$_FC_ENV_DIR/Scripts/python.exe\"
else
    _FC_PYTHON=\"$_FC_ENV_DIR/bin/python\"
fi
if [ ! -x \"$_FC_PYTHON\" ]; then
    echo \"FineCode: dev_workspace interpreter $_FC_PYTHON is missing.\" >&2
    echo \"Run 'python -m finecode prepare-envs' to set up environments, or commit where the workspace's environments are mounted.\" >&2
    exit 1
fi
exec \"$_FC_PYTHON\" -m finecode run --dev-env=git_hook precommit
"""


def _sh_quote(value: str) -> str:
    """Quote a path for POSIX sh single-quoted use."""
    return "'" + value.replace("'", "'\\''") + "'"


@dataclasses.dataclass
class InstallGitHooksHandlerConfig(code_action.ActionHandlerConfig): ...


class InstallGitHooksHandler(
    code_action.ActionHandler[
        install_git_hooks_action.InstallGitHooksAction, InstallGitHooksHandlerConfig
    ]
):
    """Install FineCode-managed git hook scripts into .git/hooks/."""

    def __init__(
        self,
        logger: ilogger.ILogger,
        project_info_provider: iprojectinfoprovider.IProjectInfoProvider,
        runner_info_provider: iextensionrunnerinfoprovider.IExtensionRunnerInfoProvider,
    ) -> None:
        self.logger = logger
        self.project_info_provider = project_info_provider
        self.runner_info_provider = runner_info_provider

    async def run(
        self,
        payload: install_git_hooks_action.InstallGitHooksRunPayload,
        run_context: install_git_hooks_action.InstallGitHooksRunContext,
    ) -> install_git_hooks_action.InstallGitHooksRunResult:
        project_dir = self.project_info_provider.get_current_project_dir_path()
        git_dir = resolve_project_git_dir(project_dir)
        if git_dir is None:
            reason = f"{project_dir} is not a git repository root"
            self.logger.info(f"Skipping git hook installation: {reason}.")
            return install_git_hooks_action.InstallGitHooksRunResult(
                skip_reason=reason,
            )

        hooks_dir = git_dir / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)

        installed: list[str] = []
        skipped: list[str] = []

        for hook_type in payload.hook_types:
            hook_path = hooks_dir / hook_type
            if hook_path.exists() and not payload.force:
                self.logger.warning(
                    f"Hook '{hook_type}' already exists at {hook_path}. "
                    "Use force=True to overwrite."
                )
                skipped.append(hook_type)
                continue

            venv_dir = self.runner_info_provider.get_venv_dir_path_of_env(
                "dev_workspace"
            )
            try:
                env_rel = venv_dir.resolve().relative_to(project_dir.resolve())
            except ValueError:
                env_dir_text = venv_dir.as_posix()
            else:
                env_dir_text = env_rel.as_posix()
            hook_content = _HOOK_TEMPLATE.format(
                hook_type=hook_type,
                hook_marker=FINECODE_HOOK_MARKER,
                env_dir=_sh_quote(env_dir_text),
            )
            _ = hook_path.write_text(hook_content, encoding="utf-8", newline="\n")

            # Make executable on POSIX (git on Windows handles permissions separately)
            if sys.platform != "win32":
                current_mode = hook_path.stat().st_mode
                hook_path.chmod(
                    current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
                )

            self.logger.info(f"Installed '{hook_type}' hook at {hook_path}.")
            installed.append(hook_type)

        return install_git_hooks_action.InstallGitHooksRunResult(
            installed_hooks=installed,
            skipped_hooks=skipped,
        )
