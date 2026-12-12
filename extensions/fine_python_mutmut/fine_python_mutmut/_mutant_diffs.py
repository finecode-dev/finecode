"""Fetch unified diffs for mutants (helper subprocess).

Run with ``cwd`` set to the mutation mirror. Prints a JSON object mapping each
requested mutant name to its unified diff, computed with mutmut's own
``mutation.diff_apply.get_diff_for_mutant``. A mutant whose diff cannot be
read maps to an empty string; the caller degrades its position to the ``def``
line rather than failing the run for a display detail.
"""

from __future__ import annotations

import json
import sys

from mutmut.mutation.diff_apply import get_diff_for_mutant


def main() -> None:
    names = sys.argv[1:]
    diffs: dict[str, str] = {}
    for name in names:
        try:
            diffs[name] = get_diff_for_mutant(name)
        except Exception as exc:  # noqa: BLE001 -- any unreadable diff degrades to DEF_LINE
            _ = exc
            diffs[name] = ""
    print(json.dumps(diffs))


if __name__ == "__main__":
    main()
