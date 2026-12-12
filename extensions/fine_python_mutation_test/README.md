# `fine_python_mutation_test` — opt-in mutation testing

Enables the project-scoped action `run_mutation_tests`. It runs mutmut
3.8.1 once, in a dedicated single-interpreter `mutation` env, on the
project's sources or on the given `file_paths`, and returns one `INFO`
diagnostic per surviving (`survived`) or untested (`no-tests`) mutant.
Projects that do not enable this preset see no change beyond the accepted
dependency costs.

## Enabling it

FineCode's own projects select the `mutation` extra of
`finecode_dev_common_preset` in the gitignored
`finecode-workspace-user.toml`:

```toml
extras = { finecode_dev_common_preset = ["mutation"] }
```

A project that opts in also declares a `mutation` dependency group holding
its test dependencies, so the `mutation` env can run the suite. Copy the
`testing` entries into it — do not use `include-group`: the mutation run
must keep working even if the `testing` group is later reshaped for the
matrix, and a copied group keeps the two on the same pins today without
coupling their futures (issue #1123).

```toml
[dependency-groups]
testing = ["pytest>=8.0.0,<10.0.0", "pytest-asyncio>=0.24.0"]
mutation = ["pytest>=8.0.0,<10.0.0", "pytest-asyncio>=0.24.0"]
```

## Costs

One more venv per opting project (`mutation`), installed with one
interpreter, plus the project installed editable inside it. The preset
package itself depends only on `fine_python_src_artifacts`, `fine_test`
and `finecode_extension_api` — never on `fine_python_mutmut` or mutmut.
