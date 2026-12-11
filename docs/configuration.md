# Configuration

FineCode merges configuration from multiple sources in order of increasing priority:

```
preset.toml  →  pyproject.toml / finecode.toml  →  finecode-user.toml  →  environment variables  →  CLI flags
```

Higher-priority sources override lower-priority ones.

## Where configuration lives

| Scope | File | Notes |
| --- | --- | --- |
| Workspace | `finecode-workspace.toml` at the workspace root | Only valid location for workspace-scoped settings |
| Project | `[tool.finecode.*]` in `pyproject.toml` | Default; recommended |
| Project | `finecode.toml` at the project root | Alternative to `pyproject.toml`; cannot be combined with it |
| User (project) | `finecode-user.toml` at the project root | Personal preferences; gitignored; optional |
| User (preset) | `finecode-user.toml` next to `preset.toml` | Editable presets only; gitignored; optional |

`finecode.toml` and `[tool.finecode.*]` in `pyproject.toml` are **mutually exclusive** within a project — pick one. `finecode.toml` uses a `[finecode]` top-level table; the structure is otherwise identical. A lone `finecode.toml` without an adjacent `pyproject.toml` is ignored.

## pyproject.toml

All FineCode project configuration lives under `[tool.finecode]`.

### Enabling presets

```toml
[tool.finecode]
presets = [
    { source = "fine_python_recommended" },
    { source = "my_custom_preset" },
]
```

Presets are applied in order. Later presets' handlers are added after earlier ones.

### Declaring actions and handlers

You can declare or extend actions directly in your project:

```toml
[tool.finecode.action.lint]
source = "fine_lint.LintAction"
handlers = [
    { name = "ruff", source = "fine_python_ruff.RuffLintFilesHandler", env = "dev_no_runtime", dependencies = ["fine_python_ruff~=0.2.0"] },
    { name = "flake8", source = "fine_python_flake8.Flake8LintFilesHandler", env = "dev_no_runtime", dependencies = ["fine_python_flake8~=0.3.0"] },
]
```

### Replacing preset handlers

To completely replace the handlers from presets for an action:

```toml
[tool.finecode.action.lint]
source = "fine_lint.LintAction"
handlers_mode = "replace"
handlers = [
    { name = "flake8", source = "fine_python_flake8.Flake8LintFilesHandler", env = "dev_no_runtime", dependencies = ["fine_python_flake8~=0.3.0"] },
]
```

### Disabling a specific handler

```toml
[tool.finecode.action.lint]
handlers = [
    { name = "flake8", enabled = false },
]
```

### Configuring a handler

**By source path** — use `[[tool.finecode.action_handler]]`:

```toml
[[tool.finecode.action_handler]]
source = "fine_python_ruff.RuffLintFilesHandler"
config.extend_select = ["B", "I"]
config.line_length = 100

[[tool.finecode.action_handler]]
source = "fine_python_flake8.Flake8LintFilesHandler"
config.max_line_length = 88
config.extend_ignore = ["E203", "E501"]
```

**By action and handler name** — use a table keyed by handler name under the action:

```toml
[tool.finecode.action.lint.handlers.ruff]
config.line_length = 100

[tool.finecode.action.lint.handlers.flake8]
config.max_line_length = 88
enabled = false
```

Any handler field can be overridden this way: `config`, `enabled`, `env`, `dependencies`, etc. The entry is merged into the handler already declared by the action (typically from a preset) — it does not replace it. This syntax is useful when you want to reference a handler by its logical name rather than its source class, for example to supply deployment-specific config for a handler that a preset declares.

### Pinning extension tool versions

