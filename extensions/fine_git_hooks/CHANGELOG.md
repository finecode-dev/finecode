# Changelog

## Unreleased

`install_git_hooks` writes one POSIX `sh` hook in every workspace.

The hook runs the `dev_workspace` interpreter at the environment directory the
Extension Runner reports: relative to the repository root when the environment
is inside the project, absolute otherwise.

The hook needs no `python3` on `PATH`, and a missing interpreter blocks the
commit, naming its path.

Hooks installed earlier keep working until reinstalled with `--force=true`.

The package does not depend on `finecode_common` and needs no newer
`finecode_extension_api`.
