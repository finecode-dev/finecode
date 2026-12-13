"""Named refusal causes for safe git reads.

Every state the reader cannot serve — an unsupported format, a limit, a
damaged file — surfaces as a ``GitSafetyError`` carrying one of these
causes, never as an escaped ``zlib`` or ``struct`` exception.
"""

from __future__ import annotations

import enum
from pathlib import Path


class ReadRefusalCause(enum.StrEnum):
    """Why a repository, object or reference could not be read."""

    NOT_A_REPOSITORY = "not-a-repository"
    UNSUPPORTED_FORMAT = "unsupported-format"
    LIMIT_EXCEEDED = "limit-exceeded"
    UNSAFE_PATH = "unsafe-path"
    CORRUPT = "corrupt"
    MISSING_OBJECT = "missing-object"
    FOREIGN_ALTERNATE = "foreign-alternate"
    IO_ERROR = "io-error"
    CANCELLED = "cancelled"


class GitSafetyError(Exception):
    """A git read refused with a named cause."""

    def __init__(
        self,
        cause: ReadRefusalCause,
        path: Path | None = None,
        detail: str = "",
    ) -> None:
        super().__init__(f"{cause.value}: {detail}")
        self.cause = cause
        self.path = path
        self.detail = detail
