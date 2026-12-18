"""Renaming a clone's hub remote to store without running git on it.

The rename must never lose a ref, reflog or setting, and must leave a
clone under exactly one remote name at every instant, so a kill midway
can always be finished by a rerun.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import finecode_hub as hub_package
from finecode_hub.gitsafe.limits import Budget, Limits
from finecode_hub.gitsafe.remote_rename import (
    OLD_REMOTE,
    STORE_REMOTE,
    RemoteRenameCause,
    RemoteRenameError,
    RenamePhase,
    inspect_clone,
)


def _git(repo: Path, *args: str | bytes) -> bytes:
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


def _git_may_fail(repo: Path, *args: str | bytes) -> tuple[int, bytes]:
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
    return completed.returncode, completed.stdout


def _make_store(tmp_path: Path) -> Path:
    origin = tmp_path / "origin"
    _ = origin.mkdir()
    _ = _git(origin, "init", "-q")
    _ = _git(origin, "config", "user.name", "Test")
    _ = _git(origin, "config", "user.email", "test@example.com")
    _ = _git(origin, "config", "commit.gpgsign", "false")
    _ = _git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
    _ = (origin / "a.txt").write_text("a\n", encoding="utf-8")
    _ = _git(origin, "add", "-A")
    _ = _git(origin, "commit", "-q", "-m", "one")
    bare = tmp_path / "store"
    _ = _git(tmp_path, "clone", "-q", "--bare", str(origin), str(bare))
    return bare


def _make_clone(store: Path, path: Path, remote: bytes = b"hub") -> Path:
    _ = _git(
        path.parent,
        "clone",
        "-q",
        f"--origin={remote.decode()}",
        str(store),
        str(path),
    )
    return path


def _limits() -> Limits:
    return Limits()


def _budget() -> Budget:
    return Budget(120.0)


def _snapshot(git_dir: Path) -> dict[str, bytes]:
    """Every file's bytes under a git dir, symlinks as their target text."""
    found: dict[str, bytes] = {}
    for root, dirs, files in os.walk(git_dir, followlinks=False):
        for name in dirs + files:
            entry = Path(root) / name
            relative = entry.relative_to(git_dir).as_posix()
            if entry.is_symlink():
                found[relative] = b"\x00link:" + os.readlink(entry).encode()
            elif entry.is_file():
                found[relative] = entry.read_bytes()
    return found


def _head_sha(clone: Path) -> bytes:
    return _git(clone, "rev-parse", "refs/remotes/hub/main").strip()


def _git_supports_reftable() -> bool:
    version = _git_may_fail(Path("/"), "--version")[1].decode()
    parts = version.split()
    if len(parts) < 3:
        return False
    numbers = parts[2].split(".")
    try:
        major = int(numbers[0])
        minor = int(numbers[1]) if len(numbers) > 1 else 0
    except ValueError:
        return False
    return (major, minor) >= (2, 45)


def _refused_clone(tmp_path: Path, case: str) -> Path:
    store = _make_store(tmp_path)
    if case == "reftable":
        if not _git_supports_reftable():
            pytest.skip("git < 2.45 has no --ref-format=reftable")
        repo = tmp_path / "reftable"
        _ = repo.mkdir()
        _ = _git(repo, "init", "-q", "--ref-format=reftable")
        _ = _git(repo, "config", "user.name", "Test")
        _ = _git(repo, "config", "user.email", "test@example.com")
        _ = _git(repo, "config", "commit.gpgsign", "false")
        _ = (repo / "a.txt").write_text("a\n", encoding="utf-8")
        _ = _git(repo, "add", "-A")
        _ = _git(repo, "commit", "-q", "-m", "one")
        return repo
    clone = _make_clone(store, tmp_path / "clone")
    git_dir = clone / ".git"
    if case == "worktree-config":
        _ = _git(clone, "config", "extensions.worktreeConfig", "true")
    elif case == "config-include":
        included = tmp_path / "included"
        _ = included.write_text(
            '[remote "hub"]\n\turl = /elsewhere\n', encoding="utf-8"
        )
        with (git_dir / "config").open("ab") as handle:
            _ = handle.write(f"[include]\n\tpath = {included}\n".encode())
    elif case == "store-elsewhere":
        _ = _git(clone, "remote", "add", "store", "/somewhere/else")
    elif case == "dotted":
        with (git_dir / "config").open("ab") as handle:
            _ = handle.write(b"[remote.hub]\n\turl = /elsewhere\n")
    elif case == "foreign-store-refs":
        target = git_dir / "refs" / "remotes" / "store"
        _ = target.mkdir(parents=True, exist_ok=True)
        _ = (target / "x").write_bytes(_head_sha(clone) + b"\n")
    return clone


