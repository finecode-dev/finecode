# Changelog

## Unreleased

The handler uses `IManagedEnvLayout`, requires `finecode_extension_api` >= 0.6.1.

Managed workspaces: `create_env` refuses (ADR-0112 — virtualenv cannot prove hardlink reuse of the shared uv cache); unmanaged behavior unchanged.
