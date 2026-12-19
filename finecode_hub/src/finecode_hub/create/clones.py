"""A new workspace clone's git directory, written by the Hub's own code."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from finecode_hub.create.confine import (
    ConfinedTree,
    CreateWriteFailed,
    WriteFailureCause,
)
from finecode_hub.gitsafe.errors import GitSafetyError, ReadRefusalCause
from finecode_hub.gitsafe.limits import Budget, Limits
from finecode_hub.gitsafe.objects import ObjectId
from finecode_hub.gitsafe.refs import read_refs
from finecode_hub.gitsafe.repository import PathMapping, open_bare


@dataclass(frozen=True)
class CloneWritten:
    path: PurePosixPath
    store: Path
    branch: bytes
    head: ObjectId


def inside_path(path: Path, view: PathMapping) -> PurePosixPath:
    """The inside (container) spelling of a host path under the mapping."""
    try:
        relative = path.relative_to(view.host)
    except ValueError:
        relative = Path(os.path.relpath(path, view.host))
    return view.inside.joinpath(*relative.parts)


def _quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _config(*, url: str, workspace: str) -> bytes:
    lines = [
        "[core]",
        "\trepositoryformatversion = 0",
        "\tfilemode = true",
        "\tbare = false",
        "\tlogallrefupdates = true",
        '[remote "store"]',
        f"\turl = {_quote(url)}",
        "\tfetch = +refs/heads/*:refs/remotes/store/*",
        f'[branch "{_quote(workspace)}"]',
        "\tremote = store",
        f"\tmerge = refs/heads/{_quote(workspace)}",
        "",
    ]
    return "\n".join(lines).encode("utf-8")


def write_clone(
    tree: ConfinedTree,
    *,
    path: PurePosixPath,
    store: Path,
    view: PathMapping,
    workspace: str,
    primary: bool,
    limits: Limits,
    budget: Budget,
) -> CloneWritten:
    """Write one clone's git directory through ``tree``; read the store only.

    The local branch is named after the workspace and points at the
    commit the store's ``HEAD`` resolves to. Nothing is written in the
    store.
    """
    budget.check()
    try:
        with open_bare(store, limits=limits, budget=budget) as bare:
            refs = read_refs(bare)
    except GitSafetyError as exc:
        if exc.cause is ReadRefusalCause.CANCELLED or (
            exc.cause is ReadRefusalCause.LIMIT_EXCEEDED
            and exc.detail == "budget exhausted"
        ):
            raise
        raise CreateWriteFailed(
            exc.path if exc.path is not None else store,
            WriteFailureCause.STORE_UNREADABLE,
            exc.detail or str(exc),
        ) from exc
    head = refs.head
    if head is None:
        raise CreateWriteFailed(
            store, WriteFailureCause.STORE_EMPTY, "store HEAD resolves to no commit"
        )
    heads = {
        name[len(b"refs/heads/") :]: oid
        for name, oid in refs.refs.items()
        if name.startswith(b"refs/heads/")
    }
    tags = {
        name[len(b"refs/tags/") :]: oid
        for name, oid in refs.refs.items()
        if name.startswith(b"refs/tags/")
    }
    default: bytes | None = None
    if refs.head_symref is not None and refs.head_symref.startswith(b"refs/heads/"):
        candidate = refs.head_symref[len(b"refs/heads/") :]
        if candidate in heads:
            default = candidate

    worktree = (
        PurePosixPath("source") if str(path) == "." else PurePosixPath("source") / path
    )
    git_dir = worktree / ".git"
    for directory in (
        git_dir / "objects" / "info",
        git_dir / "objects" / "pack",
        git_dir / "refs" / "heads",
        git_dir / "refs" / "tags",
        git_dir / "info",
    ):
        tree.make_dir(directory)
    objects_dir = tree.root.joinpath(*worktree.parts) / ".git" / "objects"
    alternates = os.path.relpath(store / "objects", objects_dir)
    tree.write_file(
        git_dir / "objects" / "info" / "alternates", f"{alternates}\n".encode()
    )
    tree.write_file(git_dir / "HEAD", f"ref: refs/heads/{workspace}\n".encode())
    tree.write_file(
        git_dir / "refs" / "heads" / workspace, f"{bytes(head).hex()}\n".encode()
    )
    for branch in sorted(heads):
        budget.check()
        relative = git_dir / PurePosixPath(os.fsdecode(b"refs/remotes/store/" + branch))
        tree.make_dir(relative.parent)
        tree.write_file(relative, f"{bytes(heads[branch]).hex()}\n".encode())
    if default is not None:
        tree.write_file(
            git_dir / PurePosixPath("refs/remotes/store/HEAD"),
            b"ref: refs/remotes/store/" + default + b"\n",
        )
    for tag in sorted(tags):
        budget.check()
        relative = git_dir / PurePosixPath(os.fsdecode(b"refs/tags/" + tag))
        tree.make_dir(relative.parent)
        tree.write_file(relative, f"{bytes(tags[tag]).hex()}\n".encode())
    tree.write_file(git_dir / "info" / "exclude", b"issues\n" if primary else b"")
    tree.write_file(
        git_dir / "config",
        _config(url=inside_path(store, view).as_posix(), workspace=workspace),
    )
    return CloneWritten(
        path=path, store=store, branch=os.fsencode(workspace), head=head
    )