_REFUSED_CASES = [
    pytest.param("reftable", RemoteRenameCause.REFTABLE, id="reftable"),
    pytest.param(
        "worktree-config",
        RemoteRenameCause.WORKTREE_CONFIG,
        id="worktree-config",
    ),
    pytest.param(
        "config-include", RemoteRenameCause.CONFIG_INCLUDE, id="config-include"
    ),
    pytest.param(
        "store-elsewhere",
        RemoteRenameCause.STORE_REMOTE_ELSEWHERE,
        id="store-elsewhere",
    ),
    pytest.param("dotted", RemoteRenameCause.UNSUPPORTED_LAYOUT, id="dotted"),
    pytest.param(
        "foreign-store-refs",
        RemoteRenameCause.STORE_REFS_EXIST,
        id="foreign-store-refs",
    ),
]


@pytest.mark.parametrize(("case", "cause"), _REFUSED_CASES)
def test_refused_layouts_name_the_cause_and_change_nothing(
    tmp_path: Path, case: str, cause: RemoteRenameCause
) -> None:
    clone = _refused_clone(tmp_path, case)
    before = _snapshot(clone / ".git")
    with pytest.raises(RemoteRenameError) as exc_info:
        _ = inspect_clone(clone, resume=False, limits=_limits(), budget=_budget())
    assert exc_info.value.cause is cause
    assert _snapshot(clone / ".git") == before


