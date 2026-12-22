# FineCode WM Server Protocol

The FineCode Workspace Manager Server (WM Server) is a TCP JSON-RPC 2.0 service that manages the WM state
(projects, configs, extension runners). Any client — LSP server, MCP server, or CLI — can
connect to it.

## Transport

- TCP on `127.0.0.1`, random free port
- Content-Length framing (same as LSP): `Content-Length: N\r\n\r\n{json_body}`
- Discovery: port written to `.venvs/dev_workspace/cache/finecode/wm_port`
- Auto-stops when the last client disconnects (after a 30s grace period by default, configurable via `--disconnect-timeout`) or if no client connects within 30 seconds after WM Server startup

## JSON-RPC 2.0

**Request** (client -> server, expects response):

```json
{"jsonrpc": "2.0", "id": 1, "method": "workspace/listProjects", "params": {...}}
```

**Response** (success):

```json
{"jsonrpc": "2.0", "id": 1, "result": {...}}
```

**Response** (error):

```json
{"jsonrpc": "2.0", "id": 1, "error": {"code": -32002, "message": "Not yet implemented"}}
```

Run failures (`ActionRunFailed`, `StartingEnvironmentsFailed`, and ER boot stalls
that arrive as `ServerFailedToStart`) carry a `[host under memory pressure: …]`
suffix on the message while the host is under memory pressure, so the CLI's
`API error` line names the host state beside the failure. The note is appended
at the boundary where the failure becomes a client error; the log line always
carries the same state as structured extras either way.

**Notification** (no `id` field, no response expected):

```json
{"jsonrpc": "2.0", "method": "documents/opened", "params": {...}}
```

Method names use LSP-style domain prefixes: `workspace/`, `actions/`, `documents/`,
`runners/`, `server/`.

All field names in params and results use **camelCase**.

---

## Methods

### `workspace/` — Workspace & Project Discovery

#### `workspace/listProjects`

List all projects in the workspace.

- **Type:** request
- **Clients:** LSP, MCP, CLI
- **Status:** implemented

**Params:** `{}`

**Result:**

```json
[
  {"name": "finecode", "path": "/path/to/finecode", "status": "CONFIG_VALID"}
]
```

---

#### `workspace/findProjectForFile`

Determine which project (if any) contains a given file.  The LSP server uses
this helper when a document diagnostic request arrives; it avoids having to
list all projects and perform path comparisons itself.

- **Type:** request
- **Clients:** LSP
- **Status:** implemented

**Params:**

```json
{"filePath": "/abs/path/to/some/file.py"}
```

**Result:**

```json
{"project": "/abs/path/to/project"}
```

Returns `{"project": null}` if the file does not belong to any known project.

---

#### `workspace/addDir`

Add a workspace directory. Discovers projects, reads configs, collects actions,
and optionally starts extension runners.

> **Design note:** Ideally, workspace directories would be a single shared
> definition independent of which client connects (LSP, MCP, CLI). Currently,
> each client calls `workspace/addDir` with its own working directory, so the
> WM Server's workspace is the union of what clients have registered. This is a
> known simplification — a future improvement would introduce a workspace
> configuration file or a dedicated workspace management layer so that the set
> of directories is not environment-specific.

- **Type:** request
- **Clients:** LSP, CLI
- **Status:** implemented

**Params:**

```json
{"dirPath": "/path/to/workspace", "startRunners": true, "projects": ["my_project"]}
```

`startRunners` is optional (default: `true`). When `false`, the server reads
configs and collects actions without starting any extension runners. Use this
when runner environments may not exist yet (e.g. before running `prepare-envs`).
Actions are still available in the result so clients can validate the workspace.

`projects` is optional. When provided, only the listed projects (by name) will
be config-initialized and have their runners started. All other projects in the
directory are still discovered (added to WM state) but skipped for
initialization. This avoids the cost of reading configs and spawning runner
processes for projects that are not needed.

Calling `workspace/addDir` again for the same `dirPath` with a different
`projects` filter (or with `projects` omitted) will initialize the previously
skipped projects — the call is **incremental**, not idempotent. Only projects
that have not yet been config-initialized are processed on each call. This makes
it safe to issue a filtered call followed by an unfiltered one.

**Result:**

```json
{
  "projects": [
    {"name": "my_project", "path": "/path/to/my_project", "status": "CONFIG_VALID"}
  ]
}
```

The `projects` list contains only the projects initialized during **this call**,
not all projects in the workspace.

`status` values: `"CONFIG_VALID"`, `"CONFIG_INVALID"`

**Errors:**

If any extension runner fails to start (e.g. the virtual environment is missing
or a dependency is not installed), the server returns a JSON-RPC error response.
The error message describes why the runner could not start. The server also sends
a `server/userMessage` notification with type `"ERROR"` before returning the
error, so IDE clients that listen to that channel still display the message.

