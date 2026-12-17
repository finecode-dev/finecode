"""Registration and layout proposals: two read-only queries.

A proposal shows what a registration would record; it records nothing.
The Hub's own code fetches into Hub-owned repositories, reads the
definition at the confirmed commit, and removes the throwaway proposal
repository on every exit.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import time
import uuid
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from finecode_jsonrpc import JsonValue

from finecode_hub.api_types import Reported
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.credentials import GitCredential
from finecode_hub.gitsafe.errors import GitSafetyError
from finecode_hub.gitsafe.fs import child_names, read_regular_file
from finecode_hub.gitsafe.limits import Budget
from finecode_hub.gitsafe.runner import (
    GitFailureCause,
    GitRunError,
    HubGit,
    NetworkBounds,
    RemoteRefs,
)
from finecode_hub.gitsafe.urls import RemoteUrl, UrlRefused, parse_remote_url
from finecode_hub.paths import HubPaths
from finecode_hub.products import api as _api
from finecode_hub.products.credential_refs import (
    check_all,
    propose_refs,
    to_git_credentials,
)
from finecode_hub.products.definition import (
    ProductDefinition,
    definition_digest,
    parse_definition,
)
from finecode_hub.products.layout import check_layout_root, existing_store_state
from finecode_hub.products.reader import (
    MAX_DEFINITION_BYTES,
    check_templates_exist,
    read_file_at_commit,
    read_host_file,
)
from finecode_hub.products.records import (
    CredentialRef,
    Source,
    SourceKind,
    read_product_data,
)

PROPOSAL_FETCH_BOUNDS = NetworkBounds(stall_s=120.0, total_s=300.0)
PROPOSAL_STALE_SWEEP_S = 24 * 3600


def query_budget(limit_s: float) -> Budget:
    """A budget that ends when the calling operation is cancelled."""
    task = asyncio.current_task()
    if task is None:
        return Budget(limit_s)
    return Budget(limit_s, cancelled=task.cancelled)


def _fetch_failed(
    repository: str, url: str, cause: GitFailureCause | str, detail: str = ""
) -> HubRefusal:
    name = cause.value if isinstance(cause, GitFailureCause) else cause
    message = f"Fetch failed for {repository} at {url}: {name}"
    if detail:
        message += f" ({detail})"
    return HubRefusal(
        ReasonName.FETCH_FAILED,
        message,
        repository=repository,
        url=url,
        cause=name,
    )


def _resolve_ref(remote: RemoteRefs, ref: str | None, url: str) -> tuple[bytes, str]:
    """Resolve the wanted ref to its name and commit hex."""
    if ref is None:
        head = remote.head_symref
        if head is None or head not in remote.refs:
            raise _fetch_failed(".", url, "ref-not-found", "no default branch")
        return head, bytes(remote.refs[head]).hex()
    for candidate in (f"refs/heads/{ref}".encode(), f"refs/tags/{ref}".encode()):
        if candidate in remote.refs:
            return candidate, bytes(remote.refs[candidate]).hex()
    raise _fetch_failed(".", url, "ref-not-found", f"no branch or tag {ref!r}")


def _primary_url(definition: ProductDefinition) -> RemoteUrl:
    """The primary repository's URL; the parser guarantees exactly one."""
    return next(
        repo.url for repo in definition.repositories if repo.path.as_posix() == "."
    )


async def _ls_remote(
    git: HubGit,
    url: RemoteUrl,
    credentials: Sequence[GitCredential],
    forbidden: Sequence[Path],
    bounds: NetworkBounds,
) -> RemoteRefs:
    try:
        return await git.ls_remote(
            url,
            credentials=credentials,
            forbidden_roots=forbidden,
            bounds=bounds,
        )
    except GitRunError as exc:
        raise _fetch_failed(".", url.text, exc.cause, exc.detail) from exc
    except GitSafetyError as exc:
        raise _fetch_failed(".", url.text, "failed", str(exc)) from exc


async def _fetch(
    git: HubGit,
    repository: PurePosixPath,
    url: RemoteUrl,
    refspec: bytes,
    credentials: Sequence[GitCredential],
    forbidden: Sequence[Path],
    bounds: NetworkBounds,
) -> None:
    try:
        await git.fetch(
            repository,
            url,
            [refspec],
            prune=False,
            credentials=credentials,
            forbidden_roots=forbidden,
            bounds=bounds,
        )
    except GitRunError as exc:
        raise _fetch_failed(".", url.text, exc.cause, exc.detail) from exc
    except GitSafetyError as exc:
        raise _fetch_failed(".", url.text, "failed", str(exc)) from exc


def sweep_proposals(paths: HubPaths) -> None:
    """Remove proposal repositories older than a day; kills leave them."""
    proposals_dir = paths.repositories_dir / "proposals"
    try:
        names = os.listdir(proposals_dir)
    except FileNotFoundError:
        return
    except OSError:
        return
    cutoff = time.time() - PROPOSAL_STALE_SWEEP_S
    for name in names:
        directory = proposals_dir / name
        try:
            if not directory.is_dir():
                continue
            if os.stat(directory).st_mtime > cutoff:
                continue
        except OSError:
            continue
        shutil.rmtree(directory, ignore_errors=True)


def _check_primary_url(definition_url: str, named_url: str) -> None:
    if definition_url != named_url:
        raise HubRefusal(
            ReasonName.DEFINITION_INVALID,
            f"Definition primary url {definition_url!r} "
            f"differs from the named url {named_url!r}",
            key="repositories",
            url=definition_url,
        )


