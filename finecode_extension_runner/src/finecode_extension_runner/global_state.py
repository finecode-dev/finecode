from pathlib import Path
from typing import Literal

project_dir_path: Path | None = None
log_level: Literal["TRACE", "INFO"] = "INFO"
env_name: str = ""
venv_dir_path: Path | None = None
log_file_path: Path | None = None
workspace_wrapper: Path | None = None
