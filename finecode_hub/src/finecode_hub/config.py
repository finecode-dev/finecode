"""Reading the Hub configuration."""

from __future__ import annotations

import tomllib

from .errors import HubRefusal, ReasonName
from .paths import HubPaths


def read_hub_config(paths: HubPaths) -> None:
    """Accept a missing `hub.toml` or one holding exactly `format = 1`."""
    try:
        text = paths.config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise HubRefusal(
            ReasonName.CONFIG_UNSUPPORTED,
            f"hub.toml is not valid TOML: {paths.config_path}",
            path=str(paths.config_path),
            key="",
        ) from exc
    for key in data:
        if key == "format":
            continue
        if key == "operations":
            raise HubRefusal(
                ReasonName.CONFIG_UNSUPPORTED,
                f"hub.toml names operations, which this release cannot add: {paths.config_path}",
                path=str(paths.config_path),
                key=key,
            )
        raise HubRefusal(
            ReasonName.CONFIG_UNSUPPORTED,
            f"hub.toml names an unknown key {key!r}: {paths.config_path}",
            path=str(paths.config_path),
            key=key,
        )
    if data.get("format") != 1:
        raise HubRefusal(
            ReasonName.CONFIG_UNSUPPORTED,
            f"hub.toml has an unsupported format: {paths.config_path}",
            path=str(paths.config_path),
            key="format",
        )
