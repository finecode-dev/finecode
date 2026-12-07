# WM Server Internals

This guide describes the internal architecture of the Workspace Manager (WM) server — the
`src/finecode/wm_server/` package.  It is aimed at developers working on the WM itself.

For user-facing concepts (Action, Handler, Preset, ER) see [Concepts](../concepts.md).

---

## Overview

The WM server is a long-lived TCP JSON-RPC server.  A single instance is shared by all
clients (LSP server, MCP server, CLI) in a workspace session.  It:

- maintains a `WorkspaceContext` holding the full runtime state
- discovers projects and resolves their configuration
- manages Extension Runner (ER) subprocesses
- dispatches action requests to the appropriate ERs
- broadcasts notifications back to all connected clients

```text
┌─────────────────────────────────────────────────────────────┐
│  Clients  (LSP server │ MCP server │ CLI)                    │
└────────────────────────┬────────────────────────────────────┘
                         │  TCP JSON-RPC
┌────────────────────────▼────────────────────────────────────┐
│  wm_server.py  — dispatch, connection tracking, auto-stop    │
│  _jsonrpc.py   — framing (length-prefixed JSON)              │
└────────────────────────┬────────────────────────────────────┘
                         │
┌────────────────────────▼────────────────────────────────────┐
│  _api_handlers/  — per-method handlers                       │
│  (_workspace, _actions, _runners, _streaming, _helpers)      │
└────────────────────────┬────────────────────────────────────┘
                         │
┌────────────────────────▼────────────────────────────────────┐
│  services/  — business logic                                 │
│  (runner_start_service, run_service/, action_tree, …)        │
└────────────────────────┬────────────────────────────────────┘
                         │
┌────────────────────────▼────────────────────────────────────┐
│  runner/  — ER process lifecycle + JSON-RPC client           │
│  (runner_manager, runner_client, _internal_client_*)         │
└────────────────────────┬────────────────────────────────────┘
                         │
┌────────────────────────▼────────────────────────────────────┐
│  config/  — config reading and domain object construction    │
│  (read_configs, collect_actions, config_models)              │
└────────────────────────┬────────────────────────────────────┘
                         │
┌────────────────────────▼────────────────────────────────────┐
│  domain.py / errors.py / context.py  — pure data models      │
└─────────────────────────────────────────────────────────────┘
```

Dependencies flow strictly downward.  Upper layers may import from lower ones, never
the reverse.

---

## Layers

### `wm_server.py` — TCP server and dispatch

The top-level module.  Responsibilities:

- Starts the asyncio TCP server on a free port and writes the port to the discovery file
  (`.venvs/dev_workspace/cache/finecode/wm_port`) so clients can find it.
- Tracks connected clients in `_connected_clients`.  Auto-shuts down 30 s after the last
  client disconnects, or 30 s after startup if no client ever connects.
- Reads incoming JSON-RPC messages in `_handle_client` and dispatches to:
  - **`_METHODS`** — request handlers (have an `id`, expect a response)
  - **`_NOTIFICATIONS`** — notification handlers (no `id`, no response)
- Runs each request as an `asyncio.Task` so concurrent requests from the same client are
  served in parallel.
- Handles streaming variants of `actions/run` and `actions/runBatch` specially: when a
  `partialResultToken` or `progressToken` is present, routes to dedicated streaming
  handlers that hold a reference to the `asyncio.StreamWriter` to push mid-request
  notifications.
- Catches known error types at the dispatch boundary (`ValueError` → invalid params
  error code, `ActionRunFailed` / `StartingEnvironmentsFailed` → internal error code)
  so unhandled exceptions produce a well-formed error response rather than crashing the
  connection.
