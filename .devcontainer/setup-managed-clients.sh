#!/bin/sh
# Managed-only client entries for the devcontainer post-create step.
# Registers the workspace's MCP server with the harness agent CLI and points
# the VS Code extension at the managed dev_workspace interpreter. No-op in
# an unmanaged checkout (tracked .mcp.json and extension defaults untouched).
#
# Runs from the source root. "Managed" means the managed flag is present and
# `scripts/fc-env address` resolves it.
set -eu

if [ ! -f .git/finecode/managed-workspace.toml ]; then
    exit 0
fi

# Refuses (non-zero) on a broken or foreign declaration, like the seed.
MANAGED_ADDR="$(python scripts/fc-env address . dev_workspace)"

# MCP entry for the harness agent CLI (local scope only; tracked files untouched).
if command -v claude >/dev/null 2>&1; then
    claude mcp remove --scope local finecode >/dev/null 2>&1 || true
    claude mcp add --scope local finecode -- \
        "$MANAGED_ADDR/bin/python" -m finecode start-mcp
else
    echo "FineCode MCP: 'claude' not on PATH; skipping local MCP entry." \
        "Register it manually with: claude mcp add --scope local finecode -- $MANAGED_ADDR/bin/python -m finecode start-mcp"
fi

# VS Code extension interpreter path (Machine settings, outside source).
# The shared writer records this workspace's entry and keeps a live string.
# A non-plain-JSON file refuses with the writer's exit code; a concurrent
# writer dropping the entry is retried, then reported.
_VSCODE_SETTINGS="$HOME/.vscode-server/data/Machine/settings.json"
_VSCODE_SOURCE="$(pwd -P)"
_VSCODE_INTERPRETER="$MANAGED_ADDR/bin/python"
_VSCODE_ATTEMPTS=0
while [ "$_VSCODE_ATTEMPTS" -lt 3 ]; do
    python scripts/vscode_machine_settings.py --settings "$_VSCODE_SETTINGS" \
        set-entry --source-root "$_VSCODE_SOURCE" --interpreter "$_VSCODE_INTERPRETER"
    if python - "$_VSCODE_SETTINGS" "$_VSCODE_SOURCE" "$_VSCODE_INTERPRETER" <<'EOF'
import json
import sys

path, source, interpreter = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
except (OSError, ValueError):
    sys.exit(1)
entry = data.get("finecode.devWorkspacePythonPaths", {}).get(source)
sys.exit(0 if entry == interpreter else 1)
EOF
    then
        break
    fi
    _VSCODE_ATTEMPTS=$((_VSCODE_ATTEMPTS + 1))
done
if [ "$_VSCODE_ATTEMPTS" -ge 3 ]; then
    echo "FineCode: $_VSCODE_SETTINGS still lacks this workspace's entry" \
        "after 3 attempts; another writer may be replacing the file." >&2
    exit 1
fi
unset _VSCODE_SETTINGS _VSCODE_SOURCE _VSCODE_INTERPRETER _VSCODE_ATTEMPTS
