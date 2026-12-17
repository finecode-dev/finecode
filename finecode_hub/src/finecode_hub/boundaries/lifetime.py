"""Server lifetime from running boundaries (Task 4.15)."""

from __future__ import annotations

import time
from pathlib import Path

from finecode_hub.errors import HubRefusal
from finecode_hub.paths import HubPaths
from finecode_hub.products.records import read_product_data
from finecode_hub.records import read_registry

from .engine import ContainerEngine
from .observe import BoundaryState, observe
from .records import WorkspaceRecord, list_workspace_records


class BoundariesRun:
    """Keeps the server up while a Hub-started boundary runs."""

    def __init__(
        self, paths: HubPaths, engine: ContainerEngine, *, min_interval_s: float = 5.0
    ) -> None:
        self._paths = paths
        self._engine = engine
        self._min_interval_s = min_interval_s
        self._last_answer = False
        self._last_check = 0.0

    async def keeps_alive(self) -> bool:
        now = time.monotonic()
        if now - self._last_check < self._min_interval_s:
            return self._last_answer
        self._last_check = now
        self._last_answer = await self._check()
        return self._last_answer

    async def _check(self) -> bool:
        try:
            registry = read_registry(self._paths.registry_path)
        except HubRefusal:
            return False
        owned = {
            name
            for name, entry in registry.products.items()
            if entry.owner == self._paths.install.id
        }
        if not owned:
            return False
        layouts: dict[str, Path | None] = {}
        for item in list_workspace_records(self._paths):
            if not isinstance(item, WorkspaceRecord):
                continue
            if item.product not in owned or item.container is None:
                continue
            if item.product not in layouts:
                data = read_product_data(self._paths, item.product)
                layouts[item.product] = data.layout_root if data is not None else None
            layout_root = layouts[item.product]
            if layout_root is None:
                continue
            observation = await observe(self._engine, self._paths, item, layout_root)
            if observation.own_state in (
                BoundaryState.RUNNING,
                BoundaryState.PARTLY_STOPPED,
                BoundaryState.UNOBSERVABLE,
            ):
                return True
        return False
