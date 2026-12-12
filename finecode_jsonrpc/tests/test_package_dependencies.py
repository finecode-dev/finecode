"""Packaging guards for the Hub release line (Task 1.1)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any, cast

REPO_ROOT = Path(__file__).resolve().parents[2]
PYPROJECT = REPO_ROOT / "finecode_jsonrpc" / "pyproject.toml"


def _project() -> Any:
    return cast(Any, tomllib.loads(PYPROJECT.read_text()))["project"]


def _dist_name(requirement: str) -> str:
    name = re.split(r"[ \t<>=!~;\[]", requirement.strip(), maxsplit=1)[0]
    return name.lower().replace("_", "-")


def test_declares_no_extension_api() -> None:
    deps = _project()["dependencies"]
    names = [_dist_name(d) for d in deps]
    assert "finecode-extension-api" not in names, deps


def test_import_contract_forbids_extension_api() -> None:
    data = tomllib.loads(PYPROJECT.read_text())
    contracts = data["tool"]["importlinter"]["contracts"]
    contract = next(c for c in contracts if c["id"] == "jsonrpc-backend-neutral")
    assert "finecode_extension_api" in contract["forbidden_modules"]
