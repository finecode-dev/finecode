# FineCode DevContainer

This directory contains the DevContainer configuration for developing FineCode in a reproducible environment.

- `devcontainer.json`: Main configuration file for VS Code DevContainers.
- `docker-compose.devcontainer.yml`: Compose service definition for the main workspace container.

## Node.js

Node.js 22 is a runtime dependency of `setup_system` handlers that install
npm-distributed tools (e.g. pi coding agent, which rejects Node older than
22.19.0). The base image already ships `nvm` itself (no Node version installed), so
`setup-node.sh` installs Node 22 through that pre-existing `nvm` in
`postCreateCommand`. Because Node is installed via nvm under
the `vscode` user, `npm install -g` works without sudo.

## Local observability stack (opt-in)

The devcontainer includes the repository-level `docker-compose.otel.yml`, but all of
its services (OTel Collector, Jaeger, Tempo, Prometheus, Loki, Grafana) are gated
behind the `otel` Compose profile and stay **down by default** — the devcontainer
starts lightweight (workspace).

Bring the stack up either way:

- **Persistent** — set `COMPOSE_PROFILES=otel` in `.env` (see `.env.example`), then
  (re)open the devcontainer. Docker Compose reads `.env` automatically, so no manual
  pre-start or CLI flags are needed.
- **On demand** — run `scripts/observability.sh up` on the host (the devcontainer does
  not mount the Docker socket); `scripts/observability.sh down|status` to manage it.

WAL events are recorded on disk regardless of whether the stack is running, so you can
bring it up later and ingest the history retroactively. See
[ADR-0052](../finecode_internal_docs/adr/0052-observability-stack-opt-in-via-compose-profile.md).

## Multiple workspaces

The container can hold several workspaces (one per agent) as siblings under
the layout root; each runs its own WM from its own source. When more than one
exists, open each workspace folder with the interpreter the
`finecode.devWorkspacePythonPaths` map assigns it (see [Developing
FineCode](../docs/guides/developing-finecode.md#multiple-workspaces)), so every
folder reaches its own server.

The backends that may isolate a workspace are judged by one contract:
see [Workspace isolation contract](../docs/guides/workspace-isolation-contract.md).

## Persistent WM server

`FINECODE_WM_AUTOSTART=1` is set in `.env.example`, so `postStartCommand` runs
`start-wm-server --detach --keep-alive` on every container start, via
`start-wm-server.sh`. The workspace stays warm across commands instead of rebuilding
its config and runners each time. Comment the variable out to go back to a server
per client; the script is also a no-op when the `dev_workspace` venv does not exist
yet.

Changing the variable needs the container **recreated**, not reopened — Compose
resolves `.env` into a container's environment only when that container is created
(the same caveat as `FINECODE_OTLP_ENDPOINT` above; see [Developing
FineCode](../docs/guides/developing-finecode.md#local-observability-stack) for the
rebuild commands).

What comes with a keep-alive server — resident extension runners, a fixed log level,
and why a server started lazily after a crash is not one — is described under
[`start-wm-server`](../docs/cli.md#start-wm-server). Re-run
`sh .devcontainer/start-wm-server.sh` to get the persistent one back.

The server and its extension runners run with the defined workspace
environment (see [Developing
FineCode](../docs/guides/developing-finecode.md#defined-workspace-environment)),
not with the environment `postStartCommand` gives the script: the serving WM
re-executes itself with exactly the builder's mapping, whatever client
started it. Anything a terminal's rc files add beyond the mapping is
missing from tools by design. A running server keeps the environment it
started with: a changed workspace configuration reaches it only after a
container restart, or after `python -m finecode stop-wm --shared-server`
and re-running the script (extension runners pick up a changed
configuration when they restart).

Assistant executables live in recorded installation directories outside
every home: `/opt/finecode-installations/home` (created by
`setup-installations.sh`, owned by the container user) and nvm's
`current/bin`. `postCreateCommand` runs `setup-installations.sh` after
`setup-node.sh` and before the first WM start: it links the `fd`/`rg`
helpers (Debian `fd-find`/`ripgrep`, installed only when missing) into the
installation `.local/bin`, keeps Pi's already-downloaded copies in
`<ws>/home/.pi/agent/bin` as assistant state that FineCode never writes,
and records both directories, the installation home and (when set)
`FINECODE_OTLP_ENDPOINT` in `finecode-workspace-user.toml` via
`scripts/record_installations.py`. The record is append-only: an equal
record is a no-op, a conflicting one refuses naming both sides, and the
way to replace it is to delete the `[installations]` table and run setup
again. `remoteEnv.PATH` starts with the installation `.local/bin`, so a
new terminal resolves `claude` there and `pi` from nvm's `current/bin`.

## Profiling the WM with py-spy

When the WM looks stalled, `py-spy` shows what its threads are doing without
restarting it or changing its code. It lives in the root `dev_workspace` group, so
it is at `$(scripts/fc-env env-path . dev_workspace)/bin/py-spy` after `prepare-envs --env=dev_workspace`
(or `scripts/setup-dev-workspace.sh`).

Use `sudo`: Yama's `ptrace_scope=1` lets a process attach only to its own
children, and the `vscode` user has no effective caps even with `SYS_PTRACE` in the
container's bound set. `sudo` also resets `PATH`, so invoke the binary by path from
the repo root.

```bash
# find the pid — a dedicated WM, or the shared keep-alive one
pgrep -f 'start-wm-server --port-file'
pgrep -f 'start-wm-server.*--keep-alive'

# one stack dump per thread
sudo "$(scripts/fc-env env-path . dev_workspace)/bin/py-spy" dump --pid "$PID"

# a 90-second flame graph
sudo "$(scripts/fc-env env-path . dev_workspace)/bin/py-spy" record --pid "$PID" --duration 90 --output wm-profile.svg
```

`--subprocesses` is deliberately left off: it would fold every Extension Runner into
the WM's flame graph. Profile an ER separately by pointing `--pid` at it.
