"""Open-line state shared by every stderr writer of one batch.

A marked partial appends its text to the current line without erasing it; any
other writer ends the open line first so its output starts on a fresh line.
"""

from __future__ import annotations

import sys


class StderrLine:
    """Tracks the one open stderr line a batch's writers share."""

    def __init__(self) -> None:
        self._open = False
        #: The last preview label printed, marked or unmarked. A marked label
        #: prints only when it differs from this.
        self.last_label: str | None = None

    @property
    def is_open(self) -> bool:
        """Whether a marked line is currently open (text without newline)."""
        return self._open

    def write_marked(self, label: str, text: str) -> None:
        """Append marked-partial *text*, printing *label* only on change."""
        if label != self.last_label:
            if self._open:
                _ = sys.stderr.write("\n")
            _ = sys.stderr.write(label)
            self.last_label = label
        _ = sys.stderr.write(text)
        _ = sys.stderr.flush()
        self._open = True

    def end_line(self) -> None:
        """Write the pending newline, if a marked line is open."""
        if self._open:
            _ = sys.stderr.write("\n")
            _ = sys.stderr.flush()
            self._open = False

    def before_other_output(self) -> None:
        """End the open line before unrelated stderr output."""
        self.end_line()
