#!/bin/sh
# Record the installation directories before any WM start.
# Creates the shared installation home, links the fd/rg helpers into it,
# and records [installations] (and FINECODE_OTLP_ENDPOINT when set) in
# finecode-workspace-user.toml via scripts/record_installations.py.
# No-op in an unmanaged checkout. A record-script failure fails post-create.
#
# Runs from the source root, after setup-node.sh (nvm's current/bin must
# exist) and before post-create-dev-workspace.sh (the first WM start).
set -eu

if [ ! -f .git/finecode/managed-workspace.toml ]; then
    exit 0
fi

INSTALL_HOME=/opt/finecode-installations/home
INSTALL_BIN="$INSTALL_HOME/.local/bin"

# `install -d -o` owns only the directories it is given, not the parents it
# creates, and assistant installers write into the home itself
# (claude-code: home/.claude, home/.local/share), so name every level.
sudo install -d -o "$(id -un)" -g "$(id -gn)" \
    "$INSTALL_HOME" "$INSTALL_HOME/.local" "$INSTALL_BIN"

if ! command -v rg >/dev/null 2>&1 || ! command -v fdfind >/dev/null 2>&1; then
    sudo apt-get update
    sudo apt-get install -y ripgrep fd-find
fi

if [ ! -e "$INSTALL_BIN/rg" ]; then
    ln -s "$(command -v rg)" "$INSTALL_BIN/rg"
fi
if [ ! -e "$INSTALL_BIN/fd" ]; then
    ln -s "$(command -v fdfind)" "$INSTALL_BIN/fd"
fi

if [ -n "${FINECODE_OTLP_ENDPOINT:-}" ]; then
    python scripts/record_installations.py --source-root "$(pwd -P)" \
        --directory "$INSTALL_BIN" \
        --directory /usr/local/share/nvm/current/bin \
        --home "$INSTALL_HOME" \
        --environment "FINECODE_OTLP_ENDPOINT=${FINECODE_OTLP_ENDPOINT}"
else
    python scripts/record_installations.py --source-root "$(pwd -P)" \
        --directory "$INSTALL_BIN" \
        --directory /usr/local/share/nvm/current/bin \
        --home "$INSTALL_HOME"
fi
