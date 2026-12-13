"""Copies into a Hub-owned repository carry verified closures.

Only reachable, name-verified objects land in the destination, each after
everything it references; an interrupted copy is finished by a rerun, a
second copy writes nothing, and a forged source object is refused instead
of written.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import zlib
from collections.abc import Generator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from finecode_hub.gitsafe.objects import ObjectId


@contextlib.contextmanager
def _refuses(errors: ModuleType, name: str) -> Generator[None, None, None]:
    """Assert the body fails with the named refusal cause."""
    with pytest.raises(errors.GitSafetyError) as exc_info:
        yield
    assert exc_info.value.cause == errors.ReadRefusalCause[name]


def _load() -> tuple[ModuleType, ModuleType, ModuleType, ModuleType]:
    # Deferred so each red test fails with an ImportError on the new
    # modules instead of a single collection error.
    from finecode_hub.gitsafe import errors, limits, repository, transfer  # noqa: PLC0415, I001

    return errors, limits, repository, transfer


def _git(repo: Path, *args: str) -> bytes:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        check=False,
        timeout=120,
    )
    assert completed.returncode == 0, (args, completed.stderr.decode("utf-8"))
    return completed.stdout


def _init_repo(path: Path) -> Path:
    _ = path.mkdir(parents=True, exist_ok=True)
    _ = _git(path, "init", "-q")
    _ = _git(path, "config", "user.name", "Test")
    _ = _git(path, "config", "user.email", "test@example.com")
    _ = _git(path, "config", "commit.gpgsign", "false")
    _ = _git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    return path


def _commit_all(repo: Path, message: str) -> None:
    _ = _git(repo, "add", "-A")
    _ = _git(repo, "commit", "-q", "-m", message)


def _fixture(tmp_path: Path) -> tuple[Any, Any, Any, Any, Path, Path]:
    errors, limits, repository, transfer = _load()
    origin = _init_repo(tmp_path / "origin")
    _ = (origin / "a.txt").write_text("a\n", encoding="utf-8")
    nested = origin / "sub"
    _ = nested.mkdir()
    _ = (nested / "b.txt").write_text("b\n", encoding="utf-8")
    _ = _commit_all(origin, "first")
    _ = (origin / "a.txt").write_text("a\nsecond\n", encoding="utf-8")
    _ = _commit_all(origin, "second")
    _ = _git(origin, "tag", "-a", "-m", "release", "v1")
    hub = tmp_path / "hub.git"
    _ = _git(tmp_path, "init", "-q", "--bare", str(hub))
    return errors, limits, repository, transfer, origin, hub


def _closure(repo: Path) -> set[str]:
    out = _git(
        repo,
        "cat-file",
        "--batch-all-objects",
        "--batch-check=%(objectname)",
    )
    return {line.strip() for line in out.decode("utf-8").splitlines() if line.strip()}


def test_copies_closure_that_fsck_accepts(tmp_path: Path) -> None:
    """The tips' closure lands verified, with nothing borrowed.

    Every reachable object is copied name-verified, the destination passes
    `git fsck`, and no alternate is created.
    """
    _errors, limits, repository, transfer = _load()
    _errors, _limits, _repository, _transfer, origin, hub = _fixture(tmp_path)
    head = _git(origin, "rev-parse", "HEAD").decode().strip()
    tag = _git(origin, "rev-parse", "v1").decode().strip()
    bounds = limits.Limits()
    with repository.open_bare(
        origin / ".git", limits=bounds, budget=limits.Budget(120.0)
    ) as source:
        count = transfer.copy_reachable(
            source,
            hub,
            [ObjectId(bytes.fromhex(head)), ObjectId(bytes.fromhex(tag))],
            budget=limits.Budget(120.0),
        )
    assert count == len(_closure(origin))
    with repository.open_bare(
        hub, limits=bounds, budget=limits.Budget(120.0)
    ) as stored:
        for oid_hex in _closure(origin):
            _ = stored.objects.read(ObjectId(bytes.fromhex(oid_hex)))
            assert _git(origin, "cat-file", "-p", oid_hex) == _git(
                hub, "cat-file", "-p", oid_hex
            )
    assert not (hub / "objects" / "info" / "alternates").exists()
    _ = _git(hub, "fsck", "--strict")


def test_second_copy_writes_nothing(tmp_path: Path) -> None:
    """A copy over a complete destination writes nothing.

    Objects the destination already holds stop the walk, so a rerun is
    free.
    """
    _errors, limits, repository, transfer = _load()
    _errors, _limits, _repository, _transfer, origin, hub = _fixture(tmp_path)
    head = _git(origin, "rev-parse", "HEAD").decode().strip()
    bounds = limits.Limits()
    with repository.open_bare(
        origin / ".git", limits=bounds, budget=limits.Budget(120.0)
    ) as source:
        first = transfer.copy_reachable(
            source,
            hub,
            [ObjectId(bytes.fromhex(head))],
            budget=limits.Budget(120.0),
        )
        second = transfer.copy_reachable(
            source,
            hub,
            [ObjectId(bytes.fromhex(head))],
            budget=limits.Budget(120.0),
        )
    assert first > 0
    assert second == 0


def _reachable(repo: Path, *tips: str) -> set[str]:
    """Object ids git reaches from the tips."""
    out = _git(repo, "rev-list", "--objects", *tips)
    return {
        line.split()[0] for line in out.decode("utf-8").splitlines() if line.strip()
    }


def test_interrupted_copy_is_completed_by_rerun(tmp_path: Path) -> None:
    """An interrupted copy is finished by a rerun.

    Objects land only after their references, so stopping midway leaves a
    prefix a rerun completes.
    """
    errors, limits, repository, transfer = _load()
    _errors, _limits, _repository, _transfer, origin, hub = _fixture(tmp_path)
    head = _git(origin, "rev-parse", "HEAD").decode().strip()
    bounds = limits.Limits()
    calls = 0

    def _cancel() -> bool:
        nonlocal calls
        calls += 1
        return calls > 2

    with repository.open_bare(
        origin / ".git", limits=bounds, budget=limits.Budget(120.0)
    ) as source:
        with _refuses(errors, "CANCELLED"):
            transfer.copy_reachable(
                source,
                hub,
                [ObjectId(bytes.fromhex(head))],
                budget=limits.Budget(120.0, cancelled=_cancel),
            )
        done = transfer.copy_reachable(
            source,
            hub,
            [ObjectId(bytes.fromhex(head))],
            budget=limits.Budget(120.0),
        )
    assert done > 0
    with repository.open_bare(
        hub, limits=bounds, budget=limits.Budget(120.0)
    ) as stored:
        for oid_hex in _reachable(origin, head):
            _ = stored.objects.read(ObjectId(bytes.fromhex(oid_hex)))
    _ = _git(hub, "fsck", "--strict")


def test_forged_source_object_is_not_written(tmp_path: Path) -> None:
    """A forged source object is refused, never written.

    The copy fails closed when a source object does not hash to its name,
    and the destination stays without it.
    """
    errors, limits, repository, transfer = _load()
    _errors, _limits, _repository, _transfer, origin, hub = _fixture(tmp_path)
    oid_hex = _git(origin, "rev-parse", "HEAD:a.txt").decode().strip()
    blob = origin / ".git" / "objects" / oid_hex[:2] / oid_hex[2:]
    _ = blob.chmod(0o644)
    _ = blob.write_bytes(zlib.compress(b"blob 9\0forged!!!"))

    bounds = limits.Limits()
    with (
        repository.open_bare(
            origin / ".git", limits=bounds, budget=limits.Budget(120.0)
        ) as source,
        _refuses(errors, "CORRUPT"),
    ):
        transfer.copy_reachable(
            source,
            hub,
            [ObjectId(bytes.fromhex(oid_hex))],
            budget=limits.Budget(120.0),
        )
    dest = hub / "objects" / oid_hex[:2] / oid_hex[2:]
    assert not dest.exists()
