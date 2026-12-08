#!/bin/sh
# Creates (or validates) the dev_workspace venv with all monorepo packages installed
# editable from local source. Shared by the devcontainer and CI so the two setup paths
# cannot drift apart — see docs/guides/developing-finecode.md#continuous-integration.
#
# Must be run from the repo root.
set -eu

# Every environment lives at its resolved address: in-source
# `.venvs/dev_workspace` in an unmanaged checkout, outside the source root
# in a managed one. `address` prints either way and exits non-zero on a
# broken or foreign declaration, so with `set -eu` the seed refuses before
# touching anything.
VENV_DIR="$(python scripts/fc-env address . dev_workspace)"

# venv layout differs on Windows (python.exe under Scripts/, not bin/); this script also
# runs under Git Bash on GitHub Actions' windows-* runners, where `uname -s` reports
# MINGW/MSYS/CYGWIN rather than a POSIX name.
case "$(uname -s)" in
    MINGW* | MSYS* | CYGWIN*) VENV_PYTHON="$VENV_DIR/Scripts/python.exe" ;;
    *) VENV_PYTHON="$VENV_DIR/bin/python" ;;
esac

is_valid_venv() {
    if [ ! -x "$VENV_PYTHON" ]; then
        return 1
    fi

    # `version` starts the WM server and asks it to report back, rather than
    # just resolving a CLI entrypoint (`--help` proves nothing: click
    # resolves it without invoking any command body) -- so a broken editable
    # install that only breaks once the server actually starts (e.g. a
    # package importable at the top level but missing a submodule the server
    # needs) fails here, instead of surviving into prepare-envs's own 30s
    # dedicated-server startup timeout.
    "$VENV_PYTHON" -m finecode version >/dev/null 2>&1
}

is_managed() {
    ! python -c "import sys; sys.path.insert(0, 'finecode_common/src'); from finecode_common import env_layout; sys.exit(0 if env_layout.find_layout('.') is None else 1)" 2>/dev/null
}

recreate_venv() {
    rm -rf "$VENV_DIR"
    mkdir -p "$(dirname "$VENV_DIR")"
    if is_managed; then
        # ensurepip copies pip into the venv instead of hardlinking it from the
        # uv cache, which the cache_reuse verify below rejects. Nothing uses
        # this venv's pip: every install goes through uv.
        python -m venv --without-pip "$VENV_DIR"
    else
        python -m venv "$VENV_DIR"
    fi

    # Ensure expected uv version is present in pipx-managed tools. Ask pipx,
    # not `uv --version`: an activated venv can put a different uv first on
    # PATH. Reinstall only when missing: pipx's uv backend rebuilds the venv
    # with `uv venv`, which refuses an existing venv without --clear, so
    # `--force` over an installed uv fails.
    if ! pipx list --short 2>/dev/null | grep -q '^uv 0\.11\.'; then
        pipx install --force "uv==0.11.*"
    fi

    # bootstrap cannot be used here because finecode has to be installed from local sources.
    # The editable package list is generated (not hand-maintained) so it can't go stale —
    # see list_dev_workspace_editables.py and docs/guides/developing-finecode.md#continuous-integration.
    EDITABLE_ARGS=$(python scripts/list_dev_workspace_editables.py)
    if ! is_managed; then
        uv pip install --python "$VENV_PYTHON" --group dev_workspace $EDITABLE_ARGS -e .
    else
        # Managed: prove hardlink reuse of the shared uv cache around the install.
        CACHE_DIR="$(uv cache dir)"
        python finecode_common/src/finecode_common/cache_reuse.py probe --project-dir . --env-dir "$VENV_DIR" --cache-dir "$CACHE_DIR"
        uv pip install --python "$VENV_PYTHON" --link-mode=hardlink --group dev_workspace $EDITABLE_ARGS -e .
        python finecode_common/src/finecode_common/cache_reuse.py verify --project-dir . --env-dir "$VENV_DIR" --cache-dir "$CACHE_DIR"
    fi

    # FINECODE_LOG_LEVEL is set by CI (INFO normally, DEBUG on a debug re-run); it is
    # unset in the devcontainer, where it falls back to INFO.
    #
    # The elapsed line is what makes the wheel-mode win visible in the job log:
    # a cold all-editable install measured ~2h; wheel mode should be minutes.
    # Proves the WM can spawn a server and read its port before prepare-envs
    # depends on it -- a spawn failure here is the wrapper, not the ER.
    "$VENV_PYTHON" -m finecode_jsonrpc._spawn_selfcheck
    PREPARE_ENVS_START=$(date +%s)
    "$VENV_PYTHON" -m finecode prepare-envs --log-level="${FINECODE_LOG_LEVEL:-INFO}"
    echo "prepare-envs elapsed: $(($(date +%s) - PREPARE_ENVS_START))s"
}

if [ -d "$VENV_DIR" ] && is_valid_venv; then
    echo "dev_workspace venv is valid; skipping recreation."
else
    recreate_venv
fi
