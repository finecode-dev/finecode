# Designing Actions Rules

This page is the normative layer for action design. Each rule is intentionally short, numbered, and phrased so it can be referenced in reviews and gradually turned into validation checks.

Use `MUST` for hard constraints and `SHOULD` for strong defaults.

A rule marked **Candidate** is proposed and not yet settled: apply it to new work, and in reviews, raise a violation as a question rather than a blocker. A candidate is promoted by removing the mark, or dropped if real cases disprove it.

Rule IDs use reserved numeric ranges by group so we can extend one area later without renumbering the others:

- `R-100` to `R-199`: Action contract
- `R-200` to `R-299`: Inputs and run context
- `R-300` to `R-399`: Execution model
- `R-400` to `R-499`: Naming and documentation

## Action Contract

## R-101: Generic actions must stay inter-language

Generic action payloads and results MUST contain only concepts that make sense across ecosystems.

Language- or ecosystem-specific runtime parameters belong in a language-specific subaction, not in the generic action contract.

## R-102: Do not force one tool's workflow into the action contract

An action SHOULD accommodate multiple valid workflows in the target problem space instead of encoding one tool's model as the only supported shape.

If two workflows need genuinely different payloads or semantics, define separate actions.

## R-103: Prefer focused actions over overloaded actions

An action MUST NOT accumulate optional fields that only apply to some handlers, tools, or workflows unless those fields are part of the action's actual contract.

If handlers ignore large parts of the payload or only some field combinations are valid, the action boundary is probably wrong.

## R-104: Ecosystem-wide runtime parameters belong in language-specific subactions

When a parameter is ecosystem-specific but tool-independent, it MUST live on a language-specific subaction rather than in handler config.

Tool-specific choices belong in handler config.

## R-105: Language-specific subactions must declare specialization metadata

A language-specific subaction MUST declare both `LANGUAGE` and `PARENT_ACTION`.

Using only one of them is not enough for reliable dispatch.

## R-106: Extended subaction payload fields must be dispatch-safe

Fields added by a language-specific subaction MUST have defaults that make sense when the subaction is constructed from the parent payload during dispatch.

`None` meaning "auto-detect from project config or environment" is the standard default.

## R-107: Language-specific subactions are required for handler routing, not only for payload fields

A language-specific subaction MUST be created whenever handlers are language-specific — even if the generic action's payload has no extra language-specific fields.

Without a subaction boundary, a dispatch handler has no routing target: all registered handlers would run for every file regardless of language, which is both incorrect and inefficient.

The absence of extra payload fields on the subaction is NOT a reason to omit it. Routing and payload extension are independent concerns. A subaction with no additional payload fields beyond its parent is a valid and common design.

## R-108: Action declares its execution scope

An action MUST declare `SCOPE = ActionScope.WORKSPACE` when it needs a workspace-level view of its inputs or outputs. Concretely, that means at least one of the following holds:

- **(a) Cross-project output aggregation** — the action combines, de-duplicates, or cross-references results from multiple projects into a single answer (e.g. a workspace-wide test count, or dependency cross-referencing).
- **(b) Cross-project input routing** — the action accepts a workspace-level input (such as a flat `file_paths` list whose members belong to different projects) that must be split and routed to the owning projects before per-project work can start.
- **(c) Single-entry-point orchestration** — one invocation must fan out to *different* child actions per project (e.g. `inspect_code` routing to both lint and type_check), not just replicate a single action across projects.
- **(d) Exactly-once effect** — the action's effect is not per-project, so repeating it per project would be *wrong*, not merely wasteful. An action that posts a comment to an issue tracker, or otherwise acts once on an external resource named in its payload, produces N duplicate writes under per-project dispatch.

All other actions use the default `ActionScope.PROJECT`.

Trigger (d) is narrower than it first reads, and is the easiest to over-claim. The test is whether per-project repetition is *incorrect*, not whether it is redundant: `create_git_tag` and `publish_artifact` repeat per project and that is exactly right, because each project owns a tag and an artifact. Reach for (d) only when a second execution would corrupt or duplicate a single external effect.

