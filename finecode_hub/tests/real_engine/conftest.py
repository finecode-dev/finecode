"""Skip rule for tests that need a real container engine.

Every real-engine test is skipped, with a reason naming what is missing,
when ``docker`` does not resolve on ``PATH`` or ``docker version`` does
not answer within 10 seconds. A run that collects nothing instead of
reporting skips hides that mistake, so each test is skipped individually
through the autouse fixture below.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

_skip_reason: str | None = None
_checked = False


def _docker_skip_reason() -> str | None:
    global _skip_reason, _checked
    if _checked:
        return _skip_reason
    _checked = True
    docker = shutil.which("docker")
    if docker is None:
        _skip_reason = "docker not found: `docker` does not resolve on PATH"
        return _skip_reason
    try:
        result = subprocess.run(
            [docker, "version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _skip_reason = "docker version did not answer within 10 s"
        return _skip_reason
    except OSError as error:
        _skip_reason = f"docker version could not run: {error}"
        return _skip_reason
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        first = detail[0] if detail else "no output"
        _skip_reason = f"docker version failed: {first}"
    return _skip_reason


@pytest.fixture(scope="session", autouse=True)
def require_docker_engine() -> None:
    reason = _docker_skip_reason()
    if reason is not None:
        pytest.skip(reason)
