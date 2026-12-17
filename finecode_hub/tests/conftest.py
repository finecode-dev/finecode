"""Make the ``tests`` package importable from ``__init__``-less test dirs.

``tests/gitsafe/`` and ``tests/products/`` hold no ``__init__.py``, so for a
module collected from one of those directories pytest prepends only that
directory to ``sys.path`` and ``from tests.support import ...`` fails. This
hook prepends the project directory instead, so shared fixtures stay
importable from every test directory.
"""

from __future__ import annotations

import sys
from pathlib import Path

_PROJECT_DIR = str(Path(__file__).resolve().parent.parent)
if _PROJECT_DIR not in sys.path:
    sys.path.insert(0, _PROJECT_DIR)