Running in multiple projects is NOT by itself a reason to be workspace-scoped. The WM already dispatches a `PROJECT` action once per project that declares it, collecting independent per-project results (which stay project-scoped, per R-302). Reserve `WORKSPACE` for the cases above, where a per-project fan-out of a single action is insufficient. Triggers (b) and (c) are input/orchestration concerns and are independent of (a): an action may be legitimately workspace-scoped even when it performs no cross-project result merging — `inspect_code`/`audit_code` send each project's diagnostics as independent partial results yet are workspace-scoped for (b) and (c).

A workspace-scoped action runs exactly once per invocation, hosted in the workspace root project. Its handler is responsible for any per-project fan-out, and MUST delegate per-project data collection to a project-scoped action rather than reading project files directly (R-109). See [ADR-0035](../adr/0035-action-declares-execution-scope-project-or-workspace.md).

## R-109: Workspace handlers must not perform per-project data collection directly

When a workspace handler needs structured data from individual projects, it MUST
obtain that data by calling a project-scoped action via `IWorkspaceActionRunner`.
It MUST NOT directly read per-project files or invoke per-project APIs from
within the workspace handler.

Each project is responsible for exposing its own structured data through a
project-scoped action. The workspace handler's role is to fan out that action,
aggregate the results, and perform any cross-project reasoning (e.g.
cross-referencing which dependencies are local).

Direct per-project work in a workspace handler bypasses the project's action
layer: users cannot extend the collection with additional handlers per project,
and the collection logic cannot be reused by other callers (e.g. an incremental
update triggered by a single file change).

## R-110: Actions that write files report each targeted file's outcome

**Candidate.**

An action that may write files MUST report in its result, for every file it targeted, what happened to that file on disk:

- already up to date, not written;
- out of date but not written, because of a dry run (`save = false` or similar);
- written;
- write refused, for example on a version conflict.

Consumers do not need the outcome to get a file's content: they read the current version through `IFileEditor`. The outcome is needed for three other reasons:

- **Decisions inside the run.** A later handler or a parent action may act only on files this run wrote. For example, the format step after a sync must not rewrite a file the sync left alone.
- **Reporting to callers that are not subscribed to the editor.** The CLI, MCP and agents learn what the run did only from its result. Editor change events reach only live subscribers, and they name an author, not a run.
- **Outcomes the editor never sees.** A dry run's predicted content and a refused write never reach the editor, so the result is their only record.

A flag such as `changed` alone does not cover these, because it describes the computed content, not what was written. Pair each file's path with its status in one record, so neither can be present without the other. Store the status as a dataclass field, not a property: results are serialized with `dataclasses.asdict`, which drops properties.

Example: `sync_toolchains` reports `project_def_file: ProjectDefFileOutcome | None` with status `up_to_date`, `out_of_date` or `updated`. `format_file` reports `status` with `unchanged`, `changed`, `saved` or `save_refused`. Its file path is the payload's, and `format_files` keys each file's result by path.

## Inputs And Run Context

## R-201: Runtime discovery and static defaults are different mechanisms

Inputs that depend on runtime state MUST use dynamic discovery.

Inputs that are stable project-level defaults SHOULD use `payload_defaults` in project configuration.

Do not encode runtime discovery as a static default.

## R-202: Discovery state must have explicit semantics

For discovery-driven fields, `None` MUST mean "system should discover" and an empty value MUST mean "discovery ran and found nothing" or "caller explicitly requested no items", whichever the action contract defines.

Those semantics MUST be documented on the payload or context field.

## R-203: The run context becomes the source of truth after initialization

When a value can be discovered or normalized into the run context, downstream handlers MUST read the run context rather than re-checking the payload.

This avoids split semantics and duplicate discovery logic.

## R-204: Custom run contexts must preserve framework-injected senders

If a `RunActionContext` subclass overrides `__init__`, it MUST accept and forward framework-injected sender parameters needed for progress and partial-result features.

If possible, prefer not overriding `__init__`.

## R-205: Mutable context state should be isolated in a dedicated serializable state dataclass

When a `RunActionContext` subclass holds mutable domain state that handlers read
or write, that state SHOULD be placed in a separate `@dataclass` declared as
`STATE_TYPE` on the context class. The framework serializes and restores this
dataclass across env boundaries automatically.

This rule applies regardless of whether the action currently uses one env or
several. The env layout can change — a future handler may be added in a different
env — and context state that is not serializable is silently lost at any env
boundary it crosses.