- Runs a periodic event-loop lag monitor for the server's lifetime, so the WM records its
  own starvation instead of leaving it to be inferred from an ER-side timeout — see
  [Event-loop lag monitor](#event-loop-lag-monitor-servicesevent_loop_lag_monitorpy).

**Key globals** (module-level, single instance per process):

| Name | Purpose |
|---|---|
| `_connected_clients` | Set of active `StreamWriter`s |
| `_running_partial_result_tasks` | Per-client set of in-flight streaming tasks |
| `_server` | The `asyncio.Server` instance |
| `_discovery_file` | Path to the port file; deleted on shutdown |

### `_api_handlers/` — per-method handlers

Thin layer that validates incoming `params`, calls the appropriate service function, and
shapes the return value.  Should contain no business logic.

| Module | Methods covered |
|---|---|
| `_workspace.py` | `workspace/addDir`, `removeDir`, `listProjects`, `findProjectForFile`, `setConfigOverrides`, `getProjectRawConfig`, `getWorkspacePackages`, `startRunners`, `prepareEnvs`, `reloadConfig` |
| `_actions.py` | `actions/list`, `getTree`, `getPayloadSchemas`, `run` (non-streaming), `runBatch` (non-streaming), `reload` |
| `_runners.py` | `runners/list`, `restart`, `checkEnv`, `removeEnv` |
| `_streaming.py` | Streaming variants of `actions/run` and `actions/runBatch` (with `partialResultToken` / `progressToken`) |
| `_helpers.py` | Shared utilities: project resolution, payload coercion, result formatting |
| `document_sync.py` (service) | `documents/opened`, `closed`, `changed` notifications |

### `services/` — business logic

Each service module is a collection of related functions (not classes).  They receive
`WorkspaceContext` and perform one cohesive task.

| Module | Responsibility |
|---|---|
| `runner_start_service.py` | Public entry point for starting ERs.  Wraps `runner_manager` with auto-prepare-envs on failure. |
| `run_service/` | Action execution — see [Run service](#run-service) below. |
| `action_tree.py` | Builds the hierarchical action tree returned by `actions/getTree`. |
| `document_sync.py` | Syncs open-document state to ERs on restart. |
| `partial_results_service.py` | Manages partial-result token subscriptions for streaming responses. |
| `prepare_envs_service.py` | Creates and installs execution environments. Provides `install_env_for_project` for targeted auto-repair of a single env. |
| `in_flight_runs.py` | Register of runs dispatched and not yet finished, per project.  Maintained in memory regardless of WAL configuration, because recovery consults it to refuse replacing runners that are executing something (ADR-0079). A cancelled delegated child stays in flight until its reply (ADR-0179). |
| `config_reload_service.py` | Configuration recovery (`workspace/reloadConfig`): re-reads a project's config from disk, resolves its presets, then replaces its runners.  The order is load-bearing — preset resolution needs a running `dev_workspace` ER (ADR-0073). |
| `shutdown_service.py` | Cleans up runners and resources on server shutdown. |
| `event_loop_lag_monitor.py` | Samples the WM's own event-loop lag; logs a rate-limited warning carrying runner, process-budget and in-flight-run context when the loop is starved. Diagnostic only. Sampling mechanics are shared with the ER monitor through `finecode_common.lag`. |
| `resource_usage.py` | Builds the read-only `server/getResourceUsage` snapshot from runner counts, budget, in-flight runs, host readers and the lag window. Never waits. |

#### Run service

`run_service/` handles action dispatch end-to-end:

```text
execution_scopes.py   — route to project or workspace executor based on Action.scope
        │
        ├── project_executor.py   — dispatch to a single project's ER
        │
        └── workspace_executor.py — fan out across all projects, collect results
                │
                └── proxy_utils.py — payload/result conversion, project lookup,
                                     partial-result and progress forwarding
```

`proxy_utils.py` is the largest module in the services layer.  It handles:
- converting external payloads to ER-internal formats
- routing file-based requests to the correct project via `find_project.py`
- forwarding `PartialResult` and `ProgressNotification` streams from ERs to clients

When an action is *matrixed* (its handlers bind to concrete per-interpreter
envs produced by interpreter-matrix config expansion, ADR-0047, recognised by
their `matrix_env` key; a plain `interpreter` pin does not make an env a matrix
child), it fans out
per interpreter and returns ONE variant-keyed result (results nested by
interpreter, return codes OR'd) instead of a single un-keyed run — on BOTH
dispatch paths:
- non-streaming: `run_action` fans out via `run_service/matrix_runner.py`,
  running each variant through `proxy_utils._execute_action` and combining
  the serialized `RunActionResponse`s with `matrix_runner._combine_variant_responses`.
- streaming (`finecode run` / `actions/runBatch` with a `partialResultToken`):
  `run_service/matrix_streaming.py` fans out one interpreter-scoped call to
  `proxy_utils.run_with_partial_results` per variant, forwarding each
  variant's live partials tagged with that interpreter (the CLI renders them
  under a per-interpreter sub-heading), and combines the final per-variant
  responses with the same `matrix_runner._combine_variant_responses`.
Non-matrix actions use the existing single/multi-env dispatch path unchanged
on both paths.

#### Stream-prefix completion and abort

A runner invocation's received notification prefix completes through
listeners, aggregation and local output handoff before its received
success/error response is exposed. Ordering: response capture freezes each
subscribed prefix before future resolution; intermediate relays forward
fences without acknowledging, and only the final sink acknowledges after
its local writer handoff. Received runner errors therefore wait for their
prefix; stream faults stay in cause/diagnostics and never become synthetic
success. Aborts settle pending fences with their cause, retire
subscriptions, and join owned tasks through one shielded finalizer;
caller cancellation stays the primary outcome. A consumer that leaves the
run context, or stops reading one of its streams, aborts that stream, so
fences a later runner reply inserts settle at once. No new wire field, token
policy, deadline or queue bound is introduced.

A matrixed action's fan-out can be restricted to a subset of its declared
interpreter axis (ADR-0103): `run`'s `--interpreter` selectors
(and, absent those, each base's config-declared `default_interpreters`
policy) are resolved ONCE per project by
`run_service/run_selection.selected_envs_for_project` (a thin
WM-side wrapper around the pure `config/env_selection.resolve_run_selection`
resolver into selected concrete envs)
at each run entry point (`actions/run`, `actions/runBatch`, both with and
without a `partialResultToken`), then threaded down as a
`selected_envs: set[str] | None` argument to whichever fan-out site
handles the request — `matrix_runner.run_matrix_action` or
`matrix_streaming.run_matrix_with_partial_results` — which derive variants
via `matrix_runner.selected_variants`. `None` (no selectors, every base full)
runs the full axis, unchanged.

### `runner/` — ER process lifecycle and JSON-RPC client

| Module | Responsibility |
|---|---|
| `runner_manager.py` | Start, stop, restart ER processes.  Registers the callbacks an ER can invoke, initializes handlers.  The authoritative place for ER lifecycle state changes. |
| `runner_client.py` | High-level JSON-RPC client API used by services.  Wraps `_internal_client_api` with typed methods (`run_action`, `reload_action`, etc.).  Also defines `ExtensionRunnerInfo` (extends `domain.ExtensionRunner` with runtime fields). |
| `preset_resolution.py` | Resolves a project's py-preset contributions by asking a running `dev_workspace` ER where each preset package lives (`finecode/resolvePackagePath`), then hands the result to `config/read_configs` to merge.  The runner-dependent half of reading a project config. |
| `run_dispatch_bridge.py` | Slot filled by `services/run_service` — see [ER→WM callback slots](#erwm-callback-slots). |
| `knowledge_bridge.py` | Slot filled by `services/knowledge_service`. |
| `wm_bridge.py` | Slot filled by `wm_server.py`, for broadcasting to clients and ER log forwarding. |
| `elicitation_bridge.py` | Slot filled by `wm_server.py`, for putting a question to the client that started the run (ADR-0082). Also serves availability (`can_elicit`). Also owns the registry mapping a streaming run to its originating connection. |
| `_internal_client_api.py` | Low-level send/receive over the `AsyncIOThread`. |
| `_internal_client_types.py` | Protocol types for WM↔ER communication (request/response/notification dataclasses, method name constants). |
| `runner_counts.py` | The one runner-counting implementation and status filter (`count_runners`, `live_runner_pids`), plus `record_runner_peaks`. Neither the lag monitor nor the resource snapshot names a runner status. |
| `finecode_cmd.py` | Builds the command line to launch an ER subprocess. |

#### ER→WM callback slots

An ER originates requests as well as receiving them: it asks the WM to run an
action, to enumerate subactions, to answer a knowledge query, and it pushes log
records and user messages up for display.  Those callbacks are registered on the
runner's JSON-RPC client, so they are received in the `runner` layer — but the
code that answers them lives in `services/` or in `wm_server.py`, above it.

Rather than import upward, `runner` declares a **slot**: a module holding a
`Protocol` of what it needs plus `install()` / `handlers()` / `reset()`.  The
owning layer fills the slot as an import-time side effect
(`run_service/__init__.py` imports `er_dispatch`, `knowledge_service` and
`wm_server` install themselves directly).  Dependencies keep pointing downward
and `wm-layered` stays green with no ignore entry for this surface.

An unfilled slot behaves according to whether its caller needs an answer:
`run_dispatch_bridge`, `knowledge_bridge` and `elicitation_bridge` return `None`
and their callbacks raise, while `wm_bridge` defaults to a null implementation
that drops the notification.  See ADR-0072.

`elicitation_bridge` is the one slot whose traffic goes *back out* to a client
rather than being answered inside the WM, and it is the only place the WM sends
a client a request rather than a notification.  Two consequences worth knowing
before touching it: the question is addressed to the connection that started the
run — never broadcast, which is why the slot also owns the run→connection
registry that `_api_handlers/_streaming.py` writes — and a client that did not
declare the capability at `client/initialize` is never sent one, so the common
non-interactive case costs a typed "nobody could be asked" rather than a
timeout.  See ADR-0082.

#### Runner-client waits hold no thread

`JsonRpcClient` waits for its server process to stop through `LoopAwareEvent`
(`finecode_jsonrpc._loop_event`), whose `wait_async` registers a future on the
running loop.  The synchronous `threading.Event` API stays for callers that need
it.  This matters because the previous `asyncio.to_thread(event.wait)` pinned a
worker of the default executor for the client's whole life.  Python's default pool
has a fixed size (12 on a machine with 8 CPUs under 3.14, `min(32, cpu+4)`); a
dozen or more connected ERs — including leaked ones that never exit — exhaust it,
so every other `asyncio.to_thread` on the same loop queues behind processes that
may never stop.  Two waits per client (main loop and IO loop) made that exhaust
twice as fast.  See ADR-0097.

### `config/` — config reading and domain object construction

| Module | Responsibility |
|---|---|
| `read_configs.py` | Reads and merges `pyproject.toml`, `preset.toml`, and `finecode-workspace.toml`.  Returns raw dicts and `EnvConfig` instances.  Pure — resolving *where* a py-preset package lives needs a running ER, so that step lives in `runner/preset_resolution.py` and calls back into `read_project_config_sources` / `finish_project_config` here.  `read_project_config` is the no-presets path for callers with no runner available. |
| `collect_actions.py` | Builds `Action`, `ActionHandler`, `ServiceDeclaration` domain objects from the raw config dict. |
| `config_models.py` | Dataclasses used for structured config validation via `cattrs`. |

### `domain.py` / `errors.py` / `context.py`

Already documented in detail:

- [`domain.py`](../../src/finecode/wm_server/domain.py) — pure data models; no I/O
- [`errors.py`](../../src/finecode/wm_server/errors.py) — unified `WmError` hierarchy
- [`context.py`](../../src/finecode/wm_server/context.py) — `WorkspaceContext` with full
  lifecycle and concurrency documentation

---

## Key flows

### Workspace initialization (`workspace/addDir`)

```text
workspace/addDir
  → _handle_add_dir  (_api_handlers/_workspace.py)
  → runner_manager.add_workspace_dir
      → scan filesystem for projects (find_project.is_project)
      → read_configs.read_project_config  (raw config → ws_projects_raw_configs)
      → Project added to ws_projects with CONFIG_VALID / NO_FINECODE / CONFIG_INVALID
      → [inside workspace_state_lock] project_init_locks entries created
      → [per project, under project_init_lock]
          → collect_actions.collect_project  (raw config → CollectedProject)
          → start dev_workspace ER via runner_start_service
          → ER resolves presets → runner_manager updates CollectedProject with
            preset contributions and canonical action metadata
          → ws_projects entry upgraded to ResolvedProject
```

### Action execution (`actions/run`)

```text
actions/run
  → _handle_run_action  or  _handle_run_action_with_partial_results_task
  → run_service/execution_scopes.py  (route by Action.scope)
      → project scope:  project_executor.run_action_in_project
      → workspace scope: workspace_executor.run_action_in_workspace
                           → fans out to project_executor per project
  → project_executor
      → proxy_utils: find project, convert payload
      → runner_client.run_action_in_project  (JSON-RPC → ER)
      → ER executes handlers and returns result
      → proxy_utils: convert result back
  → (streaming) partial results / progress forwarded via partial_results_service
```

### Configuration recovery (`workspace/reloadConfig`)

```text
workspace/reloadConfig
  → _handle_reload_config  (_api_handlers/_workspace.py)
  → config_reload_service.reload_config
      → [optional] read_configs.read_projects_in_dir over ws_dirs_paths  (rescan)
      → [per project, under project_init_lock]
          → refuse if a run is in flight in this project (ADR-0079; a cancelled delegated child counts until its reply, ADR-0179)
          → ws_projects_raw_configs.pop(project_dir)   ← every re-read path
                                                          short-circuits on this
          → runner_start_service.start_runners_with_auto_prepare
              → re-read config with presets, collect actions, upgrade to
                ResolvedProject
          → runner_manager.restart_extension_runners   ← replace, per ADR-0073
          → invalidate ws_action_schemas / cached_actions_by_id /
            project_path_by_dir_and_action for this project
```

**The order of the last two steps is load-bearing.** Preset resolution asks the
project's running `dev_workspace` ER where preset packages live, so configuration must
be re-read while the old runners are still up. Stopping them first does not fail
loudly: `preset_resolution` leaves `py_presets_config = None` when no runner answers,
and the project silently loses every preset contribution. See ADR-0073.

If the re-read fails, the configuration that was already in effect is put back — a
failed recovery leaves the project with the old configuration, never with none.

Every control-plane RPC the re-read issues is bounded (`_SHUTDOWN_TIMEOUT_SEC` 10s,
`_ER_CONTROL_RPC_TIMEOUT_SEC` 30s, `_ER_UPDATE_CONFIG_TIMEOUT_SEC` 60s), so a runner
that stops answering makes the recovery fail visibly instead of parking it. The first
timeout also latches `JsonRpcClient.channel_failed`, so the remaining preset lookups
fail immediately rather than each burning another timeout. On the failure branch,
`runner_manager.reap_failed_channel_runners` force-kills and reclaims the budget of any
runner whose channel is latched dead — a recovery that could not reach the replace step
must not leave a dead runner behind. Healthy runners are untouched: a failure for a
config reason still leaves the old configuration in effect.

### ER restart recovery

When an ER crashes or is restarted:

1. `runner_manager` detects the process exit and sets `ExtensionRunnerInfo.status = EXITED`.
2. The next request that needs that ER restarts it, depending on the path it takes:
   - Lazy path (delegated calls and the run path, through
     `runner_start_service.get_or_start_runner_with_auto_prepare`):
     `runner_manager.get_or_start_runner` restarts an `EXITED` runner, within the
     unexpected-exit budget. A runner in another terminal status raises.
   - Pre-start of a top-level run (`proxy_utils._start_runner_or_update_config`): any runner
     that is not `RUNNING` is restarted.
   - File-routed requests into a project that is not yet resolved
     (`find_project` → `runner_start_service.get_or_start_runners_with_presets`): the
     dev_workspace runner is started only when the project has none. An `EXITED` or
     `FAILED` one is not restarted, and the request fails until a batch start or a config
     reload replaces it.
3. After restart, `document_sync.py` re-sends open-document state from
   `WorkspaceContext.opened_documents` so the ER has the current file contents.

### ER process termination

An ER OS process is stopped one of three ways, depending on whether it still
has a live RPC channel:

- **Graceful** (`runner_manager.stop_extension_runner`, called for
  `RUNNING`/`REPAIRING` runners): sends `shutdown` then `exit` over the RPC
  channel and waits up to `_STOP_TIMEOUT_SEC` (10s) for
  `JsonRpcClient.server_process_stopped` to fire. If it doesn't fire in time,
  this path only **logs a warning — it does not force-kill**. The ER already
  has the exit request and may legitimately still be tearing down its own
  spawned subprocesses (e.g. a package-manager invocation); killing it mid
  cleanup risks orphaning exactly the children a slower-but-graceful exit
  would have reaped itself. `shutdown_service.on_shutdown` stops every such
  runner **concurrently** (`asyncio.gather`), not one at a time — it runs
  synchronously inside the WM's own event loop, so a sequential sweep would
  block the whole server for `N × _STOP_TIMEOUT_SEC` in a workspace with many
  runners, which is indistinguishable from a hang to anyone watching.
- **Unanswered `shutdown`** (`stop_extension_runner`): if the `shutdown`
  request itself comes back as a `BaseRunnerRequestException` (a
  `ResponseTimeout` or `ServerStoppedError`), the channel cannot be used to
  stop the runner cooperatively. This path logs a warning and calls
  `force_kill()` directly, skipping the `exit` notification and the
  `_STOP_TIMEOUT_SEC` wait. This is distinct from the graceful bullet above: a
  runner that *answered* `shutdown` has the `exit` request in hand and keeps the
  full timeout; one whose channel failed has no cooperative stop to wait for.
- **Force-kill** (`JsonRpcClient.force_kill()` — POSIX: `os.killpg` on the
  process group, since ERs are spawned with `start_new_session=True`;
  Windows: `taskkill /F /T`): used only where there is no live RPC channel to
  ask cooperatively:
  - `_start_extension_runner_process` calls it on any start-attempt failure
    (port handshake timeout, debug-port timeout, connect failure) — the OS
    process may already be spawned even though the ER never became reachable.
  - `runner_manager._start_runner`'s abandon path (`_abandon_start`) calls it
    whenever a start attempt ends before the runner reached `RUNNING` — by
    failure, timeout or cancellation, at any step. Such a runner was never
    sent `shutdown`/`exit`, so there is no graceful cleanup to interrupt. The
    same path marks an `INITIALIZING` runner `FAILED`, releases its
    `initialized_event` and reclaims its budget (ADR-0097).
  - `stop_extension_runner` on an unanswered `shutdown` (the bullet above).
  - `shutdown_service.on_shutdown` calls it on any runner still
    `INITIALIZING` when the WM itself shuts down — this covers a shutdown
    racing with an in-flight start attempt that hasn't hit its own timeout
    yet. `runner.client` is attached immediately after construction (before
    `start()` is even called) specifically so this sweep always has a handle,
    regardless of how far the start attempt got.
  - `runner_manager.reap_failed_channel_runners`, called from
    `_reload_project_config`'s failure branch, force-kills every runner of the
    project whose `client.channel_failed` latch is set. A recovery can fail
    before it reaches the replace step (the config re-read asks the running ER
    first); without the reap, a runner whose channel died there would survive
    as an orphan holding its budget. Healthy runners are left running, so a
    recovery that failed for a config reason still leaves the old configuration
    in effect.

`JsonRpcClient.channel_failed` is a one-way latch set when a bounded RPC times
out or the inbound queue closes; once set, every later `send_request` fails
immediately with `ServerStoppedError` instead of waiting out another timeout. It
is what keeps a preset-heavy recovery to a single timeout, and what the
recovery-failure reap keys on.

### Combined subprocess-concurrency budget

ER startup and subprocess work are two phases of the same fleet, and both are CPU/IO-heavy, so the
WM sizes them from **one** machine-bound total instead of letting each claim a full
`machine_subprocess_budget()`. `WorkspaceContext.__post_init__` resolves `SubprocessBudgets` once
(`services/process_budget.py:resolve_subprocess_budgets`) and splits it in half — `startup_cap =
total // 2` for the ER-startup semaphore, the remainder for the process budget, both floored at
`1`. The "-1 core for the WM" headroom therefore holds in aggregate:
`startup_cap + work_cap ≤ machine_subprocess_budget()`. The two budgets stay **separate objects** —
a run holding work slots must never block on the startup cap to start the ER it fans into
(ADR-0090).

The total is `FINECODE_MAX_CONCURRENT_PROCESSES` if set, otherwise `machine_subprocess_budget()`
(CPU-affinity-aware core count minus one). There is no CLI flag and no `finecode-workspace.toml`
entry: it is a property of the machine, and it protects the WM server's whole lifetime. The
resolved total and both derived caps are logged at INFO once, at construction. See ADR-0093.

On a host whose split lands on `work_cap = 1` (e.g. 3 CPUs: startup 1 / work 1), the stall
escape can grant one slot over budget when nothing moves for 30 s — so `granted ≤ work_cap + 1`.
This is the whole overshoot: every lease is one non-nested unit of work (ADR-0102), and the
escape is the only path above the budget.

### ER startup concurrency

`_start_runner` holds `WorkspaceContext.er_startup_semaphore` from just before spawning the ER
process until the runner reaches **RUNNING** — the whole start burst: process spawn, interpreter
init and imports, the `initialize` RPC, `get_runner_info`, preset resolution and
`updateConfig` (ADR-0063 already counted the import burst as part of startup; ADR-0100 widens the
gate to the whole burst). This bounds how many ERs may be anywhere between spawn and RUNNING at
once, across every trigger (workspace init fanning out across projects, a matrixed `run` fanning
out across interpreter children, the lazy env wave inside `run_tests`, and `prepare-envs`' own
runner-start step), since they all call through `_start_runner`. The slot is released before the
first action dispatch: action execution stays outside the gate, a separate and far more variable
resource cost than the burst this cap targets. `_start_runner` records the runner as INITIALIZING
before acquiring the startup slot, so a `starting=N` count in a lag line is mostly requests queued
on the semaphore, not processes.

An ER that starts while its runner is INITIALIZING can send a back-channel request that waits on
another runner, the process budget, knowledge extraction or a human, and answering it requires
the slot-holder's own slot — so such methods **yield** the slot on entry
(`_yield_startup_slot`), letting the wait be served by another task. `_start_extension_runner_process`
classifies every registered method into `_STARTUP_SLOT_YIELDING_METHODS` (run dispatch, lease,
getActionsForParent, knowledge, applyEdit, elicit) or `_STARTUP_SLOT_NEUTRAL_METHODS` (synchronous
ws_context reads, local publishes, requests to the runner itself); an unclassified method fails
open at runtime (yields and warns), and the classification is asserted by the test suite. On the
normal path nothing yields, because the ER's own `updateConfig` calls only neutral methods
(ADR-0100).

Opportunistic action metadata never starts a runner (ADR-0104). Subaction
enumeration, `actions/list`, and the non-target tail of nested name resolution
read the handler env's per-venv cache file (`<venv>/cache/finecode/action_meta.json`)
and run a one-shot `dump-action-meta` in that env's interpreter on a miss.
Import failures and transient env failures are memoized in memory; skew (an ER
without the subcommand) is persisted per ER identity for wheel-installed ERs
and held in memory for editable ones. Dumps are deduplicated per venv, owned
by no caller, and hold the startup semaphore — so `getActionsForParent` keeps
yielding. A report from the handler env's own ER replaces a cached value (with
a WARNING on identity disagreement); needed paths keep today's semantics.

This is what fixes `Didn't get port in 30 seconds` failures on constrained machines: without it, a
workspace-wide `run` can attempt far more concurrent ER spawns than the machine can schedule
promptly, delaying some ERs' port handshake past the hardcoded 30s window in
`finecode_jsonrpc.client._connect_to_server_io`. The spawn→RUNNING span also bounds the
post-connect pool (`initialize` / `updateConfig`), which previously ran ungated and starved the gated
spawns on small hosts (ADR-0100). See ADR-0063 for why the cap stays a *separate* budget from the
process budget below: the WM starts runners lazily *inside* a fan-out, so a run holding
process-budget slots must never have to wait on the same budget to start the very ER it is
fanning out into — that would deadlock (ADR-0090).

The cap is sized once, when `WorkspaceContext` is constructed, as half of the combined budget
above — there is no dedicated env var for it. There is no CLI flag either, since this cap isn't
scoped to one command's request — it protects the WM server's whole lifetime and every client that
triggers ER starts against it. The resolved cap is logged at INFO once, at construction.

Several diagnostics accompany a start, all carrying their `*_ms` values in the message text. A
start whose spawn-to-connected time is at or above `SLOW_START_WARN_SEC` (10 s) is logged at
WARNING by `_start_extension_runner_process`, carrying `spawn_to_output_ms`, `spawn_to_port_ms`
and `spawn_to_connected_ms` plus the host's memory/IO pressure; a faster start is logged at DEBUG
with the same fields. When the port handshake itself times out, the `ServerFailedToStart` message
names the timeline (when it was spawned, whether the server produced any output, when its port
line arrived) and a snapshot of the spawned server's processes at the deadline
(`finecode_jsonrpc._proc_snapshot`), followed by the stdout/stderr tails; the failing-start log
line also carries `spawned_ago_ms` and host pressure. The snapshot is per-platform: on POSIX the
server is spawned with `start_new_session=True`, so its pid is its process group and every member
is listed (including children reparented after their parent exited); on Windows there is no process
group, so the process tree rooted at the spawned pid is listed by parent pid, with no `state=`
(psutil reports `running` for nearly every Windows process — see issue 43 for the Job Object
replacement that would make the membership a spawn-side record). A start that reaches RUNNING logs
`Runner <id> ready: connected_to_running_ms=… spawn_to_running_ms=…` (DEBUG, WARNING at
≥ 10 s total); a start abandoned before RUNNING logs `Runner <id> abandoned:`
`connected_to_abandon_ms=…` when its channel had connected. `initialize` / `updateConfig` failures
get WARNING lines at their source (`initialize failed slot_held=…` / `updateConfig failed
pass=first|second|other slot_held=…`) so the failure is countable in the log even when a catcher
collapses or swallows it. See ADR-0097 and ADR-0100.

### Process budget

The WM owns a single machine-wide budget of subprocess *work slots*,
`services/process_budget.py:ProcessBudget`, sized as the work half of the combined budget above
(`total − startup_cap`). ERs lease
slots from it per unit of work (over `finecode/leaseProcessBudget` / `finecode/releaseProcessBudget`):
one per bounded subprocess (`ICommandRunner.run`), one per `IProcessExecutor` task, and one per
explicit `IWorkSlots.acquire()` scope. A run that spawns nothing holds nothing. There is no target
push — each ER's gate is a fixed per-ER ceiling, and every acquire owns exactly the WM lease it
returns, which keeps the stall-escape latch attached to the process that actually holds it.

Leases never wait on another run by construction: parents hold no slots, so a child always has
something to run in. The `nested` escape is dead code — no ER sends a nested lease any more
(removal: issue 65).

A waiting lease that has seen no budget movement for `STALL_ESCAPE_SEC` (30 s) is granted one
slot over the budget, with a WARNING naming the waiting runner, how long it waited and the
current holders. At most one stall escape is outstanding at a time, so `granted ≤ work_cap + 1`.
See ADR-0090 and ADR-0102.

`ProcessBudget.snapshot()` returns the point-in-time view (`size`, `granted`, `waiting`,
`stall_escape`, per-runner `holders`, `peak_granted`, `peak_waiting`) without taking the
condition. Waiting means leases not yet granted — records with `granted == 0`, whether parked
in `wait()` or queued for the condition's lock. The waiting peak is raised where the loop
decides to wait and stored when a snapshot observes it, so a burst seen only by a snapshot
stays. A cancelled waiter removes its own record (and its runner's key when emptied), so no
phantom waiter survives a cancelled `prepare-envs`.

A cancelled or failing acquire leaks nothing: the local slot is returned at once and a grant
already on the wire is released by a background cleanup, while a failed lease keeps the local
slot and runs locally — a throttle never refuses work.

Every lease is logged at DEBUG (`Process budget lease run=… action=… project=… requested=…
nested=… granted=… in_use=…`), naming the run that holds it, so a stuck slot has an owner.

The WM leases from the same budget for subprocess work of its own: each env version check
(`runner_manager.check_runner_within_budget`, used by `prepare-envs` and `runners/checkEnv`)
holds one non-nested slot under the owner id `wm:env-version-check` while its interpreter
runs. `prepare-envs` checks every project's env at once, and unbounded, the interpreters
overload the machine until healthy envs miss the check's deadline — and a failed check gets
the env deleted and recreated. A timed-out check is also retried with a longer deadline
(`VERSION_CHECK_TIMEOUTS_SEC`) before the env is declared invalid, and every invalid verdict
carries its reason into the `prepare-envs` warning.

`OrchestrationPolicy.max_recursion_depth` bounds orchestration at every entry point: the
project executor, and both workspace fan-out entries (`WorkspaceExecutor` and the streaming
batch handler). Each refuses a call whose caller is already at the limit. There is **no width
refusal**: a nested fan-out's width can never exceed the workspace's project count, so a width
cap would measure the workspace rather than a runaway. Subprocess width is bounded at the leaf
by the process budget above — see ADR-0095, which supersedes ADR-0067's width decision.

### Auto-repair (`install_env_for_project`)

Triggered when `runner_manager.update_runner_config` receives error `-32001` from the ER
(missing package or stale entry points).  Runs the same `CreateEnvsAction` + `InstallEnvsAction`
sequence as `prepare-envs` — scoped to the affected env — then restarts the ER via
`restart_extension_runner`.  The only difference from a manual run is which runner executes
those actions; see [Automatic env repair](../guides/preparing-environments.md#automatic-env-repair)
for the routing rules. The same repair also covers two startup failures of an env
the run needs: a missing venv (`NO_VENV`) and an ER that crashed before publishing
its port. Timeouts and unselected matrix children are never repaired, and each
repair runs at most once per start attempt.

---

## Infrastructure

### Discovery and startup serialization (`wm_lifecycle.py`)

Clients find the WM server by reading the port from the discovery file.
`wm_lifecycle.py` provides:
- `discovery_file_path()` — canonical path for the shared server
- `running_port()` — reads the file and verifies the port actually accepts connections
- A `FileLock` to serialize concurrent startup attempts across processes


### Reconnection and server replacement (ADR-0074)

`ApiClient` reconnects when its connection drops: bounded exponential backoff with
jitter, re-reading the discovery file each attempt because a restarted WM listens on a
new port. Requests that were in flight fail and are never retried — an action may have
published an artifact before the drop, and the client cannot tell how far it got.

Restoring the socket is not the success condition. `configure_reconnect(policy,
on_reattach=...)` takes the session-setup routine that `connect()` also calls, so
first-connect and reconnect cannot drift; a client whose re-attach fails reports itself
disconnected rather than connected. Each surface supplies its own: the MCP server
re-adds its workspace dir and invalidates the tool list, the LSP server re-adds its
folders and re-supplies open documents (which it mirrors locally for exactly this
reason), the CLI in shared-server mode re-adds its dir and re-subscribes to logs.

`wm_lifecycle.replace_running_server()` is the WM-replacement sequence: shutdown, poll
until the port is free, start, wait ready, wait for the client's *next* connection.
It lives here rather than in a client surface because a server cannot define its own
replacement — the one recovery operation that is not a WM method.

### Write-Ahead Log (`wal.py`)

`WalWriter` appends run lifecycle events for external readers (ADR-0015), and
nothing in the WM replays them. `wal_writer` is `None` when WAL is disabled.
Plain dispatches and delegated streaming runs
(`ProjectExecutor.run_action_with_partial_results`) record lifecycle events,
while client, batch and matrix streaming record none. One run id is minted per
call, and a terminal event describes one dispatch, so a run id can carry zero,
one or several terminal events. Terminal-event gaps kept for parity with the
plain path are tracked in #913.

### Event-loop lag monitor (`services/event_loop_lag_monitor.py`)

A single `asyncio` task samples the delay between when it was due to run and when the loop
actually ran it — `lag = loop.time() - next_due` — every 0.5 s.  It is the only place from
which the WM can see its own starvation: when the loop is busy with a long synchronous
callback, with ER or subprocess fan-out, or with external CPU pressure, the WM's own RPC
replies are late but nothing in the WM otherwise records why.

When lag exceeds 1 s the monitor logs one `WARNING` per 30 s cooldown carrying the lag and
the evidence a reader needs to attribute it:

- **What the WM consumed over the late window** (previous sample → this one):
  `wm_cpu_ms` / `wm_cpu_pct` (process CPU time, all WM threads) and the
  `voluntary_switches` / `involuntary_switches` deltas from `getrusage`.  CPU close to the
  window means the WM's own code held the loop (a long synchronous callback, or a WM
  thread holding the GIL); CPU near zero with a jump in involuntary switches means the WM
  was runnable but the OS gave the CPU to other processes; CPU near zero with many
  voluntary switches means the loop was blocked waiting, typically on synchronous I/O.
- **How contended the host was**: `load_1m` against `cpu_count` (affinity-aware).
- **The host's memory and IO pressure**: `mem_available_mb`, `swap_used_mb` and the PSI
  `psi_memory_full_avg10` / `psi_io_full_avg10` / `psi_cpu_some_avg10` averages (read by
  `wm_server/host_pressure.py`).  A swap-bound or page-cache-thrashing host stalls every process
  on it, and that context is what separates the WM's own slowness from external pressure.
- **How much work was queued on the loop**: `ready_callbacks`, the stdlib loop's ready
  queue length — a flood of short callbacks lags the loop without any single long one.
- **What the WM was doing**: `runners_starting` (ERs `INITIALIZING` or `REPAIRING`),
  `runners_running`, `budget_granted` / `budget_total` from the process budget, and
  `in_flight_runs`.

Every value is written into the message text, because the file log and the client log
stream render only the message; the same values are also bound as loguru `extra` fields
for structured consumers such as the OTel sink.  Values the platform cannot provide
(`getrusage` and the load average on Windows, the ready queue on non-stdlib loops) read
`n/a` / `None`.  When lag drops back, a single `INFO` record closes the episode: how long
the stall lasted, how many samples lagged and the worst lag among them, how many warnings
the cooldown suppressed, and the WM CPU and context-switch totals over the whole episode
(`max_lag_ms`, `lagging_samples`, `episode_*`).  Read the recovery line, not the warning,
to judge a stall's size — the cooldown hides the later samples, which are often the
worst.  A healthy loop produces nothing at all.

It is diagnostic: it leases nothing, takes no lock, and nothing depends on it running.  The
sample interval, threshold and cooldown are module constants (`SAMPLE_INTERVAL_SEC`,
`WARN_THRESHOLD_SEC`, `WARN_COOLDOWN_SEC`).  `wm_server.start` launches it and
`wm_server.stop` cancels it.

The sampling mechanics (usage deltas, episode accounting, the rearm-from-wake sampler)
live in the `finecode_common.lag` package, shared with the ER-side monitor
(`finecode_extension_runner.er_lag_monitor`, owned by `ErServer`, started from the
`initialize` exchange). The WM adapter owns the WM messages, thresholds, lifecycle and
resource-peak folding; the ER adapter owns the D9 thresholds, its own messages and
lifecycle. Neither adapter holds the other's state.

The monitor keeps the recent samples (600 s window, `LAG_WINDOW_MAX_SEC`) and reports a
`LagSummary` over a caller-chosen window (`lagWindowSec`, default `LAG_WINDOW_DEFAULT_SEC`
= 30, capped at 600): `latest_ms` (last sample), `max_recent_ms` (window maximum) and
`pending_ms` (how overdue the monitor's own next sample is, `None` before `run()` starts
and after it exits). After a stall the handler task and the monitor's sleeper resume in
arbitrary order: if the handler runs first, neither latest nor the window max contains the
stall that delayed the request — but `pending_ms` does. The window max is what makes a
stall visible to the *next* poll, provided the window covers the poll interval. `run()` also
samples host memory after every `observe()` and folds the swap max / available min into the
peaks; a failing host reader logs one warning per monitor instance and sampling continues.

### Resource-usage snapshot (`services/resource_usage.py`)

`server/getResourceUsage` returns one snapshot of what the WM is doing and what it costs.
Definitions:

- *Project total*: `len(ws_context.ws_projects)` — every project the WM has discovered,
  resolved or not.
- *Running project*: ≥ 1 runner `RUNNING` in `ws_projects_extension_runners[path]`.
- *Active project*: `ws_context.in_flight_runs[path]` non-empty. Covers ER-originated
  nested runs (they go through `track`). Does **not** cover WM work that is not a run
  (env version checks, `prepare-envs` steps, LSP start/recheck) — that shows only in
  `workSlots.holders`.
- *Starting runner*: INITIALIZING or REPAIRING.
- *Active runner*: `ExtensionRunnerInfo.active_requests > 0`, the number of
  `run_action`/`run_handlers` requests sent and not yet answered. An active project
  with no active runner means its run is queued (startup cap, budget, or WM-side
  dispatch) — reported, never derived.
- *Startup slots*: `total = subprocess_budgets.startup_cap`; `used` = runners with
  `startup_slot_release is not None`; `waiting` = runners with
  `awaiting_startup_slot`; `free = max(0, total − used)`.
- *Work slots*: `total = size`; `used = granted`; `waiting` = leases not yet granted —
  records with `granted == 0`, whether parked in `wait()` or queued for the condition's
  lock; `free = max(0, total − used)`; `stallEscape` = an escape lease is outstanding,
  in which case `used` may be `total + 1`.

Cost and safety posture: the snapshot never waits — no lock, no lease, no ER request, no
runner start, no in-flight entry. `includeProcesses` runs the footprint walk
(`wm_server/process_footprint.py`) in the default executor from a target list built on the
loop (the thread never reads `WorkspaceContext`), one walk at a time — released when the
walk's thread finishes, not when the request ends. The walk attributes group ∪ ppid trees
(VmRSS + VmSwap), reports untracked ERs — still WM children but referenced by no runner —
as their own rows, leaves ERs no longer parented by the WM invisible, performs no untracked
detection on Windows (an untracked ER counts in the WM row there), and delays WM exit by at
most one walk. Only the process's own (leaf) cgroup is read: a limit set on an *ancestor*
cgroup reads as `memoryMaxMb: null`.

Peaks are raised only where a count rises: `record_runner_peaks` (first statement inside
`_start_runner`'s `try`, and after `initialized_event.set()`), `_StartupSlot`'s `on_queued`,
`in_flight_runs.track`'s `try`, the budget's own grants/wait points/snapshot store, and host
sampling. The hooks never raise into the code they observe (`record_runner_peaks` logs once
per context and latches `hook_failed`; WM-state peaks print as `max(stored, current)`).

Memory pressure (`host_pressure.memory_pressure_reasons`) holds while any reason holds,
compared inclusively against fixed constants (not configurable in v1):

```python
MEMORY_PRESSURE_PSI_FULL_PCT = 10.0
MEMORY_PRESSURE_AVAILABLE_PCT = 5.0
MEMORY_PRESSURE_SWAP_USED_PCT = 90.0
```

- `"psi"` iff PSI `memory full avg10 >= 10.0`.
- `"memoryExhausted"` iff available memory is at most 5% of total **and** swap is
  absent (`swapTotalMb == 0`) or at least 90% used. Swap alone is not pressure:
  Linux leaves cold pages in swap on healthy hosts, so a swap-only clause would
  fire constantly. Unknown swap (`swapTotalMb is None`) never counts.
- Unevaluable (no PSI **and** no usable memory figures) returns `None`, distinct
  from the empty tuple that means "evaluated, not pressured".

The snapshot reports it as `host.memoryPressure` (null when unevaluable, else
`{"active", "reasons"}`), and folds PSI `memory full avg10` into
`peaks.hostPsiMemoryFullMax` everywhere host peaks are sampled (the snapshot and
the lag monitor's `_sample_host`). Limitation: the predicate reads host-wide
`/proc/meminfo` and `/proc/pressure/memory`. A container that thrashes against
its own cgroup `memory.max` while the host is fine does not trip it;
cgroup-scoped PSI is follow-up work.

---

## Error handling conventions

- All WM domain errors are defined in `errors.py` and rooted at `WmError(Exception)`.
- Run failures become client errors at five boundaries, not one: the plain dispatch
  boundary in `wm_server.py` (`_handle_request_task`, covering non-streamed
  `actions/run` and every other plain request) plus four task wrappers in
  `_api_handlers/_streaming.py` (`_handle_run_action_with_partial_results_task`,
  `_handle_run_batch_with_partial_results_task`,
  `_handle_run_action_with_progress_task`,
  `_handle_run_batch_with_progress_task`). Each wrapper has an `ActionRunFailed`
  and a `StartingEnvironmentsFailed` branch; the plain boundary adds
  `ServerFailedToStart` (ER boot stalls arrive there under pressure). Ten branches
  in total, all served by one helper: `_api_handlers/_run_failure.py`
  `client_message(log_prefix, message)`, which reads host memory state once, logs
  it as structured extras every time, and appends
  `[host under memory pressure: …]` to the message while the predicate holds.
  The read is wrapped: a reader failure logs today's line unchanged and returns
  the message undecorated, so a diagnostic can never replace the failure
  response (and the client never hangs without a reply). The reading is host
  state when the WM answers, not at the moment the ER request timed out —
  fail-fast batches tear down siblings before the boundary is reached.
- Unknown `Exception` subtypes fall through to a generic `-32603` response with
  `logger.exception`.
- Services raise typed errors; API handlers let them propagate to the dispatch boundary
  rather than catching and re-wrapping.
- `ConfigurationError` and `PresetPackageNotInstalledError` re-exported from
  `config_models.py` for backward compatibility — new code should import from `errors.py`.
