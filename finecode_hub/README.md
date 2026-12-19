# finecode_hub

The Hub manages all workspaces of one product from outside every boundary.

A **Hub install** is one installed `finecode_hub` release (one install prefix).
Each host user has one state directory holding every Hub install's records.
A **layout root** is the root of the on-disk layout holding a product's
workspaces. An **isolation boundary** is the container (or other mechanism)
that keeps workspace code away from the host; the Hub itself always runs on
the host, outside every boundary, and never runs code writable from inside a
workspace.

Part 1 builds the foundation only: the state directory and its records, the
operation engine, the resident Unix-socket server, the client library and the
CLI skeleton. It implements no lifecycle or product operation. The release
catalogue holds the `status` query and the catalogue listing; every later
operation plugs into the engine declared here.

## CLI

Command `finecode-hub`:

- `reach` reports how to reach this install's server (install id, prefix,
  command, socket, API version, whether a server is live) without starting
  one. The next CLI call starts a server on demand.
- `status` shows the overview (products, running and interrupted operations,
  outcomes, record problems).
- `operations` lists the catalogue.
- `follow <operation-id>` subscribes and prints progress and the outcome.
  Ctrl-C in `follow` detaches: the operation goes on, and the CLI prints
  `operation <id> continues; run 'finecode-hub cancel <id>' to cancel it`.
- `cancel <operation-id>` sends the cancel.

`--json` prints the API result or refusal verbatim, as one JSON document on
stdout. Exit codes: 0 success; 1 refusal or failure; 2 usage; 3
server-release-mismatch; 130 Ctrl-C.

## Products

A product is registered from one `finecode-product.toml` at the primary
repository's root: `format = 1`, one `[[repositories]]` entry with
`path = "."` naming the primary URL, further entries with POSIX relative
paths, `personal_files`, `templates` and `setup` commands. Unknown keys
are shown and never acted on. A URL outside the rule (`ext::`, `file://`,
a local path, another helper, a `-` host or user) is refused before any
git process starts.

Registration is two calls. `propose --url URL [--ref R] | --file PATH
--layout-root L` shows the definition at the resolved commit, its digest,
the credential references it proposes, and the store paths it found — and
records nothing. `register NAME ... --confirm-digest DIGEST` confirms
exactly the shown digest (or confirms at a terminal prompt, default no)
and follows the operation to its outcome. The Hub re-reads the definition
at the confirmed commit and refuses `proposal-stale` when it changed.
`reconfirm NAME … --layout-root L` repeats the flow: the proposal is
shown against `L`, while the confirmation always records at the recorded
layout root, and retries repositories recorded missing; placed and
confirmed-existing stores are never replaced. With exactly one product registered, `NAME` may be
omitted; with none or several it is required, and the refusal lists the
registered names.

A credential reference names where a credential is by URL prefix, never
the secret itself: an ssh key or ssh config file for ssh URLs, an agent
socket for ssh URLs, a helper for https URLs. References under the layout
root, through a symlink or missing are refused. The proposal offers only
references from the host user's own `~/.ssh` files (`id_ed25519`,
`id_ecdsa`, `id_rsa`, `config`); anything else is named explicitly with
`--credential KIND:PREFIX=VALUE`, and `--accept-proposed-credentials`
confirms what the proposal showed. A first ssh registration needs its
known hosts in that confirmed ssh config: a key reference alone fails
`unknown-host-key` naming the host.

