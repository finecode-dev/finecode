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
_VSCODE_MACHINE_DIR="$HOME/.vscode-server/data/Machine"
_VSCODE_SETTINGS="$_VSCODE_MACHINE_DIR/settings.json"
mkdir -p "$_VSCODE_MACHINE_DIR"
if [ ! -f "$_VSCODE_SETTINGS" ]; then
    printf '{\n  "finecode.devWorkspacePythonPath": "%s"\n}\n' \
        "$MANAGED_ADDR/bin/python" > "$_VSCODE_SETTINGS"
elif python -c "import json,sys; json.load(open('$_VSCODE_SETTINGS'))" 2>/dev/null; then
    python - "$_VSCODE_SETTINGS" "$MANAGED_ADDR/bin/python" <<'EOF'
import json
import sys

path, interpreter = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as handle:
    data = json.load(handle)
data["finecode.devWorkspacePythonPath"] = interpreter
with open(path, "w", encoding="utf-8") as handle:
    json.dump(data, handle, indent=2)
    handle.write("\n")
EOF
else
    echo "FineCode: $_VSCODE_SETTINGS is not plain JSON; leaving it unchanged." >&2
fi
unset _VSCODE_MACHINE_DIR _VSCODE_SETTINGS
