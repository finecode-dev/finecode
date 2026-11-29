"""Managed environment layout service and its exceptions."""

import pathlib
import typing


class LayoutDeclarationRefusedError(Exception):
    """The layout declaration for a project is broken or foreign.

    ``case`` and ``message`` are display text, not API contract: they carry
    the resolver's refusal case id and message so handlers and the CLI can
    report them. Handlers must not branch on them.
    """

    def __init__(self, case: str, message: str) -> None:
        self.case = case
        self.message = message
        super().__init__(f"{case}: {message}")


class CacheReuseUnprovenError(Exception):
    """An environment does not reuse the shared packages cache.

    ``condition`` and ``message`` are display text, not API contract: they
    carry the failed condition id and message so handlers can report them.
    Handlers must not branch on them.
    """

    def __init__(self, condition: str, message: str) -> None:
        self.condition = condition
        self.message = message
        super().__init__(f"{condition}: {message}")


class IManagedEnvLayout(typing.Protocol):
    """Trusted answers about FineCode's managed environment layout.

    A project is *managed* when its workspace declares, in a layout file,
    that environments and the shared packages cache live outside the source
    root. Handlers that create or fill environments use this service to learn
    that state and to prove that installs reuse the shared cache instead of
    copying from it.

    Only the Extension Runner supplies it. Any other binding (a service
    declaration, a preset or an activator) is refused, because a substitute
    answering "unmanaged" would let installs silently copy instead of reusing
    the cache. Declare it as a required dependency; never fall back to
    "unmanaged".
    """

    def is_managed(self, project_dir: pathlib.Path) -> bool:
        """Return whether the project in ``project_dir`` is managed.

        Answers for the directory named, not for the Extension Runner's own
        project.

        Raises :class:`LayoutDeclarationRefusedError` when the project's
        layout declaration is refused; the caller must report it instead of
        treating the project as unmanaged.
        """
        ...

    async def probe_cache_link(
        self, *, cache_dir: pathlib.Path, env_dir: pathlib.Path
    ) -> None:
        """Prove that ``env_dir`` can share files with ``cache_dir``.

        Call it in a managed project before changing anything in the
        environment. ``cache_dir`` is the packages cache the installer will
        actually use; ``env_dir`` is the environment being written. On
        success, tell the installer to link files from the cache, not copy.

        Currently files are shared through hardlinks: the probe links a
        scratch file from the cache into the environment, checks that both
        are the same file, and removes both whatever the outcome.

        Raises :class:`CacheReuseUnprovenError` when the environment cannot
        share files with the cache.
        """
        ...

    async def verify_cache_reuse(
        self, *, cache_dir: pathlib.Path, env_dir: pathlib.Path
    ) -> None:
        """Prove that an install into ``env_dir`` reused files from ``cache_dir``.

        Call it after a successful install into a managed project's
        environment, with the same directories as :meth:`probe_cache_link`.
        Every non-editable package in the environment must share at least
        one file with its entry in the cache.

        Currently only uv's cache layout is recognized. Any other cache fails
        with :class:`CacheReuseUnprovenError`, so handlers for other
        installers cannot use this method yet.

        Raises :class:`CacheReuseUnprovenError` when a package was copied or
        its cache entry cannot be found.
        """
        ...
