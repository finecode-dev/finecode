# `fine_python_mutmut` — mutation testing with mutmut

Language handler for `run_python_mutation_tests` (the Python subaction of
`run_mutation_tests`). It runs mutmut 3.8.1 once per invocation on the
project's sources, in a mirror under the `mutation` env's cache dir, and
returns one `INFO` diagnostic per survived or untested mutant. Linux and
macOS only: on `win32` the handler fails before starting any process,
because mutmut's worker isolation imports `resource`.

## What mutmut does not mutate, and why

mutmut builds one trampoline per outermost function, so the gaps below are
structural, not configuration (`mutmut/mutation/file_mutation.py`):

- Decorated functions are skipped, except a lone `@staticmethod` or
  `@classmethod`. Copying a decorated function for the trampoline setup can
  repeat side effects (for example two `@app.post("/foo")` registrations),
  decorators run at import time so mutating their arguments can break the
  import, and `@property` breaks the trampoline's signature assignment,
  which expects a plain function. `@staticmethod` and `@classmethod` are
  predictable enough to trampoline.
- Decorators themselves are never mutated. A decorated class is still
  recursed into: the decorator stays on the original class and only its
  methods get trampolines.
- A nested function is never mutated on its own; its mutations belong to
  the enclosing function's mutants.

## Opting code out with pragmas

- `# pragma: no mutate` on a line suppresses only that line's mutants. Use
  it for an interpreter- or platform-only line.
- `# pragma: no mutate block` (or `start` / `end`) suppresses a whole
  region. Use it for such a branch longer than one line: the bare form
  covers its own line only (mutmut 3.8.1 `pragma_handling.py`).

## Cache rules: when verdicts are reused

The work dir holds a `fingerprint.json` over everything except mutated
source text: the mutmut version, the rendered `[tool.mutmut]` table, the
scope, the list of source `.py` paths, the sha256 of every other mirrored
file (tests, configs, data), and the `name==version` set of the `mutation`
env. A run rebuilds `mutants/` from scratch when the fingerprint differs,
when the fingerprint file is missing, or when a `dirty` marker is left
behind — the marker is written before mutmut starts and removed only after
the result is read, so an interrupted run is always rebuilt. When the
fingerprint matches, mutmut's per-function hashes decide which verdicts are
reused. In particular, adding a test or changing a config gives fresh
verdicts, while editing only mutated source text is left to mutmut.

Only one run per project at a time: the handler holds a non-blocking
exclusive lock from the mirror sync until the result is built, and a second
concurrent run fails at once naming the project. The project dir itself is
never touched: mutmut runs in the mirror, so no `mutants/` directory ever
appears next to the sources and `run_tests` keeps collecting the same ids.

## One worker per run

`mutmut run` always gets `--max-children 1`: the run leases a single work
slot, and mutmut's workers are forked inside that slot's scope. Scoping a
run with `file_paths` is the supported way to make a large project cheaper.
Leasing several slots for one forking process needs a core contract change
(issue #1124); until then the limit stays.

## Configuration

`MutmutRunMutationTestsHandlerConfig`:

- `addopts: list[str] = []` — extra pytest arguments, forwarded as mutmut's
  `pytest_add_cli_args`. The preset sets `--asyncio-mode=auto`, the same as
  `PytestRunTestsHandler`.
- `do_not_mutate_patterns: list[str] = []` — extra `do_not_mutate`
  patterns beyond mutmut's defaults.
- `also_copy: list[str] = []` — extra project-relative paths copied into
  the mirror, added to mutmut's own `also_copy` entries.

The `[tool.mutmut]` table in the mirror's `pyproject.toml` is owned by the
handler; every other table is kept from the project's file. The handler
writes exactly `source_paths`, `only_mutate` (the scope, if any),
`pytest_add_cli_args`, `do_not_mutate_patterns`, `also_copy`,
`use_git_change_detection = false` and `on_dependency_change = "ignore"`.
A `[tool.mutmut]` table in the project contributes only `source_paths`,
resolved through mutmut's own config loader, so an empty scope mutates
exactly what mutmut would choose in the project dir.

## Findings and failures

Each reported verdict becomes one diagnostic at the mutated line (or the
`def` line, or file line 1, per the position rules): `severity = INFO`,
`code = "survived"` or `"no-tests"`, `source = "mutmut"`. An `INFO` finding
never fails the run. The run fails instead, never presenting a partial
result, when mutmut exits non-zero, when the clean test run fails, when
mutmut reports syntax it cannot handle in an in-scope file, when a result
file is missing or unparseable, or when a listed file lies outside the
mutated source paths.

Raising the `mutmut==3.8.1` pin reruns the verdict-mapping and
mutant-position tests: both encode mutmut 3.8.1's tables and diff format.