A directory that belongs to another workspace of the same managed layout — or
that contains such a workspace's source root — is refused before anything is
tracked: the error carries `other-workspace` and names both workspaces, and no
runner is started. Every other declaration refusal (a broken or foreign managed
declaration) is answered the same way, with its own case. Refusals surface as
JSON-RPC `-32602` errors; nothing is tracked and no runner starts.

---

#### `workspace/prepareEnvs`

Prepare all virtual environments for the workspace, server-side.

- **Type:** request
- **Clients:** CLI
- **Status:** implemented

**Params:**

```json
{"dirPath": "/path/to/workspace", "recreate": false}
```

`dirPath` is required. `recreate`, `envNames`, `projectNames`, `devEnv` and
`workspacePackagesMode` are optional and match the `prepare-envs` CLI flags.

**Result:** `{}`

**Errors:**

The `other-workspace` refusal (and every other declaration refusal) applies
here exactly as for `workspace/addDir`: a directory of another workspace of the
same managed layout is refused with a `-32602` error naming both workspaces,
and the directory is never tracked.

---

#### `workspace/startRunners`

Start extension runners for all (or specified) projects. Only starts runners
that are not already running — complements existing runner state rather than
replacing it. Also resolves preset-defined actions so that `actions/run` can
find them.

- **Type:** request
- **Clients:** CLI
- **Status:** implemented

**Params:**

```json
{"projects": ["my_project"], "resolvePresets": true}
```

`projects` is optional. If omitted, starts runners for all projects.

`resolvePresets` is optional (default: `true`). When `false`, the server starts
missing runners without resolving presets, so project action lists are not
refreshed by this call.

**Result:** `{}`

---

#### `workspace/reloadConfig`

Make the configuration on disk take effect for a project or the whole workspace.

The caller states that outcome, never a mechanism (ADR-0073). Today the WM re-reads
the project's configuration, re-collects its actions and resolves its presets, and
then replaces that project's runners — the mechanism whose coverage holds without
conditions. It may be replaced by a cheaper one without an API change.

- **Type:** request
- **Clients:** MCP
- **Status:** implemented

**Params:**

```json
{"project": "/abs/path/to/project", "rescan": false}
```

Exactly one of `project` and `allProjects` (boolean) must be supplied — neither, or
both, is a validation error (ADR-0078). `rescan` is optional (default `false`): when
`true`, the workspace directories are walked again first, so projects created since
the server started are discovered and included. `killInFlightRuns` is optional
(default `false`) — see the refusal below.

**Result:**

```json
{
  "projects": [
    {
      "project": "/abs/path/to/project",
      "status": "recovered",
      "actionsAdded": ["typecheck"],
      "actionsRemoved": []
    }
  ]
}
```

One entry per target project. A project that could not be recovered carries
`"status": "failed"` and an `error` instead of the two action lists, and the
configuration that was already in effect stays in effect for it.

A project with an action run in flight carries `"status": "refused"` with an `error`
naming the runs and an `inFlight` list of `{runId, action, startedAt}`: replacing its
runners would kill those runs, so it is not attempted (ADR-0079). Refusal is
per-project, so the other targets of a workspace-wide recovery still proceed, and it
never waits. `killInFlightRuns: true` proceeds anyway and kills them — the remedy for
a run that is hung, since a hung run is indistinguishable from a working one.

---

#### `workspace/setConfigOverrides`

Set persistent handler config overrides on the server. Overrides are stored for
the lifetime of the server and applied to all subsequent action runs — unlike the
`configOverrides` field that was previously accepted by `actions/runBatch`, which
required runners to be stopped first.

- **Type:** request
- **Clients:** CLI
- **Status:** implemented

**Params:**

```json
{
  "overrides": {
    "lint": {
      "ruff": {"line_length": 120},
      "": {"some_action_level_param": "value"}
    }
  }
}
```

`overrides` format: `{action_name: {handler_name_or_"": {param: value}}}`.
The empty-string key `""` means the override applies to all handlers of that action.

**Result:** `{}`

**Behaviour:**

- Overrides are stored in the server's workspace context and applied to all
  subsequent action runs.
- If extension runners are already running, they receive a config update
  immediately; initialized handlers are dropped and will be re-initialized with
  the new config on the next run.
- The CLI `run` command sends this message **before** `workspace/addDir` in
  standalone mode (`--own-server`), so runners always start with the correct
  config and no update push is required.
- Config overrides are **not supported** in `--shared-server` mode: the CLI
  will print a warning and ignore them.
- Calling this method again replaces the previous overrides entirely.

---

#### `workspace/removeDir`

Remove a workspace directory. Stops runners for affected projects and removes them
from context.

- **Type:** request
- **Clients:** LSP
- **Status:** implemented

**Params:**

```json
{"dirPath": "/path/to/workspace"}
```

**Result:** `{}`

---

#### `workspace/getWorkspacePackages`

Return the resolved workspace-package map from `finecode-workspace.toml`.

- **Type:** request
- **Clients:** CLI
- **Status:** implemented

**Params:** `{}`

**Result:**