Each extension declares a compatibility range for the tool it wraps (see [Creating an Extension — Tool versioning](guides/creating-extension.md#tool-versioning)). To pin a specific version across every handler the extension contributes, configure the extension once by its package name:

```toml
[tool.finecode.extension.fine_python_ruff]
dependencies_override = ["ruff==0.9.0", "ruff-plugin-foo==1.2.3"]
```

For the rare case where you need different tool versions for different handlers from the same extension, fall back to a handler-level `dependencies_override` — it wins over the extension-level value for that handler.

### Declaring services

Services are shared, long-lived dependencies used by handlers. Declare service bindings with `[[tool.finecode.service]]` entries:

```toml
[[tool.finecode.service]]
interface = "finecode_extension_api.interfaces.ilspclient.ILspClient"
source = "finecode_extension_runner.impls.lsp_client.LspClientImpl"
env = "dev_no_runtime"
dependencies = []
```

Service declarations are merged by `interface`. If a preset declares a service, you can rebind it in your project by declaring the same `interface` with a different `source`:

```toml
[[tool.finecode.service]]
interface = "finecode_extension_api.interfaces.ihttpclient.IHttpClient"
source = "my_company_http.MyHttpClient"
env = "dev_no_runtime"
dependencies = ["my_company_http~=1.2.0"]
```

Services can also declare `config`:

```toml
[[tool.finecode.service]]
interface = "finecode_extension_api.interfaces.icommandrunner.ICommandRunner"
source = "finecode_extension_runner.impls.command_runner.CommandRunner"
env = "dev_no_runtime"
config.max_concurrent_processes = 4
```

`config.max_concurrent_processes` is an optional per-ER *ceiling* on top of the
machine-wide process budget (ADR-0090); when unset, the shared budget is the
only bound. Put machine-specific values in a gitignored `finecode-user.toml`
rather than a committed `pyproject.toml`.

### Configuring Extension Runner logging

Each Extension Runner is a separate subprocess. Its log level and per-group overrides are configured under `[tool.finecode.er]`. The WM reads this at startup and delivers the resolved config to the ER — the ER never reads config files directly.

`[tool.finecode.er.logging]` is the **project-level fallback** that applies to all ERs in the project. Per-env overrides live under `[tool.finecode.er.envs.<env_name>.logging]` and merge additively with the fallback.

```toml
# project-level fallback — applies to all ERs
[tool.finecode.er.logging]
default_level = "INFO"

[tool.finecode.er.logging.log_groups]
"finecode_extension_runner" = "WARNING"

# per-env override — applies only to the dev_no_runtime ER
[tool.finecode.er.envs.dev_no_runtime.logging]
default_level = "DEBUG"

[tool.finecode.er.envs.dev_no_runtime.logging.log_groups]
"fine_python_ruff" = "TRACE"
```

Env var overrides (highest priority):

| Variable | Effect |
| --- | --- |
| `FINECODE_ER_LOG_LEVEL` | project-level `default_level` |
| `FINECODE_ER_ENV_<ENV>_LOG_LEVEL` | per-env `default_level` (`<ENV>` uppercased, `-`→`_`) |
| `FINECODE_ER_LOG_GROUP_<GROUP>` | project-level `log_groups` entry (`<GROUP>` uppercased, `.`→`_`) |
| `FINECODE_ER_ENV_<ENV>_LOG_GROUP_<GROUP>` | per-env `log_groups` entry |

## finecode.toml

`finecode.toml` is an alternative location for project-scoped configuration. It uses a `[finecode]` top-level table instead of `[tool.finecode]`; every sub-table and field name is identical otherwise. The two files are mutually exclusive — if both exist for the same project, FineCode raises an error at startup.

```toml
[finecode]
presets = [{ source = "fine_python_recommended" }]

[finecode.action.lint]
source = "fine_lint.LintAction"
handlers = [
    { name = "ruff", source = "fine_python_ruff.RuffLintFilesHandler", env = "dev_no_runtime", dependencies = ["fine_python_ruff~=0.2.0"] },
]

[[finecode.action_handler]]
source = "fine_python_ruff.RuffLintFilesHandler"
config.line_length = 100

[[finecode.service]]
interface = "finecode_extension_api.interfaces.ihttpclient.IHttpClient"
source = "finecode_httpclient.HttpClient"
env = "dev_no_runtime"
dependencies = ["finecode_httpclient~=0.1.0"]
```

The `[workspace]` table is not allowed in `finecode.toml`; workspace-scoped settings always go in `finecode-workspace.toml`.

## finecode-user.toml

`finecode-user.toml` is a personal, gitignored configuration layer for developer-specific preferences that must not affect the shared workspace configuration. A motivating example is installing a personal AI assistant inside a devcontainer: different developers may want Copilot, Codeium, or nothing at all, and none of these choices belong in a committed config file.

### File locations

There are two optional locations, following a **uniform sibling rule**: every project-level config file and every `preset.toml` gets an optional sibling `finecode-user.toml` in the same directory.

| Location | Scope |
| --- | --- |
| `{project-root}/finecode-user.toml` | Personal project-level preferences; merged into that project's resolved config above project config |
| `{preset-dir}/finecode-user.toml` | Merged into that preset's config at read time; sits at preset priority |

`finecode-workspace.toml` does not get a `finecode-user.toml` sibling — *shared* workspace-scoped settings are shared by definition. It does have one separate gitignored sibling, `finecode-workspace-user.toml`, which does not author settings but selects among tracked extras (see below).

### Schema

`finecode-user.toml` uses the same fields as `finecode.toml` but with **no `[finecode]` wrapper** — tables are written at the top level. The `my_dev_tools` package below is the team's own illustrative extension:

```toml
presets = [{ source = "my_personal_preset" }]

[action.setup_dev_tools]
handlers = [
    { name = "copilot", source = "my_dev_tools.InstallExtHandler", config.ext_id = "GitHub.copilot" },
]

[action.lint.handlers.ruff]
config.line_length = 90

[[service]]
interface = "myext.IMyService"
source = "myext.MyServiceImpl"
env = "dev_no_runtime"
dependencies = []

[dependency-groups]
dev_workspace = ["my_personal_preset>=1.0"]
```

`[workspace]` is not allowed in any user file — workspace settings always go in `finecode-workspace.toml`.

### What it can do

Everything `finecode.toml` can do: declare presets, add handlers to actions, configure existing handlers (`config`, `enabled`, `env`, `dependencies`), replace handler lists (`handlers_mode = "replace"`), declare services, configure the Extension Runner (`[er]`).

One capability beyond `finecode.toml`: user files may declare a `[dependency-groups]` section to add packages to any dependency group (see below).

### Adding dependency groups

```toml
[dependency-groups]
dev_workspace = ["my_personal_preset>=1.0"]
```

User-declared groups are merged **additively** into the project's groups — existing packages are not removed. This is the primary mechanism for installing a personal preset package into `dev_workspace` so `prepare-envs` picks it up automatically.

Handler `dependencies` fields still work as normal; `[dependency-groups]` is only needed when installing an entire personal preset package that is not part of the shared config.

### Declaring personal presets

```toml
presets = [{ source = "my_personal_preset" }]

[dependency-groups]
dev_workspace = ["my_personal_preset>=1.0"]
```

User-declared presets are resolved in the same pass as shared presets and sit at preset priority — project config, workspace config, and the project-level user file can all override them.

The preset package must be importable from `dev_workspace`. If it is not part of the shared config, declare it under `[dependency-groups]` in the same user file and `prepare-envs` will install it.

**First-run two-step.** On the first `prepare-envs` after adding a personal preset this way, the package is installed in `dev_workspace` but the preset's own handler dependencies cannot yet be resolved (the package was unavailable during that run). Run `prepare-envs` a second time to install those. This is the same behavior as adding any new preset to shared config.

### Merge priority

```
(preset + preset-user, merged at read time)
  → project (pyproject.toml / finecode.toml)
  → workspace (finecode-workspace.toml)
  → project-user  ({project-root}/finecode-user.toml)
  → env vars
  → CLI flags
```

Project-level user config wins over all file-based shared config. Preset-level user config sits at preset priority and can be overridden by project config, workspace config, and the project-level user file.

### Preset-level user config — limitations

**Editable presets only.** The preset-level user file is only practical for presets that are editable installs with a stable on-disk directory (e.g. local monorepo presets). For presets installed as non-editable packages, the preset directory lives inside the virtualenv and is overwritten by `prepare-envs`. Use the project-level user file for non-editable presets.

**No `[dependency-groups]` at preset level.** Dependency group declarations in a preset-level user file are not supported and generate a warning. Declare personal packages in the project-root `finecode-user.toml` instead.

### gitignore convention

Add both user files to your `.gitignore`:

```
finecode-user.toml
finecode-workspace-user.toml
```

Both files are gitignored by convention; FineCode does not enforce this. If either is absent, all behavior is a safe no-op.

### finecode-workspace-user.toml (extras selection, managed workspace environment)

`finecode-workspace-user.toml` sits at the workspace root and selects per-capability extras of workspace packages for the whole workspace. It is gitignored and deliberately narrow: `extras` selects extras, while `[environment]` and `[installations]` apply only in a managed workspace and configure the defined workspace environment. `[installations]` is written by setup (`scripts/record_installations.py`); do not hand-edit its paths.

```toml
extras = { finecode_dev_common_preset = ["lint_fix"] }

[environment]
LANG = "C.UTF-8"

[installations]
directories = ["/opt/finecode-installations/home/.local/bin"]
home = "/opt/finecode-installations/home"
```

`[environment]` holds only configurable variable names (locale, proxy, CA bundle and `FINECODE_*` settings); anything else is refused at WM start. `[installations]` records the installation directories and installation home outside the layout.

Each named extra must be declared twice in tracked config: in the package's `[project.optional-dependencies]` and in its `[tool.finecode.extra.<name>]` gate. The file only *selects* among those tracked options — it cannot declare a dependency spec. Packages not named in tracked config are untouched.

Nothing creates this file; a developer with the private clones but no file simply gets a working checkout with the private layer off. Enabling an extra therefore requires two switches: the clones present on disk, and the selection present in this file.

### Example

**Shared project config (`pyproject.toml`) — committed to git:**

```toml
[tool.finecode.action.setup_dev_tools]
source = "my_dev_tools.SetupDevToolsAction"
handlers = []
```

**Developer A's project-root `finecode-user.toml` — gitignored:**

```toml
presets = [{ source = "my_personal_preset" }]

[action.setup_dev_tools]
handlers = [
    { name = "copilot", source = "my_dev_tools.InstallExtHandler", config.ext_id = "GitHub.copilot" },
]

[dependency-groups]
dev_workspace = ["my_personal_preset>=1.0"]
```

**Developer B's project-root `finecode-user.toml`:**

```toml
[action.setup_dev_tools]
handlers = [
    { name = "codeium", source = "my_dev_tools.InstallExtHandler", config.ext_id = "Codeium.codeium" },
]
```

**`.devcontainer/devcontainer.json` — shared, identical for everyone:**

```json
{
  "postCreateCommand": "finecode run setup_dev_tools"
}
```

For developers without a `finecode-user.toml`, the action runs with no handlers and is a no-op. For developers who have added handlers, their tools are installed automatically on devcontainer rebuild.

## finecode-workspace.toml

Workspace-level configuration lives in `finecode-workspace.toml` at the workspace root, under the `[workspace]` table.

### Workspace packages

The [workspace](glossary.md#workspace)'s [workspace packages](glossary.md#workspace-package) are declared by the workspace root's configuration. In a monorepo, local packages can be installed from their source (editable) or from wheels built from that source. Declare the *set* once in `finecode-workspace.toml`:

```toml
[workspace.workspace_packages]
# Defaults to true, so this table is optional: with no finecode-workspace.toml
# every discovered named project is a workspace package.
all_projects = true

# Optional: explicit paths to treat as workspace packages — useful for
# vendored forks outside normal project discovery. Paths are relative to
# the workspace root.
extra = [
    "./vendored_forks/some_lib",
]
```

How workspace packages are installed is selected separately, per dev-env. Both entries are the defaults, so this table is optional too:

```toml
[workspace.workspace_packages_install]
local = "editable"   # default for dev-envs other than ci
ci    = "wheel"      # default for ci
exclude = ["pkg-a"]  # keep these editable and out of the wheelhouse
```

`editable` rewrites a matching dependency to an editable install from its declared path. `wheel` installs a wheel built from the checkout by `build_python_artifact` into `<workspace-root>/.venvs/dev_workspace/cache/wheelhouse`; each package is built by its own project's builder. The mode is resolved by exact dev-env key, then the `local`/`ci` bucket, then `editable` (non-ci) / `wheel` (ci); `prepare-envs --workspace-packages=wheel|editable` overrides it.

Any dependency whose package name matches a workspace package is rewritten accordingly, across every env in every project. The resolved set is the union of every discovered named project (unless `all_projects = false`) and every explicit `extra` entry. Membership in this set is separate from how the packages are installed (see below).

In wheel mode a workspace package with no wheel in the wheelhouse is an **error** naming the package and pointing at `prepare-envs` — never a silent editable fallback. Only the packages in `exclude` install editable in wheel mode.

### WM telemetry

Configure the OTLP endpoint for the Workspace Manager and all Extension Runners under `[workspace.wm.telemetry]`:

```toml
[workspace.wm.telemetry]
otlp_endpoint = "http://localhost:4317"
```

The `FINECODE_OTLP_ENDPOINT` environment variable overrides this value (higher priority).

The endpoint must include an explicit host **and** port; a malformed value fails fast at
startup. It does **not** need to be reachable when FineCode starts: exporters buffer and
retry, so a backend brought up later is picked up without a restart. An unreachable
endpoint produces a single startup heads-up rather than an error stream.

Point this at any OTLP-compatible backend. For guidance on running one locally —
including a ready-to-run single-container option — see the
[Observability guide](guides/observability.md).

### WM logging

The Workspace Manager process reads its per-group log level overrides from `[workspace.wm.logging]`. This section controls only the WM process — it has no effect on ERs.

```toml
[workspace.wm.logging.log_groups]
"finecode.wm_server.runner.runner_manager" = "DEBUG"
"finecode_jsonrpc.client" = "TRACE"
```

The overall default log level is set via the `--log-level` CLI flag (default `INFO`). Env vars override the file config:

```bash
FINECODE_WM_LOG_GROUP_FINECODE_WM_SERVER_RUNNER_RUNNER_MANAGER=DEBUG
FINECODE_WM_LOG_GROUP_FINECODE_JSONRPC_CLIENT=TRACE
```

(`<GROUP>` is uppercased with `.` → `_`.)

To surface WM and ER logs in a CI job log (rather than only in files), pair `--log-level` with `--verbose` — see [Diagnostic logs in CI](cli.md#diagnostic-logs-in-ci) for the recommended INFO-by-default, DEBUG-on-demand recipe.

## Environment variables

Override handler config at runtime without modifying files.

**Format:**

```
FINECODE_CONFIG_<ACTION>__<PARAM>=<json_value>
FINECODE_CONFIG_<ACTION>__<HANDLER>__<PARAM>=<json_value>
```

- `<ACTION>`, `<HANDLER>`, `<PARAM>` are **uppercase**, separated by double underscores (`__`)
- Values are parsed as **JSON** (`true`, `123`, `["a","b"]`, …). A value that is not
  valid JSON is taken as a plain string, so string values need no explicit JSON
  quoting — the same rule as `--config.*` CLI args and
  `FINECODE_SERVICE_CONFIG_*`. The consequence is that a malformed JSON literal
  (e.g. a dropped `]`) is not rejected here; it reaches the handler as a string
  and fails there instead.

**Examples:**

```bash
# Set line_length for all handlers of the lint action
FINECODE_CONFIG_LINT__LINE_LENGTH=100 python -m finecode run lint

# Set line_length only for the ruff handler
FINECODE_CONFIG_LINT__RUFF__LINE_LENGTH=120 python -m finecode run lint

# Pass a JSON array
FINECODE_CONFIG_LINT__RUFF__EXTEND_SELECT='["B","I"]' python -m finecode run lint

# Plain strings need no quoting
FINECODE_CONFIG_LINT__RUFF__TARGET_VERSION=py312 python -m finecode run lint
```

To disable env var config entirely:

```bash
python -m finecode run --no-env-config lint
```

## Service config environment variables

Override service config (`[[tool.finecode.service]]` `config.*`) at runtime without
modifying files — the same idea as handler config env vars above, but for services.
This is the only non-VCS home for a service config value that must not be written to
disk, such as a credential consumed by `IRepositoryCredentialsProvider`.

**Format:**

```
FINECODE_SERVICE_CONFIG_<SERVICE_NAME>__<PARAM_PATH>=<value>
```

- `<SERVICE_NAME>` is the service's `name` — see "Service names" below.
- `<PARAM_PATH>` may itself contain further `__`-separated segments; each segment
  becomes one level of nesting in the resulting config. This is different from the
  handler format, which cannot nest past one param name: handler env vars have an
  *optional* handler segment in the middle (`ACTION__HANDLER__PARAM` vs.
  `ACTION__PARAM`), so a second `__` is already claimed by that ambiguity. Services
  have no such segment, so nesting the remainder is unambiguous.
- `<SERVICE_NAME>` and each `<PARAM_PATH>` segment are lowercased; identifiers may
  not themselves contain `__` — doing so is indistinguishable from an intended
  nesting boundary and is always parsed as one.
- Values are parsed as **JSON**, and a value that fails to parse as JSON falls back
  to the **raw string** — same as handler config env vars and `--config.*` CLI args.
  Without this fallback, setting a secret token would require quoting it as a JSON
  string (`…__TOKEN='"ghp_…"'`) — a quoting trap on the field people set most.
- The override is **deep-merged** into the service's `config`, not replaced: setting
  one nested key leaves sibling keys untouched.

**Example:**

```bash
FINECODE_SERVICE_CONFIG_REPOSITORY_CREDENTIALS_PROVIDER__CREDENTIALS_BY_REPOSITORY__TESTPYPI__PASSWORD=pypi-… \
  python -m finecode run publish_artifact
```

This reaches only the `testpypi` entry's `password` — every other repository and
every other field of `testpypi` (e.g. its `username`) is left as declared in
`pyproject.toml`.

Also disabled by `--no-env-config`.

### Service names

A service declaration's identity is its `interface` — the dotted class path, which
is also what merges declarations across config layers. An interface path cannot be
written readably in an environment variable (dots would collapse to underscores and
collide with the `__` nesting separator), so overrides address a declaration by a
short **name** instead.

The name is always **derived** from the interface's final segment (the class name
for Python interfaces): a leading `I` followed by an uppercase letter is stripped,
and the result is snake-cased. There is no `name` field to declare — the derivation
is the only source, so a declaration and an environment can never disagree about it.

```
IHttpClient                        -> http_client
IRepositoryCredentialsProvider     -> repository_credentials_provider
IForgeCredentialsProvider          -> forge_credentials_provider
```

Two interfaces deriving the same name (`pkg_a.IHttpClient` and `pkg_b.IHttpClient`)
are fine on their own. It is an error only when an override actually addresses that
name, reported against the variable and naming both candidate interfaces — at which
point rename one of the interfaces.

An override that matches no service is reported too, rather than silently doing
nothing.

### Configuring a service you did not declare

Overrides address a service **binding**, not a declaration. A service bound by its
implementation package's activator — the recommended way to ship a reusable
service — is configurable exactly like a declared one, with nothing to declare
first.

The same holds in TOML: `source` and `env` are optional, so an entry carrying only
`interface` and `config` attaches config to whatever binding already exists,
without restating (and pinning) the implementation.

```toml
# Configure the activator-provided IHttpClient without rebinding it.
[[tool.finecode.service]]
interface = "finecode_extension_api.interfaces.ihttpclient.IHttpClient"
config.timeout = 30
```

Supply `source` when you actually mean to *replace* the implementation; that is
what a full declaration is for.

Because activator bindings exist only inside an Extension Runner, overrides are
matched there rather than in the Workspace Manager. A misspelled or ambiguous
override name is therefore reported when a runner starts, not at config collection.

### Where service config env vars are read

The **CLI** reads them and sends them to the WM, the same way it does handler
config env vars — so they apply to `finecode run` and are disabled by
`--no-env-config`. LSP and MCP sessions do not read them today; nothing in the WM
prevents it, and a client can supply the same overrides through
`workspace/setConfigOverrides` whenever that is needed.

## CLI config flags

Override config inline on the command line. CLI flags take precedence over env vars.

**Format:**

```
--config.<param>=<value>
--config.<handler>.<param>=<value>
```

**Examples:**

```bash
# Action-level: applies to all handlers
python -m finecode run lint --config.line_length=120

# Handler-specific
python -m finecode run lint --config.ruff.line_length=120

# Combined
python -m finecode run lint --config.ruff.line_length=120 --config.mypy.strict=true

# CLI overrides env vars (line_length will be 120)
FINECODE_CONFIG_LINT__RUFF__LINE_LENGTH=100 python -m finecode run lint --config.ruff.line_length=120
```

## Inspecting resolved configuration

Dump the fully merged configuration for a project to a file:

```bash
python -m finecode dump-config --project=my_project
# Output written to finecode_config_dump/
```

This is useful for debugging config merging from multiple presets.
