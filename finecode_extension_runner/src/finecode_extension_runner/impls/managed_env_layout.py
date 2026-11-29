"""ER binding of IManagedEnvLayout on top of finecode_common."""

import asyncio
import pathlib

from finecode_common import cache_reuse, env_layout
from finecode_extension_api.interfaces import imanagedenvlayout


class ManagedEnvLayout(imanagedenvlayout.IManagedEnvLayout):
    """Answers managed-state and proves cache reuse via finecode_common."""

    def is_managed(self, project_dir: pathlib.Path) -> bool:
        try:
            return env_layout.find_layout(pathlib.Path(project_dir)) is not None
        except env_layout.DeclarationRefused as exc:
            raise imanagedenvlayout.LayoutDeclarationRefusedError(
                exc.case, exc.message
            ) from exc

    async def probe_cache_link(
        self, *, cache_dir: pathlib.Path, env_dir: pathlib.Path
    ) -> None:
        try:
            await asyncio.to_thread(
                cache_reuse.probe_link,
                pathlib.Path(cache_dir),
                pathlib.Path(env_dir),
            )
        except cache_reuse.CacheReuseFailed as exc:
            raise imanagedenvlayout.CacheReuseUnprovenError(
                exc.condition, exc.message
            ) from exc

    async def verify_cache_reuse(
        self, *, cache_dir: pathlib.Path, env_dir: pathlib.Path
    ) -> None:
        try:
            await asyncio.to_thread(
                cache_reuse.verify_installed_payloads,
                pathlib.Path(cache_dir),
                pathlib.Path(env_dir),
            )
        except cache_reuse.CacheReuseFailed as exc:
            raise imanagedenvlayout.CacheReuseUnprovenError(
                exc.condition, exc.message
            ) from exc
