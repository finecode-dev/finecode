"""The environment of the commands the Hub runs inside a container (P4-D3)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

_SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def temp_dir_name(wrapper: Path) -> str:
    """ADR-0222 rule 4: ``fc-`` plus 16 hex digits of the wrapper's real path."""
    try:
        real = wrapper.resolve()
    except OSError:
        real = wrapper.absolute()
    digest = hashlib.sha256(str(real).encode("utf-8")).hexdigest()[:16]
    return f"fc-{digest}"


def command_environment(wrapper: Path, layout_root: Path) -> dict[str, str]:
    """Exactly the Hub-determined environment of a product command."""
    return {
        "HOME": os.fspath(wrapper / "home"),
        "PATH": _SYSTEM_PATH,
        "TMPDIR": f"/tmp/{temp_dir_name(wrapper)}",
        "UV_CACHE_DIR": os.fspath(layout_root / ".shared" / "uv-cache"),
        "UV_PYTHON_INSTALL_DIR": os.fspath(layout_root / ".shared" / "uv-python"),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": "ssh -o BatchMode=yes",
        "LANG": "C.UTF-8",
    }