async def propose_registration(
    paths: HubPaths,
    git: HubGit,
    home: Path,
    source: Source,
    layout_root: str,
    credentials: tuple[CredentialRef, ...] = (),
    *,
    fetch_bounds: NetworkBounds = PROPOSAL_FETCH_BOUNDS,
) -> _api.Proposal:
    """Propose a registration from a fetched or host-file definition.

    Records nothing; the throwaway proposal repository is removed on
    every exit, and stale ones from kills are swept first.
    """
    check_layout_root(paths, layout_root, None)
    forbidden = [Path(layout_root)]
    check_all(credentials, forbidden_roots=forbidden)
    git_credentials = to_git_credentials(credentials)
    sweep_proposals(paths)

    if source.kind == SourceKind.HOST_FILE:
        assert source.path is not None
        definition_bytes = await asyncio.to_thread(
            read_host_file, Path(source.path), query_budget(60.0)
        )
        definition = parse_definition(definition_bytes)
        primary_url = _primary_url(definition)
        remote = await _ls_remote(
            git, primary_url, git_credentials, forbidden, fetch_bounds
        )
        _name, commit = _resolve_ref(remote, source.ref, primary_url.text)
        digest = definition_digest(definition_bytes)
    else:
        assert source.url is not None
        try:
            url = parse_remote_url(source.url)
        except UrlRefused as exc:
            raise HubRefusal(
                ReasonName.URL_REFUSED,
                f"Source url is refused: {exc.url} ({exc.detail})",
                url=exc.url,
            ) from exc
        remote = await _ls_remote(git, url, git_credentials, forbidden, fetch_bounds)
        name, commit = _resolve_ref(remote, source.ref, url.text)
        os.makedirs(paths.repositories_dir / "proposals", exist_ok=True)
        repository = PurePosixPath(f"proposals/{uuid.uuid4().hex}.git")
        repo_dir = await git.init_bare(repository)
        try:
            await _fetch(
                git,
                repository,
                url,
                b"+" + name + b":" + name,
                git_credentials,
                forbidden,
                fetch_bounds,
            )
            budget = query_budget(300.0)
            definition_bytes = await asyncio.to_thread(
                read_file_at_commit,
                repo_dir,
                commit,
                "finecode-product.toml",
                max_bytes=MAX_DEFINITION_BYTES,
                budget=budget,
            )
            definition = parse_definition(definition_bytes)
            _check_primary_url(_primary_url(definition).text, url.text)
            await asyncio.to_thread(
                check_templates_exist,
                repo_dir,
                commit,
                definition.templates,
                budget=budget,
            )
            digest = definition_digest(definition_bytes)
        finally:
            shutil.rmtree(repo_dir, ignore_errors=True)

    refs = propose_refs(home, [repo.url for repo in definition.repositories])
    layout_path = Path(layout_root)
    stores = existing_store_state(
        paths, layout_path, [repo.path for repo in definition.repositories]
    )
    layout_exists = await asyncio.to_thread(os.path.lexists, layout_path)
    return _api.Proposal(
        source=source,
        commit=commit,
        definition=definition,
        definition_digest=digest,
        unknown_keys=definition.unknown_keys,
        credentials=refs,
        existing_stores=stores,
        layout_root_exists=layout_exists,
    )


def _read_reported(path: Path, budget: Budget) -> Reported | None:
    """Read a record file as reported data: parsed, refusal text, or absent."""
    try:
        entry = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return None
    if stat.S_ISLNK(entry.st_mode) or not stat.S_ISREG(entry.st_mode):
        return {"reported": True, "value": f"not a regular file: {path}"}
    try:
        data = read_regular_file(
            path, root=path.parent, max_bytes=MAX_DEFINITION_BYTES, budget=budget
        )
    except GitSafetyError as exc:
        return {"reported": True, "value": f"unreadable: {exc}"}
    try:
        value: JsonValue = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return {"reported": True, "value": f"invalid json: {exc}"}
    return {"reported": True, "value": value}


async def propose_layout(
    paths: HubPaths, layout_root: str, product: str
) -> _api.LayoutProposal:
    """Propose registering existing wrappers; register nothing.

    Wrapper directories without a record are candidates; today's
    completeness and ownership records are shown beside them, marked
    reported, and never acted on.
    """
    record = read_product_data(paths, product)
    recorded = os.fspath(record.layout_root) if record is not None else None
    check_layout_root(paths, layout_root, recorded)
    budget = query_budget(60.0)
    root = Path(layout_root)
    wrappers_dir = root / product

    def _list() -> list[str]:
        try:
            entry = os.lstat(wrappers_dir)
        except FileNotFoundError:
            return []
        except OSError:
            return []
        if stat.S_ISLNK(entry.st_mode) or not stat.S_ISDIR(entry.st_mode):
            return []
        try:
            names = child_names(wrappers_dir, root=root, budget=budget)
        except OSError:
            return []
        except GitSafetyError:
            return []
        found: list[str] = []
        for name in names:
            try:
                child = os.lstat(wrappers_dir / name)
            except OSError:
                continue
            if stat.S_ISDIR(child.st_mode) and not stat.S_ISLNK(child.st_mode):
                found.append(name)
        return sorted(found)

    wrappers = await asyncio.to_thread(_list)
    completeness, ownership = await asyncio.gather(
        asyncio.to_thread(
            _read_reported,
            root / ".shared" / "personal" / "finecode" / "completeness.json",
            budget,
        ),
        asyncio.to_thread(
            _read_reported, root / ".shared" / "git" / "ownership.json", budget
        ),
    )
    return _api.LayoutProposal(
        wrappers=tuple(wrappers),
        completeness=completeness,
        ownership=ownership,
    )
