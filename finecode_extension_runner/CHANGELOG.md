# Changelog

## Unreleased

Binds `IManagedEnvLayout` to its ER implementation, answering managed-state
and the cache-reuse proof for extension handlers.

`handler_test_session` and `run_handler` gain keyword-only `unbound_services`:
interfaces listed there have no binding in that session, so a skewed handler
fails with the existing `Service not registered` error. Handler import failures
report the handler name, its source and the import error for every `ImportError`.

`start` takes a required `--venv-dir=<abs path>`: the runner log path and
cache directory derive from it (`<venv-dir>/logs/runner/runner.log`,
`<venv-dir>/cache`) instead of recomputing
`<project>/.venvs/<env>`. The WM resolves the address once and passes it
explicitly.
