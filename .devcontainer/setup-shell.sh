#!/bin/sh
# Setup shell initialization to auto-activate dev_workspace venv

BASHRC="${HOME}/.bashrc"

# Ensure .bashrc exists
if [ ! -f "$BASHRC" ]; then
    touch "$BASHRC"
fi

NEW_MARKER="# Auto-activate dev_workspace venv (managed-aware)"
OLD_MARKER="# Auto-activate dev_workspace venv if it exists"

# Already on the new stanza: nothing to do.
if grep -q "$NEW_MARKER" "$BASHRC"; then
    echo "✓ Venv auto-activation already configured in .bashrc"
    exit 0
fi

# Drop the legacy stanza (in-source .venvs path) so a rebuilt container
# never keeps the old line alongside the new one.
if grep -q "$OLD_MARKER" "$BASHRC"; then
    sed -i "/$OLD_MARKER/,/^fi$/d" "$BASHRC"
fi

cat >> "$BASHRC" << 'EOF'

# Auto-activate dev_workspace venv (managed-aware)
if [ -f "scripts/fc-env" ]; then
    _FC_ENV_PATH="$(python scripts/fc-env env-path . dev_workspace 2>/dev/null)"
    _FC_ENV_CODE="$?"
    if [ "$_FC_ENV_CODE" -eq 0 ]; then
        . "$_FC_ENV_PATH/bin/activate"
    elif [ "$_FC_ENV_CODE" -ne 1 ]; then
        python scripts/fc-env env-path . dev_workspace >&2
    fi
    unset _FC_ENV_PATH _FC_ENV_CODE
elif [ -f ".venvs/dev_workspace/bin/activate" ]; then
    . ".venvs/dev_workspace/bin/activate"
fi
EOF
echo "✓ Added venv auto-activation to .bashrc"
