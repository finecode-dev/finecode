"""FineCode's own product definition at the repository root (Task 4.4)."""

from __future__ import annotations

import re
from pathlib import Path

from finecode_hub.products.definition import parse_definition

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_finecode_definition_parses_with_its_container_settings() -> None:
    parsed = parse_definition((REPO_ROOT / "finecode-product.toml").read_bytes())
    assert parsed.unknown_keys == ()
    assert parsed.container is not None
    compose = (
        REPO_ROOT / ".devcontainer" / "docker-compose.devcontainer.yml"
    ).read_text(encoding="utf-8")
    image = re.search(r"^\s*image:\s*(\S+)", compose, re.MULTILINE)
    user = re.search(r"^\s*user:\s*(\S+)", compose, re.MULTILINE)
    cap = re.search(r"cap_add:\s*\[([^\]]+)\]", compose)
    assert image is not None and user is not None and cap is not None
    assert parsed.container.image == image.group(1)
    assert parsed.container.user == user.group(1)
    assert [c.value for c in parsed.container.capabilities] == [
        c.strip() for c in cap.group(1).split(",")
    ]


def test_finecode_start_command_sets_the_autostart_variable() -> None:
    parsed = parse_definition((REPO_ROOT / "finecode-product.toml").read_bytes())
    assert parsed.container is not None
    joined = [" ".join(command) for command in parsed.container.start]
    assert any(
        "FINECODE_WM_AUTOSTART=" in text
        and not text.split("FINECODE_WM_AUTOSTART=", 1)[1].startswith((" ", '"', "'0'"))
        and "start-wm-server.sh" in text
        for text in joined
    )


def test_finecode_start_command_sets_the_otlp_endpoint() -> None:
    """FineCode's WM exports to the product's otel stack through its forwarder."""
    parsed = parse_definition((REPO_ROOT / "finecode-product.toml").read_bytes())
    assert parsed.unknown_keys == ()
    assert parsed.container is not None
    joined = [" ".join(command) for command in parsed.container.start]
    assert any(
        "FINECODE_WM_AUTOSTART=1" in text
        and "FINECODE_OTLP_ENDPOINT=http://otel-lgtm:4317" in text
        and "start-wm-server.sh" in text
        for text in joined
    )
