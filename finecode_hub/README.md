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
