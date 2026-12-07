# Changelog

## Unreleased

The handler uses `IManagedEnvLayout`, requires `finecode_extension_api` >= 0.6.1.

Managed workspaces: `install_deps_in_env` refuses (ADR-0112 — pip cannot prove hardlink reuse of the shared uv cache); unmanaged behavior unchanged.

## 0.3.0a0

`[project.optional-dependencies]` is now resolved by the installer; extras named on a dependency spec are installed. Previously ignored.
