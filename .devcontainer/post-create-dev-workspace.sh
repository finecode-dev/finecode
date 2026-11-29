#!/bin/sh
set -eu

sh scripts/setup-dev-workspace.sh

VENV_PYTHON="$(python scripts/fc-env address . dev_workspace)/bin/python"
"$VENV_PYTHON" -m finecode run setup_system

sh .devcontainer/setup-managed-clients.sh