Every registration first lists each path it will create in the staging
list `<state>/staging/<product>.json`, then creates it. Killing the
server at any point leaves the product not registered or wholly
registered; rerunning the registration completes it, and a planted entry
at a listed path refuses naming it. `unregister` deletes the product
record, its staging list and its Hub-owned repositories and lists what it
removed; the layout root and its stores stay — they are the user's.
Existing wrappers without a Hub record are proposals only (`propose-layout
NAME --layout-root L` lists them beside today's records) until personal
files land.

### The templates host directory

A product's `personal_files` and `home_files` are supplied, in order, by
the host directory named with `--templates-dir` and then by each
published template directory (`templates`) at the confirmed commit. The
host directory is laid out like the workspace it feeds:

```text
<host-dir>/source/<personal file>
<host-dir>/home/<home file>
```

The first root that holds an entry supplies the file, byte for byte;
nothing else in either root is copied, and no other content is
inspected (except that the two assistant settings files must parse, so
the Hub can force its managed keys into them — a supplied Codex file is
rewritten as TOML, which does not keep its comments). Re-confirming
with a new `--templates-dir`, or with none, records the directory the
confirmation names. The host directory must be a real directory outside
the layout root, the state directory and the endpoints root, and hold
no mount reaching one of them; a refusal names it and the cause.

## Boundaries

`start [PRODUCT] WORKSPACE`, `stop [PRODUCT] WORKSPACE` and
`recreate [PRODUCT] WORKSPACE [--yes]` start, stop and recreate one
workspace's container boundary. With exactly one product registered,
`PRODUCT` may be omitted. `recreate` loses the container layer: it
warns and asks on a terminal, or takes `--yes`; without a terminal and
without `--yes` it acts on nothing.

Every boundary container is built from a definition the Hub generates
from its own templates and the confirmed `container` table of the
product definition (`image`, `user`, `capabilities`, `prepare` and
`start` commands) — never from anything under the layout root. It binds
the layout root once at its host path, mounts a read-only `tmpfs` over
every other wrapper that existed at creation (hiding it), mounts the
workspace's empty endpoint directory (outside the layout root and the
state directory) at `/run/finecode-hub`, carries no published port, no
fixed name and `restart: "no"`, and runs the image's `sleep infinity`
under an init. Prepare commands run only in a container the start just
created; start commands run on every start that starts the container
(and again on a repeat), never when it already runs. Commands run with
the defined environment (`HOME`, system `PATH`, a per-workspace
`TMPDIR`, the shared uv caches, `GIT_TERMINAL_PROMPT=0`, a fixed
`GIT_SSH_COMMAND` and `LANG=C.UTF-8`); variables from your shell do not
reach them. Images must provide `sleep`, `id`, `mkdir` and `cat`.
`devcontainer.json` hooks do not run: the generated definition is the
Hub's, not the workspace's.

The Hub promises no isolation beyond its mounts: a container that
already holds the layout root through its own bind is another boundary,
shown by `status` and never stopped by the Hub. A dead (`dead` state)
container cannot be stopped by the Hub either; remove it yourself
(`docker rm`), after which the workspace reads as not started.

Hidden siblings and the engine's mount targets: a container runtime
re-creates a missing hiding-mount target as a `root:root` directory at
every start. So, just before each engine start of a Hub container,
the Hub makes each missing hidden path as your empty 0700 directory,
starts the container, and removes what it made once the start returns
— inside a per-host-user window other starts, registrations and
removals take turns with. Paths left listed by a dead window are shown
by `status` under `madePaths`, never as unregistered wrappers. Costs
accepted: a symlink or file planted at a hidden path refuses starts
until removed; two host users sharing one layout root do not take
turns with each other; `docker start` by hand on a Hub container can
leave a `root:root` directory needing `sudo`; a writer changing a
checked path during the roughly one-second engine start can do the
same or misplace a hiding mount, which the mount check names; a
workspace created at a removed hidden path is visible to a running
container until its next start.

The real-engine tests ran on rootful Docker on Linux; rootless
Docker, Docker Desktop and Podman are unmeasured.

## Remote `store`

A clone's remote to the product's store is named `store`. A workspace
whose clones still carry the remote `hub` has each clone migrated by
the Hub's own code: every ref, reflog and setting moves from `hub` to
`store` and nothing is lost, nested clones included. The migration
runs before the Hub next starts the workspace's boundary, or when you
ask with `finecode-hub migrate-remote [PRODUCT] WORKSPACE` (or
`--all` for every workspace of a product, one call per workspace).
Only clones the product's definition lists are migrated.

The rename is refused while any container holds the workspace —
including a devcontainer the Hub did not start — and while another
operation runs on it. While a migration is unfinished the clone
carries both namespaces meanwhile: refs and reflogs exist under both
`hub` and `store`, with the config naming exactly one of them, and a
rerun finishes it. Once migrated, `git fetch hub` stops working
(use `git fetch store`); `checkout.defaultRemote` and
`clone.defaultRemoteName` are not rewritten. `status` names every
refused or unfinished clone and the command that retries it; a
refused migration never stops a start.

## Product services

Each product gets one FalkorDB container outside every workspace
boundary, defined only by the Hub release's templates and found by
the Hub's service label (`dev.finecode.hub.service-product`). It
publishes no host port; a workspace reaches it at `falkordb:6379` from
inside its container, through a per-workspace forwarder container
that sits on the workspace's own network (alias `falkordb`) and on
the product's services network and forwards to FalkorDB (and, once
the forwarder template includes them, to the otel stack below). No
service shares a network with a workspace container, so nothing
reaches another workspace's container through a service.

A workspace start whose container ends running starts FalkorDB when
it is not running, before the workspace's start commands, and never
fails because of FalkorDB; the start's result and `status` name a
failure. A workspace stop stops only its own forwarder, never
FalkorDB. `finecode-hub services start [PRODUCT] [--service NAME]...`
and `finecode-hub services stop [PRODUCT] [--service NAME]...` start
and stop a product's services; the stop is refused while a workspace
of the product runs, with one exception for the otel stack (see Otel
below). FalkorDB's data lives in its own volume: it does
not come from (or go to) the devcontainer's FalkorDB volume, so a
graph you built in the devcontainer workspace is not here until
FineCode rebuilds it.

