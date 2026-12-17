"""The bounded process runner: no shell, bounded time and output (Task 4.5)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import psutil  # type: ignore[import-untyped]
import pytest

from finecode_hub.process import (
    OutputMode,
    ProcessFailure,
    ProcessFailureKind,
    ProcessLimits,
    decode_tail,
    run_bounded,
)


def _limits(**overrides: object) -> ProcessLimits:
    values: dict[str, object] = {"total_s": 30.0, "stdout_limit": 1024 * 1024}
    values.update(overrides)
    return ProcessLimits(**values)  # type: ignore[arg-type]


async def test_runs_an_argument_list_without_a_shell(tmp_path: Path) -> None:
    result = await run_bounded(
        ["printf", "%s", "a;b $(x) `y`"],
        cwd=tmp_path,
        env={},
        limits=_limits(),
        stdout_mode=OutputMode.WHOLE,
    )
    assert result.stdout == b"a;b $(x) `y`"
    assert result.exit_status == 0


async def test_whole_output_over_the_limit_fails_and_kills(tmp_path: Path) -> None:
    script = "import sys; sys.stdout.write('x' * (2*1024*1024)); sys.stdout.flush()"
    with pytest.raises(ProcessFailure) as exc_info:
        _ = await run_bounded(
            [sys.executable, "-c", script],
            cwd=tmp_path,
            env={},
            limits=_limits(stdout_limit=1024 * 1024),
            stdout_mode=OutputMode.WHOLE,
        )
    assert exc_info.value.kind is ProcessFailureKind.OUTPUT_TOO_LARGE


async def test_tail_mode_keeps_the_last_bytes(tmp_path: Path) -> None:
    script = "import sys; sys.stdout.write('a'*100 + 'END'); sys.stdout.flush()"
    result = await run_bounded(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env={},
        limits=_limits(tail_bytes=8),
        stdout_mode=OutputMode.TAIL,
    )
    assert result.stdout == b"aaaaaEND"
    assert result.stdout_truncated is True


async def test_timeout_kills_the_process_group(tmp_path: Path) -> None:
    marker = tmp_path / "child.pid"
    script = (
        "import subprocess, sys, time, pathlib;"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
        f"pathlib.Path({str(marker)!r}).write_text(str(p.pid));"
        "time.sleep(60)"
    )
    with pytest.raises(ProcessFailure) as exc_info:
        _ = await run_bounded(
            [sys.executable, "-c", script],
            cwd=tmp_path,
            env={},
            limits=_limits(total_s=1.0),
            stdout_mode=OutputMode.WHOLE,
        )
    assert exc_info.value.kind is ProcessFailureKind.TIMED_OUT
    child_pid = int(marker.read_text(encoding="utf-8"))
    assert (
        not psutil.pid_exists(child_pid) or not psutil.Process(child_pid).is_running()
    )


async def test_cancel_kills_and_reraises(tmp_path: Path) -> None:
    task = asyncio.create_task(
        run_bounded(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            cwd=tmp_path,
            env={},
            limits=_limits(total_s=60.0),
            stdout_mode=OutputMode.WHOLE,
        )
    )
    await asyncio.sleep(0.3)
    _ = task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_decode_tail_survives_invalid_utf8() -> None:
    assert decode_tail(b"\xff\xfe ok") == "\ufffd\ufffd ok"
    assert decode_tail(b"abcdef", limit_chars=3) == "def"


async def test_env_and_cwd_are_exactly_those_given(tmp_path: Path) -> None:
    hostile = tmp_path / "hostile"
    hostile.mkdir()
    script = "import os, sys; sys.stdout.write(os.getcwd() + '|' + repr(sorted(os.environ.items())))"
    result = await run_bounded(
        [sys.executable, "-c", script],
        cwd=hostile,
        env={"ONLY": "1"},
        limits=_limits(),
        stdout_mode=OutputMode.WHOLE,
    )
    text = result.stdout.decode()
    assert text.startswith(f"{hostile}|")
    assert "('ONLY', '1')" in text
    assert "PATH" not in text
