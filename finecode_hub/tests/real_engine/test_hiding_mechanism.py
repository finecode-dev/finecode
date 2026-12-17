"""Measure whether a read-only tmpfs can hide sibling wrappers.

The Hub's hiding mechanism rests on a kernel assumption that was never
measured: a tmpfs mounted over a sibling directory inside the one layout
bind hides that sibling, hard links between the held wrapper and the
shared directory keep working beside the hidden siblings. If any of
these is false, agents in one workspace
can reach another workspace's files or starts break after ordinary
cleanup, so the mechanism must be proven on a real engine before the
generated definition relies on it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

BUSYBOX = "busybox:1.37"
PYTHON_IMAGE = "mcr.microsoft.com/devcontainers/python:3.14"
RESULTS_DIR = Path(__file__).resolve().parent / "results"
REPO_ROOT = Path(__file__).resolve().parents[3]


def record(name: str, values: dict[str, object]) -> None:
    _ = RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / f"hiding-{datetime.now(UTC).date().isoformat()}.json"
    existing: dict[str, object] = {}
    if path.exists():
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            existing = loaded
    existing[name] = values
    _ = path.write_text(
        json.dumps(existing, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def docker(*args: str, timeout: float = 300.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def docker_ok(*args: str, timeout: float = 300.0) -> None:
    result = docker(*args, timeout=timeout)
    assert result.returncode == 0, (
        f"docker {' '.join(args)} failed ({result.returncode}): "
        f"{result.stderr.strip() or result.stdout.strip()}"
    )


def container_name(prefix: str) -> str:
    return f"fc-{prefix}-{uuid.uuid4().hex[:12]}"


def remove_container(name: str) -> None:
    _ = docker("rm", "-f", name, timeout=60.0)


def make_layout(root: Path) -> tuple[Path, Path, Path, Path]:
    shared = root / ".shared"
    product = root / "finecode"
    held = product / "main"
    sibling = product / "other"
    for directory in (shared, held, sibling):
        _ = directory.mkdir(parents=True, exist_ok=True)
    return root, shared, held, sibling


def create_container(
    name: str,
    layout_root: Path,
    hidden: list[Path],
    image: str = BUSYBOX,
) -> None:
    args = [
        "create",
        "--name",
        name,
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--volume",
        f"{layout_root}:{layout_root}",
    ]
    for path in hidden:
        args.extend(["--tmpfs", f"{path}:ro"])
    args.extend([image, "sleep", "infinity"])
    docker_ok(*args, timeout=600.0)


def exec_ok(name: str, *argv: str) -> None:
    docker_ok("exec", name, *argv, timeout=120.0)


def exec_inside(name: str, script: str) -> subprocess.CompletedProcess[str]:
    return docker("exec", name, "sh", "-c", script, timeout=120.0)


def test_tmpfs_over_sibling_hides_it(tmp_path: Path) -> None:
    """A hidden sibling cannot be read or changed from inside, and the host copy is untouched."""
    started = time.perf_counter()
    docker_ok("pull", BUSYBOX, timeout=900.0)
    layout_root, shared, held, sibling = make_layout(tmp_path / "layout")
    secret = sibling / "secret.txt"
    _ = secret.write_text("sibling-secret\n", encoding="utf-8")
    name = container_name("hiding")
    durations: dict[str, float] = {}
    try:
        create_started = time.perf_counter()
        create_container(name, layout_root, [sibling])
        durations["create_s"] = time.perf_counter() - create_started
        start_started = time.perf_counter()
        docker_ok("start", name, timeout=120.0)
        durations["start_s"] = time.perf_counter() - start_started

        read = exec_inside(name, f"cat {sibling}/secret.txt")
        assert read.returncode != 0
        assert "sibling-secret" not in read.stdout

        write = exec_inside(name, f"echo changed > {sibling}/secret.txt")
        assert write.returncode != 0
        create_write = exec_inside(name, f"echo new > {sibling}/new.txt")
        assert create_write.returncode != 0

        assert secret.read_text(encoding="utf-8") == "sibling-secret\n"
        assert not (sibling / "new.txt").exists()
        assert held.is_dir()
        record(
            "test_tmpfs_over_sibling_hides_it",
            {
                **durations,
                "total_s": time.perf_counter() - started,
                "shared_exists": shared.is_dir(),
            },
        )
    finally:
        remove_container(name)


def test_link_into_shared_works_beside_hidden_siblings(tmp_path: Path) -> None:
    """Hard links between the held wrapper and ``.shared`` work while siblings are hidden."""
    docker_ok("pull", BUSYBOX, timeout=900.0)
    layout_root, shared, held, sibling = make_layout(tmp_path / "layout")
    sibling_file = sibling / "sibling.txt"
    _ = sibling_file.write_text("not reachable\n", encoding="utf-8")
    held_file = held / "f"
    _ = held_file.write_text("from held\n", encoding="utf-8")
    shared_file = shared / "g"
    _ = shared_file.write_text("from shared\n", encoding="utf-8")
    name = container_name("linking")
    try:
        create_container(name, layout_root, [sibling])
        docker_ok("start", name, timeout=120.0)

        exec_ok(name, "ln", str(held_file), str(shared / "f2"))
        exec_ok(name, "ln", str(shared_file), str(held / "g2"))

        for link, source in (
            (shared / "f2", held_file),
            (held / "g2", shared_file),
        ):
            link_stat = link.stat()
            source_stat = source.stat()
            assert link_stat.st_ino == source_stat.st_ino
            assert link_stat.st_dev == source_stat.st_dev
        record(
            "test_link_into_shared_works_beside_hidden_siblings",
            {"passed": True},
        )
    finally:
        remove_container(name)


def test_many_hidden_siblings(tmp_path: Path) -> None:
    """Creating and starting a container hiding 2000 siblings finishes and records both durations."""
    docker_ok("pull", BUSYBOX, timeout=900.0)
    layout_root = tmp_path / "layout"
    product = layout_root / "finecode"
    held = product / "main"
    _ = held.mkdir(parents=True, exist_ok=True)
    _ = (layout_root / ".shared").mkdir(parents=True, exist_ok=True)
    hidden = [product / f"sibling-{index:04d}" for index in range(2000)]
    for directory in hidden:
        _ = directory.mkdir(parents=True, exist_ok=True)
    _ = (hidden[0] / "secret.txt").write_text("hidden\n", encoding="utf-8")

    name = container_name("many")
    try:
        create_started = time.perf_counter()
        create_container(name, layout_root, hidden)
        create_s = time.perf_counter() - create_started
        start_started = time.perf_counter()
        docker_ok("start", name, timeout=600.0)
        start_s = time.perf_counter() - start_started

        read = exec_inside(name, f"cat {hidden[0]}/secret.txt")
        assert read.returncode != 0
        record(
            "test_many_hidden_siblings",
            {"create_s": create_s, "start_s": start_s, "count": len(hidden)},
        )
    finally:
        remove_container(name)


def copy_tracked_repository(destination: Path) -> None:
    listing = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO_ROOT,
        capture_output=True,
        timeout=120.0,
        check=True,
    )
    for raw in listing.stdout.split(b"\0"):
        if not raw:
            continue
        relative = Path(raw.decode("utf-8"))
        source = REPO_ROOT / relative
        if not source.is_file() or source.is_symlink():
            continue
        target = destination / relative
        _ = target.parent.mkdir(parents=True, exist_ok=True)
        _ = shutil.copy2(source, target)


def test_finecode_prepare_duration(tmp_path: Path) -> None:
    """FineCode's prepare scripts run in the product image and their duration is recorded."""
    docker_ok("pull", PYTHON_IMAGE, timeout=3600.0)
    copy_root = tmp_path / "repository-copy"
    _ = copy_root.mkdir(parents=True, exist_ok=True)
    copy_tracked_repository(copy_root)
    assert not (copy_root / ".git" / "finecode" / "managed-workspace.toml").exists()

    started = time.perf_counter()
    result = docker(
        "run",
        "--rm",
        "--user",
        "vscode",
        "--volume",
        f"{copy_root}:/work:ro",
        "--workdir",
        "/work",
        PYTHON_IMAGE,
        "sh",
        "-c",
        "sh .devcontainer/setup-node.sh && sh .devcontainer/setup-installations.sh",
        timeout=3600.0,
    )
    duration_s = time.perf_counter() - started
    record(
        "test_finecode_prepare_duration",
        {"duration_s": duration_s, "returncode": result.returncode},
    )
    assert result.returncode == 0, (
        f"prepare scripts failed ({result.returncode}): "
        f"{result.stderr.strip()[-2000:]} {result.stdout.strip()[-2000:]}"
    )
