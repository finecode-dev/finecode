"""Resolve mutmut's inputs in the project dir (helper subprocess).

Run with ``cwd`` set to the project dir. It calls mutmut's own config loader,
so ``None`` scope means exactly what mutmut would choose there. Prints JSON::

    {"source_paths": [...], "also_copy": [...]}

Both lists hold project-relative POSIX strings.
"""

from __future__ import annotations

import json

from mutmut.configuration import config, reset_config


def main() -> None:
    reset_config()
    cfg = config()
    source_paths = [p.as_posix() for p in cfg.source_paths]
    also_copy = [p.as_posix() for p in cfg.also_copy]
    print(json.dumps({"source_paths": source_paths, "also_copy": also_copy}))


if __name__ == "__main__":
    main()
