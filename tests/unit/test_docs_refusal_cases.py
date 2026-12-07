"""Every refusal case is documented (P2.8, D37.G11).

The managed-setup table in `developing-finecode.md` lists each member of
`RefusalCase`, so a new refusal without a documented row fails here.
"""

from __future__ import annotations

import re
import typing
from pathlib import Path

from finecode_common import env_layout

_DOCS_TABLE = (
    Path(__file__).resolve().parents[2] / "docs" / "guides" / "developing-finecode.md"
)


def test_docs_list_every_refusal_case() -> None:
    """Each `RefusalCase` member has a row in the refusal table."""
    text = _DOCS_TABLE.read_text(encoding="utf-8")
    rows = set(re.findall(r"^\| `([^`]+)` \|", text, flags=re.MULTILINE))
    missing = sorted(
        case for case in typing.get_args(env_layout.RefusalCase) if case not in rows
    )
    assert not missing, "refusal cases without a docs row: " + ", ".join(missing)
