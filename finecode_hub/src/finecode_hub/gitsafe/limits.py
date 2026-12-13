"""Size and time bounds for safe git reads."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from .errors import GitSafetyError, ReadRefusalCause


@dataclass(frozen=True)
class Limits:
    """Bounds every git read honours."""

    max_object_bytes: int = 256 * 1024 * 1024
    max_delta_depth: int = 512
    max_metadata_bytes: int = 64 * 1024 * 1024
    repository_time_s: float = 120.0


class Budget:
    """A deadline shared by every read of one repository."""

    def __init__(
        self, limit_s: float, cancelled: Callable[[], bool] = lambda: False
    ) -> None:
        self._deadline = time.monotonic() + limit_s
        self._cancelled = cancelled

    def check(self) -> None:
        """Fail closed when the deadline passed or cancellation was requested."""
        if self._cancelled():
            raise GitSafetyError(
                ReadRefusalCause.CANCELLED, None, "operation cancelled"
            )
        if time.monotonic() >= self._deadline:
            raise GitSafetyError(
                ReadRefusalCause.LIMIT_EXCEEDED, None, "budget exhausted"
            )