Non-serializable objects — DI-resolved services, framework helpers, async
resources — MUST remain as direct attributes on the context instance and MUST
NOT appear inside the state dataclass.

See [ADR-0025](../adr/0025-cross-env-context-state-dedicated-state-type.md).

## R-206: Run outcomes go in the result; context state is for coordination

**Candidate.**

A fact about what the run did that a caller could act on — which file it targeted, whether it wrote it, which items it skipped — MUST be reported in the result, not only in run context state or logs. Ask: would the caller of `run_action` want this value? If yes, it belongs in the result.

A later handler in a sequential pipeline reads such facts from `run_context.current_result`, which crosses env boundaries the same way `STATE_TYPE` does. `STATE_TYPE` (R-205) holds working data that handlers pass to each other and callers do not need, such as discovered inputs or normalized values.

Example: `sync_toolchains` reports `project_def_file` (the path and its status) in its result. `sync_toolchains_format` reads `current_result.project_def_file` and formats the file only when its status is `updated`. Context state is not involved.

## R-207: Handlers implement an action's contract; they do not extend it

**Candidate.**

A handler MUST produce outcomes the action's result type already defines. A step whose outcome needs a new field, a new stop or status value, or a new kind of finding is a different concern: it MUST be its own action, composed with the first by a parent action's orchestrating handler. A user who needs such a step defines their own parent action; they do not add a handler to the existing action. Adding a field or value to an existing action's result is a contract change and must serve the action's stated purpose.

## Execution Model

## R-301: Action boundaries must be explicit about item vs collection granularity

An action that processes multiple items MUST have a clear contract about whether it is item-level or collection-level.

Choose the level that matches the primary caller contract and handler behavior.

## R-302: Results are project-scoped

`RunActionResult.update()` MUST be designed for within-project merging only.

Cross-project aggregation belongs to callers above the action layer.

## R-303: Handler execution strategy is owned by the action

An action with multiple handlers MUST declare whether handlers interact sequentially or concurrently.

If one logical workflow seems to need both, split it into multiple actions and orchestrate them explicitly.

## R-304: Partial results and progress are separate contracts

Partial results MUST carry structured result data in the action's result shape,
or — when the action declares one — in its separate partial-result type.

Progress MUST carry execution status, not result data.

Parent actions that delegate to child actions MUST explicitly re-emit any partial results or progress narrative they want callers to observe.

## R-305: Bridge handlers must translate contracts explicitly

When a handler on Action A calls Action B, it MUST map payload, context, and results between the two contracts intentionally.

Do not rely on implicit propagation across action boundaries.

## R-306: Concurrent handler results must carry domain-model data, not wire-format data

When an action uses `HANDLER_EXECUTION = CONCURRENT`, each handler contributes an independent partial result that is merged via `RunActionResult.update()`. The result type MUST represent data in a domain-model form (absolute positions, business objects, plain values) so that independent contributions can be correctly merged.

Pre-encoded or delta-encoded wire formats MUST NOT be used as result fields in concurrent actions. Appending two independently delta-encoded arrays is not equivalent to delta-encoding the union — the second array's deltas are relative to its own baseline, not to the end of the first array, so the concatenated result is incorrect.

Any wire-format transformation (delta encoding, compression, protocol serialization) MUST happen at the endpoint or caller boundary after merging, not inside the action result.

## Naming And Documentation

## R-401: Naming must be self-describing at the flat action list level

Action names MUST be understandable without module context because callers see a flat action surface.

Handler class names SHOULD include a qualifier that distinguishes them from the action class and clarifies the handler's role.

## R-402: Actions and fields must be documented for runtime consumers

Every action SHOULD set a `DESCRIPTION` class attribute — a short, caller-facing string exposed to MCP clients as `Tool.description`.

The class docstring is reserved for developer-facing documentation: contracts, invariants, scope notes, and other information useful to handler authors but not to MCP callers.

Payload fields with non-obvious semantics, defaults, or valid combinations SHOULD have attribute docstrings so their schema descriptions reach MCP consumers.

## R-307: Partial result coverage must be complete

When a handler uses `partial_result_sender`, it MUST ensure that every item declared in the payload is covered by at least one partial result before returning.

