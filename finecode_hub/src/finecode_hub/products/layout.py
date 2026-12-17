"""The layout root: its safety rule and its store paths.

Everything read under the layout root is shown or refused, never acted
on. Ownership of a store path comes from the Hub's own records, never
from under the root.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.paths import HubPaths
from finecode_hub.products.records import check_product_name, read_product_data

StorePathState = Literal["absent", "directory", "other", "symlink"]


@dataclass(frozen=True)
class ExistingStore:
    """One repository's store path with its state and owning product."""

    repository: PurePosixPath
    path: Path
    state: StorePathState
    owned_by_product: str | None


def check_layout_root(paths: HubPaths, text: str, recorded: str | None) -> None:
    """Refuse a layout root the Hub must not act under; create nothing.

    The root is absolute, holds neither the state directory nor lies
    inside it, and no existing component below ``/`` is a symlink. When a
    path is recorded, the text must match it after normalisation.
    """
    if text == "" or not os.path.isabs(text):
        raise HubRefusal(
            ReasonName.LAYOUT_ROOT_UNSAFE,
            f"Layout root is not an absolute path: {text!r}",
            path=text,
            layoutRoot=text,
        )
    state_real = Path(os.path.realpath(paths.state_dir))
    text_real = Path(os.path.realpath(text))
    if text_real == state_real or state_real in text_real.parents:
        raise HubRefusal(
            ReasonName.LAYOUT_ROOT_UNSAFE,
            f"Layout root contains the state directory: {text}",
            path=text,
            layoutRoot=text,
        )
    if text_real in state_real.parents:
        raise HubRefusal(
            ReasonName.LAYOUT_ROOT_UNSAFE,
            f"Layout root lies inside the state directory: {text}",
            path=text,
            layoutRoot=text,
        )
    current = Path(text)
    while current != current.parent:
        if os.path.lexists(current) and stat.S_ISLNK(os.lstat(current).st_mode):
            raise HubRefusal(
                ReasonName.LAYOUT_ROOT_UNSAFE,
                f"Layout root passes through a symlink: {current}",
                path=str(current),
                layoutRoot=text,
            )
        current = current.parent
    if recorded is not None and os.path.normpath(text) != os.path.normpath(recorded):
        raise HubRefusal(
            ReasonName.LAYOUT_ROOT_MISMATCH,
            f"Layout root {text} differs from the recorded path {recorded}",
            layoutRoot=text,
            otherPath=recorded,
        )


def store_path(layout_root: Path, repository: PurePosixPath) -> Path:
    """The store path of one repository: ``.`` is ``..git``."""
    return layout_root / ".shared" / "git" / f"{repository.as_posix()}.git"


def describe_path(path: Path) -> StorePathState:
    """Report a store path as absent, a directory, a symlink, or other."""
    try:
        entry = os.lstat(path)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "other"
    if stat.S_ISLNK(entry.st_mode):
        return "symlink"
    if stat.S_ISDIR(entry.st_mode):
        return "directory"
    return "other"


def _recorded_store_owners(paths: HubPaths) -> dict[str, str]:
    """Map every recorded absolute store path to its owning product.

    Only readable records count; an unreadable record owns nothing.
    """
    owners: dict[str, str] = {}
    try:
        names = os.listdir(paths.products_dir)
    except OSError:
        return owners
    for name in names:
        if not name.endswith(".json"):
            continue
        product = name[: -len(".json")]
        try:
            check_product_name(product)
        except HubRefusal:
            continue
        try:
            record = read_product_data(paths, product)
        except HubRefusal:
            continue
        if record is None:
            continue
        for entry in record.stores:
            if entry.store is not None:
                owners[os.fspath(entry.store)] = record.product
    return owners


def existing_store_state(
    paths: HubPaths,
    layout_root: Path,
    repositories: Sequence[PurePosixPath],
) -> tuple[ExistingStore, ...]:
    """Pair each repository's store path with the product owning it.

    Ownership comes from the Hub's records alone; nothing under the
    layout root is read as a decision.
    """
    owners = _recorded_store_owners(paths)
    found: list[ExistingStore] = []
    for repository in repositories:
        path = store_path(layout_root, repository)
        found.append(
            ExistingStore(
                repository=repository,
                path=path,
                state=describe_path(path),
                owned_by_product=owners.get(os.fspath(path)),
            )
        )
    return tuple(found)
