"""Bounded process runner: an argument list, a time bound, an output bound."""

from __future__ import annotations

import asyncio
import contextlib
import enum
import os
import signal
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path


class OutputMode(enum.StrEnum):
    """How stdout is held: whole, or only its last bytes."""

    WHOLE = "whole"
    TAIL = "tail"


@dataclass(frozen=True)
class ProcessLimits:
    """The bounds of one run."""

    total_s: float
    stdout_limit: int
    tail_bytes: int = 65536


@dataclass(frozen=True)
class ProcessResult:
    """A finished run: exit status and the bounded output."""

    argv: tuple[str, ...]
    exit_status: int
    stdout: bytes
    stderr_tail: bytes
    stdout_truncated: bool


class ProcessFailureKind(enum.StrEnum):
    """Why a run did not finish normally."""

    CANNOT_START = "cannot-start"
    TIMED_OUT = "timed-out"
    OUTPUT_TOO_LARGE = "output-too-large"


class ProcessFailure(Exception):
    """A run that could not start, timed out, or passed its output bound."""

    def __init__(
        self,
        kind: ProcessFailureKind,
        argv: tuple[str, ...],
        detail: str,
        stderr_tail: bytes = b"",
    ) -> None:
        super().__init__(detail)
        self.kind = kind
        self.argv = argv
        self.detail = detail
        self.stderr_tail = stderr_tail


def decode_tail(data: bytes, limit_chars: int = 4096) -> str:
    """Decode bytes as UTF-8 with replacement, keeping the last characters."""
    text = data.decode("utf-8", errors="replace")
    if limit_chars <= 0:
        return ""
    return text[-limit_chars:]


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        with contextlib.suppress(ProcessLookupError):
            proc.kill()


async def run_bounded(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    limits: ProcessLimits,
    stdout_mode: OutputMode,
) -> ProcessResult:
    """Run ``argv`` without a shell, bounded in time and output.

    WHOLE mode fails when stdout passes ``stdout_limit``; TAIL mode keeps
    only the last ``tail_bytes``. On timeout, cancellation or an oversized
    WHOLE output the process group is killed.
    """
    argv_tuple = tuple(argv)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv_tuple,
            cwd=os.fspath(cwd),
            env=dict(env),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise ProcessFailure(
            ProcessFailureKind.CANNOT_START,
            argv_tuple,
            f"cannot start {argv_tuple[0] if argv_tuple else ''}: {exc}",
        ) from exc

    stdout_parts: list[bytes] = []
    tail = bytearray()
    truncated = False
    too_large = False
    stderr_tail = bytearray()

    assert proc.stdout is not None
    assert proc.stderr is not None

    def note_stdout(chunk: bytes) -> None:
        nonlocal truncated, too_large
        if stdout_mode is OutputMode.TAIL:
            tail.extend(chunk)
            excess = len(tail) - limits.tail_bytes
            if excess > 0:
                del tail[:excess]
                truncated = True
        else:
            stdout_parts.append(chunk)
            if sum(len(part) for part in stdout_parts) > limits.stdout_limit:
                too_large = True
                _kill_group(proc)

    def note_stderr(chunk: bytes) -> None:
        stderr_tail.extend(chunk)
        excess = len(stderr_tail) - limits.tail_bytes
        if excess > 0:
            del stderr_tail[:excess]

    async def drain(stream: asyncio.StreamReader, note: object) -> None:
        assert isinstance(note, object)
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return
            if note is note_stdout:
                note_stdout(chunk)
            else:
                note_stderr(chunk)

    out_task = asyncio.create_task(drain(proc.stdout, note_stdout))
    err_task = asyncio.create_task(drain(proc.stderr, note_stderr))
    wait_task = asyncio.create_task(proc.wait())

    async def settle() -> None:
        _kill_group(proc)
        try:
            await asyncio.wait_for(
                asyncio.shield(asyncio.gather(out_task, err_task, wait_task)),
                timeout=10.0,
            )
        except TimeoutError:
            _ = out_task.cancel()
            _ = err_task.cancel()
            _ = wait_task.cancel()

    try:
        done, _pending = await asyncio.wait(
            {out_task, err_task, wait_task}, timeout=limits.total_s
        )
        if wait_task not in done:
            await settle()
            raise ProcessFailure(
                ProcessFailureKind.TIMED_OUT,
                argv_tuple,
                f"timed out after {limits.total_s} s: {argv_tuple[0] if argv_tuple else ''}",
                bytes(stderr_tail),
            )
        await asyncio.gather(out_task, err_task)
    except ProcessFailure:
        raise
    except asyncio.CancelledError:
        await settle()
        raise

    if too_large:
        raise ProcessFailure(
            ProcessFailureKind.OUTPUT_TOO_LARGE,
            argv_tuple,
            f"stdout passed {limits.stdout_limit} bytes: {argv_tuple[0] if argv_tuple else ''}",
            bytes(stderr_tail),
        )
    stdout_data = (
        bytes(tail) if stdout_mode is OutputMode.TAIL else b"".join(stdout_parts)
    )
    return ProcessResult(
        argv=argv_tuple,
        exit_status=wait_task.result(),
        stdout=stdout_data,
        stderr_tail=bytes(stderr_tail),
        stdout_truncated=truncated,
    )