Unregistering a product is refused while a service container
carrying its label runs (the refusal names
`finecode-hub services stop <product>`); stopped service containers,
their data volume and the services network are kept, so registering
the same product name again reclaims them. Each product's telemetry
copy lives at `~/.local/state/finecode-hub-telemetry/<product>/`
(fixed for good, independent of which install owns the product);
unregistration deletes it.

## Otel

Each product can run its own otel stack: one `otel-lgtm` container
(Grafana, Loki, Tempo and Prometheus) and one Jaeger container,
both defined only by the Hub release's templates. The stack mounts
only the product's telemetry copy, read-only, and publishes Grafana
and the Jaeger UI on the host's loopback at engine-chosen ports;
`finecode-hub status` shows the setting and those URLs, and the
ports change at each container start. Workspaces reach only
`otel-lgtm:4317` (OTLP gRPC) and `otel-lgtm:4318` (OTLP HTTP)
through their forwarder, and nothing else of the stack.

The setting is per product and off by default:

- `finecode-hub otel on [PRODUCT]` turns it on and starts nothing.
  While it is on, a services start and every workspace start start
  the stack when it is not running; a workspace already running
  reaches it without a restart.
- `finecode-hub otel off [PRODUCT]` turns it off and stops nothing;
  the stored telemetry is kept. While it is off, nothing starts the
  stack, and `finecode-hub services stop <product> --service otel
  --service jaeger` may stop it even while workspaces run.

Exports to `otel-lgtm` while the stack is off fail contained; they
do not fail workspace starts. The telemetry copy's WAL stream
appears once a later release copies it. `docker-compose.otel.yml`
and `scripts/observability.sh` serve only the devcontainer route,
not Hub products.

## API

The API is JSON-RPC 2.0 over a Unix socket. Find the socket with
`finecode-hub reach`, connect, send `hub/handshake` first, then call
`hub/listOperations`, `hub/call`, `hub/subscribe`, `hub/cancel` or
`hub/replace`. A refusal is a JSON-RPC error with code `-32001` carrying a
`{reason, message, concerns}` record with a stable reason name.

## State directory

The state directory is `<passwd home>/.local/state/finecode-hub`, created
`0700`, with the socket at `0600`. It is never taken from `HOME` or `XDG_*`.
The state directory and its record formats (`registry.json`,
`operations.json`) are not an interface: read them only through the API.
A boundary the Hub did not start that mounts the host user's home exposes
the socket; such a boundary can reach the Hub API.

## Git safety library (`finecode_hub.gitsafe`)

The Hub works with clones and stores without ever running git on them.
Instead it reads their files directly (loose objects, packs, refs, the
index) with limits, writes stores through git's lock files, copies objects
into Hub-owned repositories, and runs git only inside Hub-owned
repositories. Only `finecode_hub.gitsafe.runner` (`HubGit`) starts
processes; every other `gitsafe` module is forbidden from importing
`subprocess`, `asyncio`, `multiprocessing` or the runner (contract
`gitsafe-only-runner-runs-processes`).

Guarantees:

- No git process the library starts opens a clone or a store in any role:
  every process works in a Hub-owned repository below
  `<state_dir>/repositories`, with a built environment carrying no system
  or global git config, no terminal and no agent unless recorded.
- Workspace configuration is never trusted: filters, hooks, `fsmonitor`,
  `sshCommand`, `insteadOf`, includes, `askPass` and credential helpers set
  in a clone or store are never executed or read for behaviour.
- A state the reader cannot parse, a breached limit or a damaged file
  fails with a named cause; it is never reported as clean and never stops
  another clone's check.
- Refusals name the repository and the reason; cancellation propagates and
  is never turned into a failure.

Network access takes a parsed `RemoteUrl` only (`https://`, `ssh://` or
`user@host:path`; anything else, including local paths and passwords in
URLs, is refused where the URL enters). Credentials are references, never
secrets:

- `SshKeyFile`, `SshConfigFile`, `SshAgentSocket` for ssh and scp-like
  URLs; `CredentialHelper` for https URLs (with no reference every helper
  is switched off, so a public fetch works).
- The longest recorded prefix matching at a `/` or `:` boundary wins; a
  missing, unreadable, wrong-typed, symlinked or forbidden-root path is
  refused naming the path.
- An ssh URL with no matching reference fails without spawning anything.
  A prompt with a reference recorded fails carrying the prompt's text; the
  user is never prompted silently.

There is no per-session ssh agent and no prompt serving: a fetch needing
an agent socket or an interactive answer fails with a named cause instead
of hanging, and the caller records another reference.
