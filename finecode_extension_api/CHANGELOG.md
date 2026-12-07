# Changelog for `finecode_extension_api`

## 0.6.2

Additive: the new `ISetupInstallations` interface, `InstallationPaths`
and `InstallationsRecordError`; no existing interface changed.

## 0.6.1

Additive: the new `IManagedEnvLayout` interface and its two exceptions
(`LayoutDeclarationRefusedError`, `CacheReuseUnprovenError`); no existing
interface changed.

## 0.6.0 — BREAKING

Breaking changes (minor bump is breaking in `0.x`):

- `ICommandRunner.run()` is now a plain method returning an async context
  manager that owns its bounded process: `async with runner.run(...) as proc`.
  The scope stops whatever is still alive at exit, waits a bounded time,
  releases the work slot and local-cap permit, and propagates under the
  body's exception precedence. Entering the scope twice raises
  `RuntimeError`.
- `ICommandRunner.run()` and `run_to_completion()` default
  `new_process_group` to `True`: the child runs in a session of its own.
- Buffered output reads (`get_output`/`get_error_output`) on a bounded
  process raise `ProcessOutputIncompleteError` once the stream's drain failed
  or was abandoned, instead of returning a prefix.
- A program the OS cannot start raises `ProgramStartError` instead of
  `OSError` from every `ICommandRunner` spawning method (`run`,
  `run_to_completion`, `run_sync`, `start_long_running`). The original
  `OSError` is its `__cause__`, and `.errno`, `.strerror`, `.program` and
  `.cwd` are set. Replace `except OSError` (or `FileNotFoundError`) around a
  spawn with `except CommandStartError`.
- `CommandNotLaunchableError` (and so `UnsafeBatchArgumentError` and
  `UnlaunchableProgramError`) no longer subclasses `ValueError`; it is a
  `CommandStartError`. Replace `except (OSError, CommandNotLaunchableError)`
  with `except CommandStartError`.
- An early close or a cancellation of `IProjectActionRunner.run_action_iter`
  now cancels the child run and waits up to 5.0 s for its stop; a
  cancelled delegated `run_action` waits the same way. `IProjectActionRunner`
  no longer has a `delegated_calls_outcome()` read.

Additions:

- `ICommandRunner.run_to_completion()` — run a command as one unit of work
  and return its finished process.
- `OwnedProcessNotStoppedError` (with `.pids`) and
  `ProcessOutputIncompleteError` (with `.stream`).
- `CommandStartError`, the base of every "the command could not be started"
  error, and its subtype `ProgramStartError`.
- `RunActionContext.delegated_calls_outcome()` and
  `code_action.DelegatedCallsOutcome`: whether every delegated call of the
  handler's own action run ended stopped.
- `finecode_extension_api.interfaces` — a curated facade re-exporting the
  22 core service interfaces as the same class objects, so extension
  authors import them from one place.
- `code_action.RunActionPartialResult` — base class for an action's separate
  partial-result type, with its own `update()` and `to_text()`.
- `Action.PARTIAL_RESULT_TYPE` (default `None`, meaning partials have
  `RESULT_TYPE`) — declaring the separate type.
  `PartialResultSender.send()` accepts partial results too.
- `ActionRef.partial_result_type`, `ActionRunIterator` (with `final_result()`),
  `FinalResultUnavailable`, and the `run_action_iter` return type using them.
