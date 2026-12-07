"""The devcontainer records installation paths before any WM start (R1.6).

`setup-installations.sh` runs in `postCreateCommand` after `setup-node.sh`
and before `post-create-dev-workspace.sh` (which performs the first WM
start), so the record exists before any managed WM builds its environment.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEVCONTAINER = _REPO_ROOT / ".devcontainer"
_SCRIPT = _DEVCONTAINER / "setup-installations.sh"


def _devcontainer_config() -> dict[str, object]:
    lines = (
        (_DEVCONTAINER / "devcontainer.json").read_text(encoding="utf-8").splitlines()
    )
    stripped = [line for line in lines if not line.strip().startswith("//")]
    data = json.loads("\n".join(stripped))
    assert isinstance(data, dict)
    return data


def test_post_create_records_before_any_wm_start() -> None:
    """setup-installations.sh runs after setup-node.sh, before the first WM start."""
    command = str(_devcontainer_config()["postCreateCommand"])
    assert "setup-installations.sh" in command
    node = command.index("setup-node.sh")
    installations = command.index("setup-installations.sh")
    workspace = command.index("post-create-dev-workspace.sh")
    assert node < installations < workspace


def test_remote_path_starts_with_installation_bin() -> None:
    """A new terminal finds claude in the installation bin first."""
    config = _devcontainer_config()
    remote_env = config["remoteEnv"]
    assert isinstance(remote_env, dict)
    path = str(remote_env["PATH"])
    assert path.startswith("/opt/finecode-installations/home/.local/bin:")


def test_setup_installations_records_both_directories_and_home() -> None:
    """The setup script records both installation directories and the home."""
    assert _SCRIPT.is_file()
    text = _SCRIPT.read_text(encoding="utf-8")
    assert "INSTALL_HOME=/opt/finecode-installations/home" in text
    assert '"$INSTALL_HOME/.local/bin"' in text
    assert "/usr/local/share/nvm/current/bin" in text
    assert '--home "$INSTALL_HOME"' in text
    assert "record_installations.py" in text
    result = subprocess.run(
        ["sh", "-n", str(_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_autostart_has_no_path_patch() -> None:
    """The WM autostart script no longer patches PATH with .local/bin."""
    text = (_DEVCONTAINER / "start-wm-server.sh").read_text(encoding="utf-8")
    assert ".local/bin" not in text