Items silently absent from partial results leave callers in a stale state they cannot distinguish from "not yet processed" — for example, the IDE will not clear diagnostics for a file that was requested but never appeared in any partial result.

Dispatch handlers are responsible for this guarantee across the whole payload: if a subaction does not handle some items (e.g. files of an unsupported language), the dispatch handler MUST send an explicit empty-or-no-op partial result for those items before returning. This mirrors the pattern for non-streaming handlers, where returning a result implicitly covers all inputs.

The coverage miss those items carry is part of the same send — see R-310. Coverage is added to the explicit empty send, never a replacement for it.

## R-308: Handlers callable via `run_action_in_projects` must always send a result

A handler for action A that can be invoked by other handlers via
`workspace_action_runner.run_action_in_projects(A, ...)` or
`workspace_action_runner.run_action_per_project(A, ...)` MUST always send at least one
result through `partial_result_sender` before returning — even when the result is empty
(e.g. `messages={}`). The two methods differ only in payload shape (one payload everywhere
vs. a complete payload per project); the result contract is identical.

Sending nothing produces a `null` JSON result that the caller cannot deserialize into the
expected type. The error surfaces as a cryptic structural failure ("required field
missing") rather than a clear contract violation. An explicit empty result is the correct
way to communicate "I ran and found nothing".

This rule applies to *leaf handlers* — those that compute a result (linting files,
type-checking, running tests). It does NOT apply to *bridge/orchestrator handlers* that
contribute partial results to a parent action: a bridge handler that determines it has
nothing to orchestrate may return without sending, because contributing zero to the parent
action's accumulated result is semantically correct.

The LSP-facing language dispatch handlers (the ``text_document_*`` family R-310 governs)
used to rely on exactly that permission to send nothing when no subaction covered the
document. Under R-310 they MUST instead send one coverage-only partial — an instance of the
action's own ``RESULT_TYPE`` with empty domain data, never a bare ``RunActionResult`` — so
the "no provider for this language" answer reaches the caller instead of vanishing. The
exemption above remains for bridges contributing to a parent action's accumulated result; it
no longer covers a category-D dispatcher's "nothing to orchestrate", which R-310 now
answers with coverage.

## R-309: Bridge handlers must skip fan-out when inputs are empty

A handler that fans out to sub-actions (per-project, per-file, or otherwise) MUST return
early — without creating any tasks — when it can determine from its own inputs that there
is nothing to process (e.g. `target=FILES` with an empty `file_paths` list).

The empty-input check MUST happen at the bridge handler level, before any tasks are
created. It MUST NOT be delegated to each downstream leaf handler.

Delegating the check downstream causes N unnecessary network round-trips to project ERs
and propagates the empty input into leaf handlers, where it triggers R-308 violations.

Note: empty `file_paths` with `target=FILES` means "no files were requested", which is
distinct from "I processed files and found no issues". The correct response is to do
nothing (early return), not to send an empty result.

## R-310: Dispatched inputs no subaction covered are recorded as coverage

A dispatch handler that routes by language MUST record a coverage miss for every input no
registered subaction covered. The result it returns, or the partial it sends, carries
``ItemCoverage`` entries naming the input and the reason: ``NO_SUBACTIONS`` when the action
has no subactions registered at all, ``NO_LANGUAGE_DETECTED`` when the language cannot be
determined, ``NO_SUBACTION_FOR_LANGUAGE`` (detected language as ``detail``) when the language
is known but no subaction serves it. The entries live on the ``coverage`` list every
``RunActionResult`` inherits; a caller distinguishes "no handler covered this input" from "a
handler ran and found nothing" by reading ``unhandled`` — coverage entries whose status ranks
below ``ABSORBED`` (ADR-0098).

The merge happens at two framework choke points an author cannot bypass: a join installed
into every ``update()`` by ``RunActionResult.__init_subclass__`` covers same-action merges
(sequential handlers, the partial-result coalescing buffer, ``actions/mergeResults``), and
the run-scoped coverage sink (``finecode_extension_runner.coverage_sink``) carries a
sub-action's coverage across a bridge that builds a fresh result object. The join is
commutative: miss reasons are totally ordered, ties resolve by lexicographically-minimum
detail. Nothing emits ``HANDLED`` (D-4); it exists so the join stays sound if a catch-all
handler is ever registered beside a dispatcher. A bridge that genuinely handled the
degradation itself suppresses its own miss with ``coverage_sink.absorb_coverage(...)``, which
records ``ABSORBED`` (D-10) — never by deleting the miss from a result it keeps.

Actions whose output is not optional and whose input is a single whole-call target (e.g.
``build_artifact``, ``lock_dependencies``, ``sync_toolchains``, ``list_obtainable_toolchains``)
keep raising ``ActionNotFound`` instead — there is no per-item miss to express (ADR-0098).

Project-routing dispatchers (``apply_lint_fixes`` routing files to owning
projects) are in scope under the same rule, with the file URI as the item: a
file matching no known project has no routing target, so the dispatcher
records a miss (``NO_LANGUAGE_DETECTED`` — the owning-project routing key could
not be determined) on the explicit empty send R-307 already requires, instead
of an indistinguishable ``applied_counts=0``. Env-routing dispatchers
(``create_envs``, ``install_envs``) are in scope by the same reading but
dispatch every env in the run's discovered set and have no branch with an
uncovered input, so there is nothing for them to record.

## R-311: Handlers emitting findings onto `inspect_code`/`audit_code` MUST apply the ratchet

A handler that emits findings onto `inspect_code` or `audit_code` MUST judge them
through `IDiagnosticsRatchet`: hold its contributor id as a
`RATCHET_CONTRIBUTOR` class constant, inject the ratchet, and call `apply()` once
per `(contributor, project)` where it currently passes a sub-result to
`partial_result_sender.send`, forwarding the outcome's `messages`, `stale` and
`receipts`. A contributor that skips the ratchet leaves its findings new, so the
gate fails on legacy findings no snapshot records. Renaming a contributor id
orphans its snapshot entries. `FileExistenceValidationHandler` (both umbrellas)
is exempt: path-existence findings are not tool findings and cannot be baselined.

## R-312: Streaming-capable handlers MUST give every caller the same final result

A handler that supports streaming MUST emit its partial results without checking
whether they are observed. The framework decides whether a caller receives them:
a top-level caller observes partials by supplying a token, and a parent observes
child partials with `run_action_iter()`; `run_action()` returns only the child's
final result. When partials have the action's result type, the final result MUST
be their `update()` merge in arrival order. When the action declares a separate
partial-result type, the final result MUST be what its handlers return (or stop
with), never a merge of its partials — and the conformance test is token run
against no-token run: both callers MUST observe the same final result. If the
handler sends no partials, its returned value is the final result. A handler whose
final result differs between token and no-token runs does not conform to this rule.

## R-313: A separable step whose outcome fits the contract is its own handler

**Candidate.**

When config could drop, replace or surround a step of one action's run, and the step's outcome is already in the contract, it is its own sequential handler unless it shares in-flight state. Each handler reads `current_result`, decides whether to act, returns nothing or a complete result, and records expected failures in its result instead of raising. A limit on the number of handlers names what it protects. Steps outside the contract follow R-207.

## Handler Observability

Reserved range: `R-500` to `R-599`.

## R-501: External process exit codes must be handled explicitly

When a handler spawns an external tool, it MUST check the process exit code and document the semantics of each relevant code for that tool. Relying solely on the absence of an expected output file as the error indicator is insufficient — files can be missing for reasons unrelated to the exit code.

Normal and error codes differ per tool. Document which codes are tolerated and why (e.g. "pytest exit codes 0/1/5 are expected outcomes; 2/3/4 indicate abnormal termination") so future maintainers understand the design intent.

## R-502: External process output should be logged at DEBUG

A handler that spawns an external process SHOULD log the exit code, stdout, and stderr at `DEBUG` level. The result summary (counts, key metrics from the tool's report) SHOULD also be logged at `DEBUG`. This makes failures diagnosable without modifying handler code.

## R-503: Unexpectedly empty results must trigger a WARNING

When a handler's primary job is to produce results (test results, lint diagnostics, build outputs) but returns nothing, it MUST emit a `WARNING` that includes enough context to diagnose the cause: the command run, the exit code, and any summary the tool produced.

## R-505: Dispatch handlers must warn when no targets match the input

When a workspace or bridge handler fans out over a set of targets (projects,
files, or other items) derived from the payload, it MUST emit a `WARNING` if
the fan-out produces zero targets while the payload requested specific items.

Zero targets with specific input is diagnosable when the caller explicitly asked
for those items: either the items do not belong to any known project, the input
identifiers are in an unexpected form, or the project list is stale. A silent
no-op leaves the caller unable to distinguish "processed and found nothing" from
"never ran". The warning MUST include the problematic input values.

This only holds for `RunActionMeta.trigger == RunActionTrigger.USER`. Editors
routinely invoke actions with `trigger=SYSTEM` for every open buffer without
checking whether the action or the target project actually applies (e.g. LSP
`textDocument/diagnostic` firing for a file outside any known project) — for
those calls, zero targets is expected, not diagnosable, and MUST NOT surface as
a user-facing warning. Handlers MUST check `run_context.meta.trigger` and only
call `user_messenger.warning(...)` when it is `USER`; for other triggers, log
the same message at `DEBUG` instead so it stays diagnosable in the ER logs
without prompting the user.

The specific-input warning this rule requires is *derivable* from coverage
(R-310): an unhandled input under a `USER` trigger is exactly the
requested-versus-swept distinction the warning exists to surface. The
user-facing warning built from coverage is the first planned application of
the mechanism, currently out of scope (ADR-0098, follow-up).

Emit the warning through the injected
`iuser_messenger.IUserMessenger` (`self.user_messenger.warning(...)`) so the
message reaches the CLI and IDE, not only the ER logs. See
`finecode_extension_api/interfaces/iuser_messenger.py`
for the interface and `fine_lint/lint_inspect_code_bridge_handler.py`
for a handler that injects and uses it.

## R-504: Do not repeat payload logging in handlers

Handlers MUST NOT log the incoming action payload. The framework already logs the full payload at `TRACE` level automatically (enable it via `"finecode_extension_runner" = "TRACE"` in the ER log groups config). Duplicate payload logs create noise and make relevant information harder to find.

Log tool-specific context instead: exit codes, process output, and result summaries — things the framework cannot know.

## Review checklist

Before merging a new action, verify:

1. The generic action contract is still inter-language.
2. Any ecosystem-specific runtime fields live on a language-specific subaction.
3. Discovery, defaults, and context ownership are unambiguous.
4. Item vs collection granularity is intentional.
5. Handler execution strategy is explicit.
6. Mutable context state that handlers share is isolated in a `STATE_TYPE` dataclass containing only serializable values.
7. Partial results, progress, and bridge boundaries are not being mixed together.
8. `DESCRIPTION` is set and clear to a caller who only sees the flat action surface. Docstrings carry contracts and other developer-facing notes.
9. Handlers that spawn external processes log exit code, stdout/stderr, and result summary at DEBUG; warn on unexpectedly empty results (R-501 to R-503).
10. If the action is workspace-scoped: per-project data collection is delegated to a project-scoped action via `IWorkspaceActionRunner`, not performed directly in the workspace handler (R-109).
11. If the handler uses `partial_result_sender`: every payload item is covered by at least one partial result, including items skipped by subactions (R-307).
12. If the handler fans out over projects or files: emit a WARNING when specific inputs match no targets (R-505).
13. If the handler is a leaf callable via `run_action_in_projects`: it sends at least one result in all code paths, including the "nothing to process" path (R-308).
14. If the handler is a bridge that fans out: it returns early without creating tasks when inputs are empty, rather than propagating empty inputs downstream (R-309).
15. If the handler is a dispatch handler: inputs no subaction covered carry a coverage miss on the result it returns or the partial it sends (R-310); an action whose output is not optional and whose input is a single whole-call target keeps raising `ActionNotFound` instead.
16. If the handler supports streaming: it sends partials without checking whether they are observed, and token and no-token runs return the same final result (R-312).
17. *Candidate:* facts about what the run did that a caller could act on are in the result, not only in context state; later handlers read them from `current_result` (R-206).
18. *Candidate:* if the action may write files: the result reports each targeted file's path and on-disk status, including dry-run and refused writes (R-110).
19. *Candidate:* each field or value added to a result names the action purpose it serves (R-207).
20. *Candidate:* the action's README states its purpose and what handlers may vary (R-207, R-313).