def test_refused_git_file_and_refs_symlink_change_nothing(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    separate = tmp_path / "separate-git-dir"
    _ = _git(
        tmp_path,
        "clone",
        "-q",
        "--separate-git-dir",
        str(separate),
        str(store),
        str(tmp_path / "linked"),
    )
    linked = tmp_path / "linked"
    before = _snapshot(separate)
    with pytest.raises(RemoteRenameError) as exc_info:
        _ = inspect_clone(linked, resume=False, limits=_limits(), budget=_budget())
    assert exc_info.value.cause is RemoteRenameCause.UNSUPPORTED_LAYOUT
    assert _snapshot(separate) == before

    clone = _make_clone(store, tmp_path / "clone2")
    git_dir = clone / ".git"
    real_refs = tmp_path / "real-refs"
    _ = os.rename(git_dir / "refs", real_refs)
    os.symlink(real_refs, git_dir / "refs")
    before = _snapshot(git_dir)
    with pytest.raises(RemoteRenameError) as exc_info2:
        _ = inspect_clone(clone, resume=False, limits=_limits(), budget=_budget())
    assert exc_info2.value.cause is RemoteRenameCause.UNSUPPORTED_LAYOUT
    assert _snapshot(git_dir) == before


def test_phase_follows_config_and_resume(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    fresh = _make_clone(store, tmp_path / "fresh")
    found = inspect_clone(fresh, resume=False, limits=_limits(), budget=_budget())
    assert found.phase is RenamePhase.COPY

    origin_only = _make_clone(store, tmp_path / "origin-only", b"origin")
    found = inspect_clone(origin_only, resume=False, limits=_limits(), budget=_budget())
    assert found.phase is RenamePhase.NOTHING

    cleaned = _make_clone(store, tmp_path / "cleaned")
    cleaned_sha = _head_sha(cleaned)
    _ = _git(cleaned, "remote", "rename", "hub", "store")
    leftover = cleaned / ".git" / "refs" / "remotes" / "hub"
    _ = leftover.mkdir(parents=True, exist_ok=True)
    _ = (leftover / "x").write_bytes(cleaned_sha + b"\n")
    found = inspect_clone(cleaned, resume=True, limits=_limits(), budget=_budget())
    assert found.phase is RenamePhase.CLEANUP
    found = inspect_clone(cleaned, resume=False, limits=_limits(), budget=_budget())
    assert found.phase is RenamePhase.NOTHING

    foreign = _make_clone(store, tmp_path / "foreign")
    sha = _head_sha(foreign)
    store_refs = foreign / ".git" / "refs" / "remotes" / "store"
    _ = store_refs.mkdir(parents=True, exist_ok=True)
    _ = (store_refs / "x").write_bytes(sha + b"\n")
    with pytest.raises(RemoteRenameError) as exc_info:
        _ = inspect_clone(foreign, resume=False, limits=_limits(), budget=_budget())
    assert exc_info.value.cause is RemoteRenameCause.STORE_REFS_EXIST
    found = inspect_clone(foreign, resume=True, limits=_limits(), budget=_budget())
    assert found.phase is RenamePhase.COPY


def test_remote_names_are_the_planned_bytes() -> None:
    assert OLD_REMOTE == b"hub"
    assert STORE_REMOTE == b"store"


def _forbid_hub_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """No Hub process runner may run during a rename step."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("hub process runner called during rename")

    from finecode_hub import process as hub_process  # noqa: PLC0415
    from finecode_hub.gitsafe import runner  # noqa: PLC0415

    monkeypatch.setattr(hub_process, "run_bounded", refuse)
    monkeypatch.setattr(runner.HubGit, "_spawn", refuse)
    monkeypatch.setattr(runner.HubGit, "_run_bounded", refuse)


def test_copy_writes_every_hub_ref_symref_and_reflog_under_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    clone = _make_clone(store, tmp_path / "clone")
    git_dir = clone / ".git"
    hub_reflogs = {
        path.relative_to(
            git_dir / "logs" / "refs" / "remotes" / "hub"
        ): path.read_bytes()
        for path in _files_under(git_dir / "logs" / "refs" / "remotes" / "hub")
    }
    assert hub_reflogs, "clone fixture must carry a hub reflog"
    # Captured before the steps: the finished rename deletes the hub
    # refs, so only the pre-run listing can be compared with store.
    hub_refs = _git(
        clone, "for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes/hub"
    )
    found = inspect_clone(clone, resume=False, limits=_limits(), budget=_budget())
    _forbid_hub_git(monkeypatch)
    for _ in found.steps():
        pass
    store_refs = _git(
        clone, "for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes/store"
    )
    expected = hub_refs.replace(b"refs/remotes/hub", b"refs/remotes/store")
    assert store_refs == expected
    target = _git(clone, "symbolic-ref", "refs/remotes/store/HEAD").strip()
    assert target == b"refs/remotes/store/main"
    for relative, data in hub_reflogs.items():
        copied = git_dir / "logs" / "refs" / "remotes" / "store" / relative
        assert copied.read_bytes() == data
    # The finished rename has switched the config (Task 4b.3b); the copy
    # itself rewrote no config line before that switch.
    assert b'[remote "store"]' in (git_dir / "config").read_bytes()
    assert b'[remote "hub"]' not in (git_dir / "config").read_bytes()


def _files_under(directory: Path) -> list[Path]:
    return sorted(p for p in directory.rglob("*") if p.is_file())


def test_copy_moves_non_utf8_ref_names_as_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    clone = _make_clone(store, tmp_path / "clone")
    git_dir = clone / ".git"
    sha = _head_sha(clone)
    hub_dir = os.fsencode(git_dir / "refs" / "remotes" / "hub")
    _ = os.write(
        os.open(os.path.join(hub_dir, b"b\xffx"), os.O_CREAT | os.O_WRONLY),
        sha + b"\n",
    )
    found = inspect_clone(clone, resume=False, limits=_limits(), budget=_budget())
    _forbid_hub_git(monkeypatch)
    for _ in found.steps():
        pass
    copied = os.path.join(
        os.fsencode(git_dir / "refs" / "remotes" / "store"), b"b\xffx"
    )
    with open(copied, "rb") as handle:
        assert handle.read() == sha + b"\n"


def _run_steps(found: object) -> None:
    for _ in found.steps():  # type: ignore[attr-defined]
        pass


def test_switch_renames_the_remote_and_rewrites_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    clone = _make_clone(store, tmp_path / "clone")
    _ = _git(clone, "config", "branch.main.remote", "hub")
    _ = _git(clone, "config", "branch.main.pushRemote", "hub")
    _ = _git(clone, "config", "remote.pushDefault", "hub")
    found = inspect_clone(clone, resume=False, limits=_limits(), budget=_budget())
    _forbid_hub_git(monkeypatch)
    _run_steps(found)
    assert _git(clone, "config", "--get", "remote.store.url")
    assert (
        _git(clone, "config", "--get", "remote.store.fetch").strip()
        == b"+refs/heads/*:refs/remotes/store/*"
    )
    assert _git(clone, "config", "--get", "branch.main.remote").strip() == b"store"
    assert _git(clone, "config", "--get", "branch.main.pushRemote").strip() == b"store"
    assert _git(clone, "config", "--get", "remote.pushDefault").strip() == b"store"
    code, _out = _git_may_fail(clone, "config", "--get", "remote.hub.url")
    assert code != 0


def test_multi_valued_merge_base_and_untouched_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    clone = _make_clone(store, tmp_path / "clone")
    _ = _git(clone, "config", "--add", "branch.main.vscode-merge-base", "origin/main")
    _ = _git(clone, "config", "--add", "branch.main.vscode-merge-base", "hub/main")
    _ = _git(clone, "config", "branch.x.description", "hub")
    config_path = clone / ".git" / "config"
    with config_path.open("ab") as handle:
        _ = handle.write(b"# a comment line\n")
    before = config_path.read_bytes()
    found = inspect_clone(clone, resume=False, limits=_limits(), budget=_budget())
    _forbid_hub_git(monkeypatch)
    _run_steps(found)
    values = _git(clone, "config", "--get-all", "branch.main.vscode-merge-base")
    assert values.splitlines() == [b"origin/main", b"store/main"]
    assert _git(clone, "config", "--get", "branch.x.description").strip() == b"store"
    after = config_path.read_bytes()
    assert b"# a comment line\n" in after
    before_lines = before.splitlines(keepends=True)
    after_lines = after.splitlines(keepends=True)
    assert len(after_lines) == len(before_lines)

    def untouched(lines: list[bytes]) -> list[bytes]:
        kept: list[bytes] = []
        for line in lines:
            if line.startswith(b'[remote "'):
                continue
            if b"=" in line:
                value = line.split(b"=", 1)[1].strip()
                if (
                    value in (b"hub", b"store")
                    or value.startswith((b"hub/", b"store/"))
                    or b"refs/remotes/hub" in value
                    or b"refs/remotes/store" in value
                ):
                    continue
            kept.append(line)
        return kept

    assert untouched(after_lines) == untouched(before_lines)


def test_same_url_store_remote_is_merged_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    clone = _make_clone(store, tmp_path / "clone")
    hub_url = _git(clone, "config", "--get", "remote.hub.url").strip().decode()
    _ = _git(clone, "remote", "add", "store", hub_url)
    found = inspect_clone(clone, resume=False, limits=_limits(), budget=_budget())
    _forbid_hub_git(monkeypatch)
    _run_steps(found)
    urls = _git(clone, "config", "--get-all", "remote.store.url").splitlines()
    assert len(urls) == 1
    fetches = _git(clone, "config", "--get-all", "remote.store.fetch").splitlines()
    assert len(fetches) == len(set(fetches))
    code, _out = _git_may_fail(clone, "config", "--get", "remote.hub.url")
    assert code != 0


def test_held_config_lock_fails_named_and_config_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    clone = _make_clone(store, tmp_path / "clone")
    git_dir = clone / ".git"
    config_before = (git_dir / "config").read_bytes()
    lock = git_dir / "config.lock"
    _ = lock.write_bytes(b"held\n")
    found = inspect_clone(clone, resume=False, limits=_limits(), budget=_budget())
    _forbid_hub_git(monkeypatch)
    with pytest.raises(RemoteRenameError) as exc_info:
        _run_steps(found)
    assert exc_info.value.cause is RemoteRenameCause.LOCKED
    assert exc_info.value.path == lock
    assert (git_dir / "config").read_bytes() == config_before
    assert (git_dir / "refs" / "remotes" / "store" / "main").exists()


def test_migration_leaves_no_hub_and_git_fetch_store_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    clone = _make_clone(store, tmp_path / "clone")
    git_dir = clone / ".git"
    found = inspect_clone(clone, resume=False, limits=_limits(), budget=_budget())
    _forbid_hub_git(monkeypatch)
    _run_steps(found)
    assert not (git_dir / "refs" / "remotes" / "hub").exists()
    assert not (git_dir / "logs" / "refs" / "remotes" / "hub").exists()
    packed = (
        (git_dir / "packed-refs").read_bytes()
        if (git_dir / "packed-refs").exists()
        else b""
    )
    assert b"refs/remotes/hub" not in packed
    code, _out = _git_may_fail(clone, "fetch", "hub")
    assert code != 0
    origin = tmp_path / "origin"
    _ = (origin / "a.txt").write_text("b\n", encoding="utf-8")
    _ = _git(origin, "add", "-A")
    _ = _git(origin, "commit", "-q", "-m", "two")
    _ = _git(origin, "push", "-q", str(store), "main")
    _ = _git(clone, "fetch", "-q", "store")
    assert (
        _git(clone, "rev-parse", "refs/remotes/store/main").strip()
        == _git(origin, "rev-parse", "HEAD").strip()
    )


def test_held_packed_refs_lock_fails_named_and_rerun_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    clone = _make_clone(store, tmp_path / "clone")
    _ = _git(clone, "pack-refs", "--all")
    git_dir = clone / ".git"
    lock = git_dir / "packed-refs.lock"
    _ = lock.write_bytes(b"held\n")
    found = inspect_clone(clone, resume=False, limits=_limits(), budget=_budget())
    _forbid_hub_git(monkeypatch)
    with pytest.raises(RemoteRenameError) as exc_info:
        _run_steps(found)
    assert exc_info.value.cause is RemoteRenameCause.LOCKED
    assert exc_info.value.path == lock
    assert _git(clone, "config", "--get", "remote.store.url")
    store_refs = _git(
        clone, "for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes/store"
    )
    assert b"refs/remotes/store/main" in store_refs
    _ = lock.unlink()
    again = inspect_clone(clone, resume=True, limits=_limits(), budget=_budget())
    assert again.phase is RenamePhase.CLEANUP
    _run_steps(again)
    assert not (git_dir / "refs" / "remotes" / "hub").exists()
    packed = (git_dir / "packed-refs").read_bytes()
    assert b"refs/remotes/hub" not in packed


def test_changed_hub_reflog_stops_cleanup_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    clone = _make_clone(store, tmp_path / "clone")
    git_dir = clone / ".git"
    # A fresh clone packs hub/main and has no reflog for it; make the
    # loose ref and reflog whose bytes the test then appends to.
    _ = (git_dir / "refs" / "remotes" / "hub" / "main").write_bytes(
        _head_sha(clone) + b"\n"
    )
    hub_main_log = git_dir / "logs" / "refs" / "remotes" / "hub" / "main"
    _ = hub_main_log.parent.mkdir(parents=True, exist_ok=True)
    _ = hub_main_log.write_bytes(b"reflog line\n")
    found = inspect_clone(clone, resume=False, limits=_limits(), budget=_budget())
    _forbid_hub_git(monkeypatch)
    config_path = git_dir / "config"
    for _ in found.steps():
        if b'[remote "store"]' in config_path.read_bytes():
            break
    hub_reflog = git_dir / "logs" / "refs" / "remotes" / "hub" / "main"
    with hub_reflog.open("ab") as handle:
        _ = handle.write(b"appended line\n")
    again = inspect_clone(clone, resume=True, limits=_limits(), budget=_budget())
    with pytest.raises(RemoteRenameError) as exc_info:
        _run_steps(again)
    assert exc_info.value.cause is RemoteRenameCause.HUB_REF_CHANGED
    assert exc_info.value.path is not None
    assert exc_info.value.path.as_posix().endswith("refs/remotes/hub/main")
    assert (git_dir / "refs" / "remotes" / "hub" / "main").exists()
    assert hub_reflog.read_bytes().endswith(b"appended line\n")


def _kill_child_script() -> str:
    return (
        "import os, signal, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "limit = int(sys.argv[3])\n"
        "count = [0]\n"
        "def make(name):\n"
        "    real = getattr(os, name)\n"
        "    def wrapper(*a, **k):\n"
        "        count[0] += 1\n"
        "        if count[0] == limit:\n"
        "            os.kill(os.getpid(), signal.SIGKILL)\n"
        "        return real(*a, **k)\n"
        "    return wrapper\n"
        "for _name in ('replace', 'rename', 'unlink', 'rmdir'):\n"
        "    setattr(os, _name, make(_name))\n"
        "from pathlib import Path\n"
        "from finecode_hub.gitsafe.limits import Budget, Limits\n"
        "from finecode_hub.gitsafe.remote_rename import inspect_clone\n"
        "found = inspect_clone(Path(sys.argv[2]), resume=False, limits=Limits(), budget=Budget(120.0))\n"
        "for _ in found.steps():\n"
        "    pass\n"
    )


def _finish_rerun(clone: Path) -> None:
    for _attempt in range(50):
        try:
            found = inspect_clone(
                clone, resume=True, limits=_limits(), budget=_budget()
            )
            for _step in found.steps():
                pass
            return
        except RemoteRenameError as exc:
            if exc.cause is RemoteRenameCause.LOCKED and exc.path is not None:
                _ = exc.path.unlink(missing_ok=True)
                continue
            raise
    raise AssertionError("rerun did not finish")


def test_kill_at_every_write_leaves_one_remote_and_rerun_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    template = _make_clone(store, tmp_path / "template")
    sha = _head_sha(template)
    _ = _git(template, "update-ref", "refs/remotes/hub/topic", sha)
    _ = _git(template, "update-ref", "refs/remotes/hub/feature/x", sha)
    _ = _git(template, "pack-refs", "--all")
    _ = _git(template, "update-ref", "refs/remotes/hub/loose", sha)
    git_template = template / ".git"
    original_refs = _git(
        template,
        "for-each-ref",
        "--format=%(refname) %(objectname) %(symref)",
        "refs/remotes/hub",
    )
    template_reflogs = {
        path.relative_to(
            git_template / "logs" / "refs" / "remotes" / "hub"
        ).as_posix(): path.read_bytes()
        for path in _files_under(git_template / "logs" / "refs" / "remotes" / "hub")
    }
    src_root = str(Path(hub_package.__file__).resolve().parents[1])
    script = _kill_child_script()
    kills = 0
    for number in range(1, 500):
        work = tmp_path / f"work{number}"
        _ = work.mkdir()
        clone = work / "clone"
        _ = shutil.copytree(template, clone)
        completed = subprocess.run(
            [sys.executable, "-c", script, src_root, str(clone), str(number)],
            capture_output=True,
            timeout=120,
            check=False,
        )
        if completed.returncode == 0:
            break
        kills += 1
        config = (clone / ".git" / "config").read_bytes()
        has_hub = b'[remote "hub"]' in config
        has_store = b'[remote "store"]' in config
        assert has_hub != has_store, (number, completed.stderr.decode())
        if has_hub:
            now = _git(
                clone,
                "for-each-ref",
                "--format=%(refname) %(objectname) %(symref)",
                "refs/remotes/hub",
            )
            assert now == original_refs, number
            for relative, data in template_reflogs.items():
                current = (
                    clone / ".git" / "logs" / "refs" / "remotes" / "hub" / relative
                )
                assert current.read_bytes() == data, number
        else:
            now = _git(
                clone,
                "for-each-ref",
                "--format=%(refname) %(objectname) %(symref)",
                "refs/remotes/store",
            )
            assert now == original_refs.replace(
                b"refs/remotes/hub", b"refs/remotes/store"
            ), number
            for relative, data in template_reflogs.items():
                current = (
                    clone / ".git" / "logs" / "refs" / "remotes" / "store" / relative
                )
                assert current.read_bytes() == data, number
        _finish_rerun(clone)
        assert _git(clone, "for-each-ref", "refs/remotes/hub") == b"", number
        assert not (clone / ".git" / "logs" / "refs" / "remotes" / "hub").exists()
        reference = work / "reference"
        _ = shutil.copytree(template, reference)
        _forbid_hub_git(monkeypatch)
        _run_steps(
            inspect_clone(reference, resume=False, limits=_limits(), budget=_budget())
        )
        for probe in ("for-each-ref",):
            assert _git(
                clone, probe, "--format=%(refname) %(objectname) %(symref)"
            ) == _git(reference, probe, "--format=%(refname) %(objectname) %(symref)")
        assert _git(clone, "config", "--list") == _git(reference, "config", "--list")
        cloned_logs = {
            path.relative_to(
                clone / ".git" / "logs" / "refs"
            ).as_posix(): path.read_bytes()
            for path in _files_under(clone / ".git" / "logs" / "refs")
        }
        reference_logs = {
            path.relative_to(
                reference / ".git" / "logs" / "refs"
            ).as_posix(): path.read_bytes()
            for path in _files_under(reference / ".git" / "logs" / "refs")
        }
        assert cloned_logs == reference_logs
    else:
        raise AssertionError("kill loop never reached a completed run")
    assert kills >= 1


def test_held_ref_lock_fails_named_and_leaves_that_ref_unwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    clone = _make_clone(store, tmp_path / "clone")
    git_dir = clone / ".git"
    lock = git_dir / "refs" / "remotes" / "store" / "main.lock"
    _ = lock.parent.mkdir(parents=True, exist_ok=True)
    _ = lock.write_bytes(b"held\n")
    found = inspect_clone(clone, resume=True, limits=_limits(), budget=_budget())
    _forbid_hub_git(monkeypatch)
    with pytest.raises(RemoteRenameError) as exc_info:
        for _ in found.steps():
            pass
    assert exc_info.value.cause is RemoteRenameCause.LOCKED
    assert exc_info.value.path == lock
    assert not (git_dir / "refs" / "remotes" / "store" / "main").exists()
    assert lock.read_bytes() == b"held\n"