```json
{
  "packages": {
    "finecode": {"dir": "/abs/path/to/finecode", "wheel": null, "editable": true},
    "fine_python_ruff": {"dir": "/abs/path/to/extensions/fine_python_ruff", "wheel": "/abs/path/to/.venvs/dev_workspace/cache/wheelhouse/fine_python_ruff-0.2.0a0-py3-none-any.whl", "editable": false}
  }
}
```

Each entry names a package (from `[project].name` in the target's `pyproject.toml`),
its absolute POSIX source directory, and the resolved install decision for the
active mode. ``editable`` is true when the package installs from its source
directory (editable mode, or an excluded package); otherwise it installs from
``wheel``, which is null when the wheelhouse has no entry — the consumer reports
that as the stale/absent-manifest error rather than falling back to editable.
The set is the union of every discovered project unless
`[workspace.workspace_packages].all_projects = false` in `finecode-workspace.toml`
(it defaults to true) and any explicit `extra` entries. Returns
`{"packages": {}}` when there is no workspace root.

---

#### `workspace/getProjectRawConfig`

Return the fully resolved raw configuration for a project, as stored in the
workspace context after config reading and preset resolution.

- **Type:** request
- **Clients:** CLI
- **Status:** implemented

**Params:**

```json
{"project": "/abs/path/to/project"}
```

**Result:**

```json
{
  "rawConfig": {
    "tool": { "finecode": { "..." : "..." } }
  }
}
```

**Errors:**

- `project` is required — returns a JSON-RPC error if omitted.
- Project not found — returns a JSON-RPC error if no project with the given path
  exists in the workspace context.

---

### `actions/` — Action Discovery & Execution

#### `actions/list`

List available actions, optionally filtered by project. Flat listing for
programmatic use by MCP agents and CLI.

- **Type:** request
- **Clients:** MCP, CLI
- **Status:** implemented

**Params:**

```json
{"project": "/abs/path/to/project"}
```

All fields optional. If `project` is omitted, returns actions from all projects.

**Result:**

```json
{
  "actions": [
    {
      "name": "lint",
      "source": "fine_lint.LintAction",
      "project": "/abs/path/to/project",
      "handlers": [
        {"name": "ruff", "source": "fine_python_ruff.RuffLintFilesHandler", "env": "runtime"}
      ]
    }
  ]
}
```

`source` is the import-path alias that uniquely identifies the action class (ADR-0019).
It is the value to pass as `actionSource` in `actions/run`, `actions/runBatch`, etc.

---

#### `actions/getPayloadSchemas`

Return payload schemas for the specified actions in a project. Used by the MCP
server to build accurate `inputSchema` entries for each tool.

- **Type:** request
- **Clients:** MCP, CLI
- **Status:** implemented

**Params:**

```json
{"project": "/abs/path/to/project", "actionSources": ["fine_lint.LintAction", "fine_format.FormatAction"], "startRunners": false}
```

`startRunners` (optional, default `false`): when `true`, the WM starts the
handler environments for actions whose schema is not yet available, then
probes them again. The CLI sets it so payload values with a path type can be
converted before dispatch; MCP leaves it off so listing tools never starts
environments.

`runOptions` (optional, honoured only with `startRunners`): the selection
inputs the run itself will use — `devEnv` and
`interpreterSelectors` (same shapes as the `actions/runBatch` run options).
The fetch computes the same per-project interpreter selection as the run, so
it starts only the interpreter instances the run will select. Selectors are
never validated here: a selector valid in another in-scope project but not in
the schema project must not fail the fetch; the run's own validation reports
bad selectors a moment later.

**Result:**

```json
{
  "schemas": {
    "fine_lint.LintAction": {
      "properties": {
        "file_paths": {"type": "array", "items": {"type": "string"}},
        "target": {"type": "string", "enum": ["project", "files"]}
      },
      "required": []
    },
    "fine_format.FormatAction": {
      "properties": {
        "save": {"type": "boolean"},
        "target": {"type": "string"},
        "file_paths": {"type": "array", "items": {"type": "string"}}
      },
      "required": []
    }
  }
}
```

Result is keyed by action source. Each value is `null` for actions whose class
cannot be imported in any Extension Runner. Schemas are cached per project in the
WM and invalidated whenever runner config is updated.

---

#### `actions/getTree`

Get the hierarchical action tree for IDE sidebar display.

- **Type:** request
- **Clients:** LSP
- **Status:** implemented

**Params:** `{}`

**Result:**

```json
{
  "nodes": [
    {
      "nodeId": "/path/to/workspace",
      "name": "workspace",
      "nodeType": 0,
      "status": "",
      "subnodes": [
        {
          "nodeId": "/path/to/workspace/my_project",
          "name": "my_project",
          "nodeType": 1,
          "status": "CONFIG_VALID",
          "subnodes": [
            {
              "nodeId": "/path/to/my_project::actions",
              "name": "Actions",
              "nodeType": 3,
              "status": "",
              "subnodes": [
                {
                  "nodeId": "/path/to/my_project::fine_lint.LintAction",
                  "name": "lint",
                  "source": "fine_lint.LintAction",
                  "nodeType": 2,
                  "status": "",
                  "subnodes": []
                }
              ]
            },
            {
              "nodeId": "/path/to/my_project::envs",
              "name": "Environments",
              "nodeType": 5,
              "status": "",
              "subnodes": [
                {
                  "nodeId": "/path/to/my_project::envs::runtime",
                  "name": "runtime",
                  "nodeType": 6,
                  "status": "",
                  "subnodes": []
                }
              ]
            }
          ]
        }
      ]
    }
  ]
}
```

`nodeType` values: `0`=DIRECTORY, `1`=PROJECT, `2`=ACTION, `3`=ACTION_GROUP, `4`=PRESET,
`5`=ENV_GROUP, `6`=ENV

Node ID format:

- Directory/project: absolute path string (e.g. `"/path/to/project"`)
- Action group: `"<project_path>::actions"`
- Action: `"<project_path>::<actionSource>"` (e.g. `"/path/to/project::fine_lint.LintAction"`)
- Handler: `"<project_path>::<actionSource>::<handlerName>"`
- Env group: `"<project_path>::envs"`
- Env: `"<project_path>::envs::<envName>"`

---

#### `actions/run`

Execute a single action on a project.

- **Type:** request
- **Clients:** LSP, MCP, CLI
- **Status:** implemented

**Params:**

```json
{
  "actionSource": "fine_lint.LintAction",
  "project": "/abs/path/to/project",
  "params": {"file_paths": ["/path/to/file.py"]},
  "options": {
    "resultFormats": ["json", "string"],
    "trigger": "user",
    "devEnv": "ide"
  }
}
```

Required: `actionSource`, `project`. All other fields optional.

`actionSource` is an import-path alias identifying the action class (ADR-0019).
Any valid import path resolving to the same registered action class is accepted
(e.g. the short alias `"fine_lint.LintAction"` or the canonical
`"fine_lint.lint_action.LintAction"` both work).

`trigger` values: `"user"`, `"system"`, `"scheduled"`, `"unknown"` (default: `"unknown"`)

`devEnv` values: `"ide"`, `"cli"`, `"ai"`, `"precommit"`, `"ci"` (default: `"cli"`)

**Streaming options (both optional):**

- `partialResultToken` — when present, all result data is delivered via
  `actions/partialResult` notifications during execution; the final JSON-RPC
  response contains only `returnCode` as a completion signal.  May be combined
  with `progressToken`.
- `progressToken` — when present (and `partialResultToken` is absent), the server
  sends `actions/progress` notifications during execution.

Pass `project=""` to run across all projects that expose the action (same
semantics as `actions/runBatch` with no `projects` filter).

**Result (without `partialResultToken`):**

```json
{
  "resultByFormat": {
    "json": {"messages": {"file.py": []}},
    "string": "All checks passed."
  },
  "returnCode": 0
}
```

**Result (with `partialResultToken`):**

```json
{"returnCode": 0}
```

All result data is carried by `actions/partialResult` notifications.

An action with a separate partial-result type instead carries its final result in
the response: `results[<project>][<actionSource>]` holds `resultByFormat` and
`returnCode` in the requested formats, whether or not `mergeResults` was
requested. Its partials are never merged into that final result.

---

#### `actions/runBatch`

Execute multiple actions across multiple projects. Used for batch operations.

- **Type:** request
- **Clients:** CLI, MCP
- **Status:** implemented

**Params:**

```json
{
  "actionSources": [
    "fine_lint.LintAction",
    "fine_format.FormatAction"
  ],
  "projects": ["/abs/path/to/project_a", "/abs/path/to/project_b"],
  "params": {},
  "options": {
    "concurrently": false,
    "resultFormats": ["json", "string"],
    "mergeResults": true,
    "trigger": "user",
    "devEnv": "cli"
  }
}
```

Required: `actionSources`. If `projects` is omitted, runs on all projects that have the
requested actions.

**Streaming options (both optional):**

- `partialResultToken` — when present, the server emits one `actions/partialResult`
  notification per completed project in completion order.  Each notification carries
  the full result block for that project (see `actions/partialResult` below).  The
  final response contains `returnCode` as a completion signal. When `mergeResults`
  is enabled, it also contains the merged `results` described below.
- `progressToken` — when present (and `partialResultToken` is absent), the server
  sends aggregated `actions/progress` notifications across all (project × action) slots.
- `mergeResults` — when `true`, the final response includes a merged result for each
  project/action slot in `results`. Each slot has `resultByFormat` and `returnCode`.
  A successful result may contain `json`, `string`, or `styled_text_json` according
  to `resultFormats`. A failed text merge has an empty `resultByFormat` and a nonzero
  `returnCode`; the batch continues and other slots remain in `results`.

**Result (without `partialResultToken`):**

```json
{
  "results": {
    "/abs/path/to/project_a": {
      "fine_lint.LintAction": {"resultByFormat": {"...": "..."}, "returnCode": 0},
      "fine_format.FormatAction": {"resultByFormat": {"...": "..."}, "returnCode": 0}
    }
  },
  "returnCode": 0
}
```

Result is keyed by project path, then by action source. `returnCode` at the top level
is the bitwise OR of all individual return codes. Project and action keys retain the
request's resolved project and action order, even when slots finish in a different order.

**Result (with `partialResultToken`):**

```json
{
  "results": {
    "/abs/path/to/project_a": {
      "fine_lint.LintAction": {
        "resultByFormat": {"json": {"messages": {"file.py": []}}, "string": "All checks passed."},
        "returnCode": 0
      }
    }
  },
  "returnCode": 0
}
```

With `mergeResults` enabled, `results` is included in the final response as above;
otherwise the final response contains only `returnCode`. Per-project progress data is
still carried by `actions/partialResult` notifications. Failed non-matrix text merges
have an empty `resultByFormat` and a nonzero slot `returnCode` and produce no text block.

An action with a separate partial-result type instead carries its final result in
the response: `results[<project>][<actionSource>]` holds `resultByFormat` and
`returnCode` in the requested formats, whether or not `mergeResults` was
requested. Its partial notifications carry `"separatePartialType": true` on the
action's entry, and are never merged into the final result.

---

---

#### `actions/reload`

Hot-reload handler code for an action without restarting runners.

- **Type:** request
- **Clients:** LSP, MCP
- **Status:** implemented

**Params:**

```json
{"action": "fine_lint.LintAction", "project": "/abs/path/to/project"}
```

`action` is an import-path alias (ADR-0019), the `<actionSource>` half of the node
IDs in the `actions/getTree` response. `project` is optional: omitted, the action is
reloaded in every project that exposes it (ADR-0078). An `env` parameter is rejected
— an action is reloaded in every environment of a project, so it would narrow
nothing.

**Result:**

```json
{
  "reloaded": [{"project": "/abs/path/to/project", "envs": ["dev_no_runtime"]}],
  "failed": []
}
```

`envs` names only the runners the reload reached, and every runner it did not reach
appears in `failed` with an `error` — one runner that cannot be reached does not
cancel the reload of the others. A runner that is not running is reported there too:
it is skipped, not reloaded. Errors only if no target project has the action.

---

### `documents/` — Document Sync

Notifications from the LSP client to keep the WM Server (and extension runners)
informed about open documents. These are fire-and-forget (no response).

#### `documents/opened`

- **Type:** notification (client -> server)
- **Clients:** LSP
- **Status:** implemented

**Params:**

```json
{"uri": "file:///path/to/file.py", "version": 1}
```

---

#### `documents/closed`

- **Type:** notification (client -> server)
- **Clients:** LSP
- **Status:** implemented

**Params:**

```json
{"uri": "file:///path/to/file.py"}
```

---

#### `documents/changed`

- **Type:** notification (client -> server)
- **Clients:** LSP
- **Status:** implemented

**Params:**

```json
{
  "uri": "file:///path/to/file.py",
  "version": 2,
  "contentChanges": [
    {
      "range": {
        "start": {"line": 5, "character": 0},
        "end": {"line": 5, "character": 10}
      },
      "text": "new_text"
    }
  ]
}
```

---

### `runners/` — Runner Management

#### `runners/list`

List extension runners and their statuses.

- **Type:** request
- **Clients:** LSP, MCP
- **Status:** implemented

**Params:**

```json
{"project": "/abs/path/to/project"}
```

`project` is optional. If omitted, returns runners for all projects.

**Result:**

```json
{
  "runners": [
    {
      "projectPath": "/abs/path/to/project",
      "envName": "runtime",
      "status": "RUNNING",
      "readableId": "/abs/path/to/project (runtime)"
    }
  ]
}
```

`status` values: `"NO_VENV"`, `"INITIALIZING"`, `"FAILED"`, `"RUNNING"`, `"EXITED"`

---

#### `runners/restart`

Restart extension runners. Optionally start in debug mode.

- **Type:** request
- **Clients:** LSP, MCP
- **Status:** implemented

**Params:**

```json
{"project": "/abs/path/to/project", "env": "runtime", "debug": false}
```

Exactly one of `project` and `allProjects` (boolean) must be supplied — neither, or
both, is a validation error, and workspace width is never reached by omission
(ADR-0078). `env` is optional: omitted, every environment of each target project is
restarted. `debug` and `killInFlightRuns` are optional, both defaulting to `false`.
An `action` parameter is rejected — a runner carries every action of its project, so
it would narrow nothing.

**Result:**

```json
{
  "restarted": [{"project": "/abs/path/to/project", "env": "runtime", "status": "RUNNING"}],
  "failed": [],
  "refused": []
}
```

One entry per target, so a partial failure stays attributable. A runner that did not
come back up appears in `failed` with the same `status` field plus an `error` — the
status is what distinguishes an environment that was never prepared (`NO_VENV`) from
a runner that failed on its own code (`FAILED`). Only a target matching no runner at
all is an error response.

A project with an action run in flight appears in `refused` with an `error` naming the
runs and an `inFlight` list, and none of its environments is restarted — a restart
kills a live run just as a configuration recovery does (ADR-0079). Refusal is a
property of the project, so it is reported once per project rather than once per
environment. `killInFlightRuns: true` proceeds and kills them.

---

#### `runners/checkEnv`

Check whether the named environment for a project is valid (i.e. the virtualenv
exists and its dependencies are correctly installed).

- **Type:** request
- **Clients:** CLI
- **Status:** implemented

**Params:**

```json
{"project": "/abs/path/to/project", "envName": "dev_workspace"}
```

**Result:**

```json
{"valid": true}
```

---

#### `runners/removeEnv`

Remove the named environment for a project. If a runner is currently using that
environment, it is stopped first.

- **Type:** request
- **Clients:** CLI
- **Status:** implemented

**Params:**

```json
{"project": "/abs/path/to/project", "envName": "dev_workspace"}
```

**Result:** `{}`

---

### `server/` — Server Lifecycle & Notifications

#### `server/getInfo`

Return information about the running WM Server instance.

- **Type:** request
- **Clients:** LSP, MCP, CLI
- **Status:** implemented

**Params:** `{}`

**Result:**

```json
{
  "logFilePath": "/abs/path/to/.venvs/dev_workspace/logs/wm_server/wm_server.log",
  "pid": 12345,
  "clients": ["lsp", "mcp-claude"]
}
```

`logFilePath` is the absolute path to the WM Server's log file for the current process.
Clients can log or display this path so the user can open the file directly when troubleshooting.

`clients` lists the label of every currently connected client — the `clientId` sent with
`client/initialize`, or the peer address for a client that sent none — and `pid` is the
server's process id. A client about to replace the server reads these to learn whose
session it is disturbing. Replacement is disclosed rather than refused, because the
other clients reconnect on their own (ADR-0074).

---

#### `server/getResourceUsage`

Return one snapshot of what the WM is doing and what it costs.

- **Type:** request
- **Clients:** LSP, MCP, CLI
- **Status:** implemented

**Params:**

```json
{
  "includeProcesses": false,
  "lagWindowSec": 30.0
}
```

Both fields are optional. `includeProcesses` walks every runner's processes
(slower, one walk at a time). `lagWindowSec` is the window for the recent-lag
maximum, a finite number in `(0, 600]`; the default is 30.

**Result:** see the implementation for the full shape — `wm` (pid, uptime,
clients, lag), `projects` (total / running / active), `runners` (by status,
running, starting, active, per env), `budget` (total, source), `workSlots`
(used / free / waiting / stall escape / holders), `startupSlots` (used / free
/ waiting, including one-shot metadata dumps), `actionMetaDumps` (`running` /
`waiting` gauges; `spawned` counts every process started, retry attempts
included; `ok` / `skew` / `envUnusable` / `timeout` count one per completed
dump task; `skewFromCache` counts skew answers served from a persisted marker
with no spawn), `inFlightRuns` (oldest first), `peaks` since server start
(including `hostPsiMemoryFullMax`, the max PSI `memory full avg10` sampled),
`host` (memory / swap / cgroup / PSI / load, plus `memoryPressure`: null when
unevaluable, else `{"active", "reasons"}`), and `processes` (only with
`includeProcesses`). Definitions: see `docs/guides/wm-server-internals.md`,
"Resource-usage snapshot".

The method never waits: no lock, no lease, no ER request, no runner start,
no in-flight entry.

---

#### `server/shutdown`

Explicitly shut down the WM Server. Clients can use this when they intentionally
want the WM to stop or restart, rather than waiting for disconnect-timeout
auto-shutdown.

- **Type:** request
- **Clients:** any
- **Status:** implemented

**Params:** `{}`

**Result:** `{}`

---

#### `server/subscribeLogs`

Subscribe this connection to WM diagnostic logs, streamed back as
`server/logRecords` notifications. Log delivery is batched (default ~200ms
cadence) except `ERROR`/`CRITICAL` records, which flush immediately; any
buffered tail is also flushed before this connection's next request response
and on disconnect, so no records are lost mid-request.

- **Type:** request
- **Clients:** CLI
- **Status:** implemented

**Params:**

```json
{"minLevel": "INFO"}
```

`minLevel` is optional (default: `"INFO"`). One of `"TRACE"`, `"DEBUG"`,
`"INFO"`, `"SUCCESS"`, `"WARNING"`, `"ERROR"`, `"CRITICAL"`. Only records at or
above this level are delivered to this connection.

**Result:** `{}`

**Behaviour:**

- Sensitive-looking values (tokens, secrets, passwords, credentials, etc.) are
  redacted from log messages before delivery (`***REDACTED***`).
- When no client is subscribed, log streaming is a no-op (zero cost) — the WM
  does not batch or send anything.
- Calling this again for the same connection replaces the previous `minLevel`.

---

#### `server/unsubscribeLogs`

Unsubscribe this connection from WM diagnostic logs. Any buffered tail is
flushed to the client (as a final `server/logRecords` notification) before the
subscription is dropped.

- **Type:** request
- **Clients:** CLI
- **Status:** implemented

**Params:** `{}`

**Result:** `{}`

---

### Server -> Client Requests

The WM sends a request to one client when a run needs something only that client
can provide. The client answers with a JSON-RPC response, like any other
request. Requests are addressed to a single connection, never broadcast.

#### `client/elicit`

Puts a choice, text, or multi-select question to the person behind one client. Sent to the
connection that started the run asking the question, and only if that client
declared the shape in `client/initialize`:

```json
{"clientId": "cli", "capabilities": {"elicitation": {"choice": true, "text": true, "multiChoice": true}}}
```

A capability of `true` declares choice only. A dict declares a shape only when its key is exactly `true`: `{"choice": false, "text": true}` declares text (and choice, which is truthy), `1`, `"yes"` or `{}` declare nothing. A connection that did not declare the asked shape is never sent the question; the asking handler
is told that nobody could be asked, without a round trip. The `client/initialize` response still echoes only `{"elicitation": true|false}`; it never reports shapes.

- **Type:** request (server -> client)
- **Clients:** CLI, MCP
- **Status:** implemented

**Params (choice):**

```json
{
  "message": "Keep the generated files?",
  "options": ["keep", "revert"],
  "default": "keep",
  "timeoutSec": 300.0
}
```

`default` is a display field for pre-selection and may be `null`; the WM never applies it
on a client's behalf. `descriptions` (option text to detail) is sent only when given. An older client sees a described choice as a plain choice. `timeoutSec` is informational: the WM owns the deadline and
withdraws the question when it passes (see `client/elicitWithdrawn`). A client
that holds its own pending request needs it to know when to stop holding it.

**Params (text):** `{ "kind": "text", "message": ..., "timeoutSec": ... }`, plus `multiline`, `initialValue` and `placeholder` only when set. **`Params (multi-select):** `{ "kind": "multiChoice", "message": ..., "options": ..., "timeoutSec": ... }`, plus `default` (the offered pre-selection, in offered order) and `descriptions` (offered keys only) only when set. The WM rejects an unknown `kind`, a choice or multi-select with no options, and a prefill over 65,536 characters without sending anything.

**Result:**

```json
{"outcome": "answered", "value": "revert"}
```

`outcome` is `"answered"` (choice: `value` is one of `options`; text: `value` is the exact string; multi-select: `values` is the offered-ordered selection), `"declined"` (the
person was asked and refused) or `"unavailable"` (nobody could be asked). A
client that cannot ask a person at all must not declare the capability rather
than answer `"unavailable"`. A text `value` that is not a string, is over 65,536 characters, or is not valid UTF-8 is `unavailable`; a multi-select `values` that is missing, holds a non-string, repeats, or names an unoffered option is `unavailable`.

A response that arrives after the question ended is discarded by the WM without
error.

---

### Server -> Client Notifications

These are sent by the WM Server to connected clients. Clients must implement
a background reader to receive them.

#### `actions/partialResult`

Sent when an `actions/run` or `actions/runBatch` request includes a
`partialResultToken`.

- **Type:** notification (server -> client)
- **Clients:** LSP, MCP, CLI
- **Status:** implemented

`token` matches the `partialResultToken` from the originating request.

> **Note:** Notifications are delivered only to the client connection that
> initiated the request.  The WM Server does **not** broadcast these messages to
> every connected client.

**Params for `actions/run` + `partialResultToken`:**

```json
{
  "token": "diag_1",
  "value": {
    "project": "/abs/path/to/project",
    "resultByFormat": {
      "json": {"messages": {"file.py": [...]}},
      "string": "3 issues found in file.py"
    }
  }
}
```

`value.project` is the absolute path of the project that produced this partial result.
When `project=""` is passed to `actions/run` (run across all projects), multiple
notifications are emitted — one per project — and `value.project` identifies which
project each belongs to, allowing clients to group results by project.

`value.resultByFormat` mirrors the `actions/run` result shape (without `returnCode`).

> **Guarantee:** The WM Server always delivers results via `actions/partialResult`
> notifications, even when an extension runner does not stream incrementally (i.e.
> it collects all results internally and returns them as a single final response).
> In that case the server emits the final result as a partial result notification
> before sending the final response.  Clients must not rely on the final response
> body for result data — it contains only `returnCode`.
>
> An action with a separate partial-result type is the exception both ways: its
> partial notifications carry `"separatePartialType": true` beside
> `resultByFormat` (the action's entry in `value.results` for `actions/runBatch`),
> and its final result travels in the response's
> `results[<project>][<actionSource>]` entry instead. Every partial the runner sent
> before replying is delivered before that response; no partial follows it.

**Params for `actions/runBatch` + `partialResultToken`:**

```json
{
  "token": "batch_1",
  "value": {
    "project": "/abs/path/to/project_a",
    "results": {
      "fine_lint.LintAction": {
        "resultByFormat": {"json": {}, "string": "..."},
        "returnCode": 0
      }
    },
    "returnCode": 0
  }
}
```

One notification is emitted per project, in completion order (the fastest project
finishes first).  `value.returnCode` is the bitwise OR of all action return codes
for that project.  `value.results` is keyed by action source, matching the shape of
a single entry in the final `actions/runBatch` response.

---

#### `actions/progress`

Sent during `actions/run` or `actions/runBatch` when the request includes a
`progressToken` (and no `partialResultToken`).

- **Type:** notification (server -> client)
- **Clients:** LSP, MCP, CLI
- **Status:** implemented

**Params:**

```json
{
  "token": "progress_1",
  "value": {
    "type": "report",
    "message": "Checked 12/42 files",
    "percentage": 28
  }
}
```

`token` matches the `progressToken` from the originating request.

`value.type` values: `"begin"`, `"report"`, `"end"`

---

#### `actions/treeChanged`

Sent when a project's status or actions change (e.g., after config reload,
runner start/stop).

- **Type:** notification (server -> client)
- **Clients:** LSP
- **Status:** implemented

**Params:**

```json
{
  "node": {
    "nodeId": "/path/to/project",
    "name": "my_project",
    "nodeType": 1,
    "status": "CONFIG_VALID",
    "subnodes": []
  }
}
```

---

#### `server/userMessage`

Broadcast user-facing messages (errors, warnings, info) to connected clients.

- **Type:** notification (server -> client)
- **Clients:** LSP
- **Status:** implemented

**Params:**

```json
{"message": "Runner failed to start", "type": "ERROR"}
```

`type` values: `"INFO"`, `"WARNING"`, `"ERROR"`

---

#### `server/logRecords`

Delivers a batch of WM diagnostic log records to a connection that called
`server/subscribeLogs`. Only sent to the subscribed connection — never
broadcast.

- **Type:** notification (server -> client)
- **Clients:** CLI
- **Status:** implemented

**Params:**

```json
{
  "records": [
    {
      "timestamp": 1730000000.123,
      "level": "INFO",
      "source": "wm",
      "group": "finecode.wm_server.wm_server",
      "message": "FineCode API: client connected from ('127.0.0.1', 54321)"
    }
  ],
  "droppedCount": 3
}
```

`records[].level` is one of `"TRACE"`, `"DEBUG"`, `"INFO"`, `"SUCCESS"`,
`"WARNING"`, `"ERROR"`, `"CRITICAL"`. `records[].source` is `"wm"` for records
emitted by the Workspace Manager itself, or `"runner:<env>@<project>"`
(ADR-0049 Phase 2) for records forwarded from an Extension Runner — e.g.
`"runner:runtime@my_project"`. ER-forwarded records are only produced while a
client is subscribed (the WM enables ER forwarding on subscribe and disables
it once the last subscriber disconnects) and are redacted at the WM boundary
before delivery, same as WM's own records. `records[].group` is the
originating loguru logger name (roughly the emitting module).

`droppedCount` is present (and > 0) only when the per-connection buffer
overflowed and older records were discarded before this batch was sent —
clients should surface this so operators know log delivery was lossy.

Delivery is batched (~200ms cadence by default) except records at `ERROR` or
above, which are flushed immediately. Any buffered tail is force-flushed
before the response to the request that triggered the logging and again on
disconnect, so log ordering relative to the triggering request is preserved.

---

#### `client/elicitWithdrawn`

Tells a client that the WM has stopped waiting for a `client/elicit` question it
sent. The question must leave the person's screen and must not receive input
meant for a later one.

- **Type:** notification (server -> client)
- **Clients:** CLI, MCP
- **Status:** implemented

**Params:**

```json
{"id": 12, "reason": "expired"}
```

`id` is the `id` of the `client/elicit` request. `reason` says why the WM
stopped waiting:

| `reason` | Meaning |
| --- | --- |
| `"expired"` | The WM deadline passed. |
| `"runCancelled"` | The WM cancelled the run that asked. |
| `"noLongerNeeded"` | The asking action no longer wants an answer: it gave up the ask, finished, failed, or its runner exited. |

More values may be added. A client treats an unknown `reason` as an ending with
no stated cause.

Client obligations:

- Remove the question if it is shown, or drop it unshown if it is waiting, and
  never show it later. Discard what was typed for it.
- Do not reply: the notification is not acknowledged, and an answer to the
  question would be discarded.
- Ignore an `id` it does not hold.
- A question read together with its withdrawal in one read must still be
  withdrawn: hold a question from the moment its request is read.
- On connection loss, end every held question, shown or waiting, before any
  reconnection can carry a new one. The WM sends no withdrawal for a connection
  it has lost.

The WM writes the withdrawal before it writes anything that could make the
client treat the question as still open: before the next `client/elicit` of the
same run, and before the response of the run that asked. A client that ignores
the notification keeps its previous behaviour: its late answer is discarded.
