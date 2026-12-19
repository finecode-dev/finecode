"""The registration pipeline: fetch, stage, place, record."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from finecode_hub.boundaries import targets
from finecode_hub.create.roots import ProtectedPaths
from finecode_hub.create.supply import supply_layer
from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.gitsafe.credentials import GitCredential
from finecode_hub.gitsafe.errors import GitSafetyError
from finecode_hub.gitsafe.limits import Budget, Limits
from finecode_hub.gitsafe.objects import ObjectId, parse_tag
from finecode_hub.gitsafe.refs import read_refs
from finecode_hub.gitsafe.repository import open_bare
from finecode_hub.gitsafe.runner import (
    GitFailureCause,
    GitRunError,
    HubGit,
    NetworkBounds,
)
from finecode_hub.gitsafe.urls import RemoteUrl, UrlRefused, parse_remote_url
from finecode_hub.gitsafe.writer import StoreWriter
from finecode_hub.paths import HubPaths, ensure_state_dir
from finecode_hub.products import staging as staging_mod
from finecode_hub.products.api import (
    ConfirmedRegistration,
    RegistrationResultJson,
    StoreResultJson,
    registration_result_to_json,
)
from finecode_hub.products.credential_refs import check_all, to_git_credentials
from finecode_hub.products.definition import (
    ProductDefinition,
    RepositoryDef,
    definition_digest,
    parse_definition,
)
from finecode_hub.products.layout import (
    check_layout_root,
    existing_store_state,
    store_path,
)
from finecode_hub.products.proposals import query_budget, sweep_proposals
from finecode_hub.products.reader import (
    check_template_dirs,
    read_file_at_commit,
    read_host_file,
)
from finecode_hub.products.records import (
    ProductData,
    StoreRecord,
    StoreStatus,
    check_product_name,
    install_wire,
    read_product_data,
    write_product_data,
)
from finecode_hub.products.staging import (
    StagedPath,
    StagedPathRole,
    StagedPathState,
    StagedSpec,
    StagingList,
)
from finecode_hub.records import (
    ProductEntry,
    StateLock,
    read_registry,
    update_registry,
)

REGISTRATION_FETCH_BOUNDS = NetworkBounds(stall_s=120.0, total_s=900.0)
_FETCH_REFSPECS = (b"+refs/heads/*:refs/heads/*", b"+refs/tags/*:refs/tags/*")


def is_missing_cause(cause: GitFailureCause) -> bool:
    """Whether a fetch failure marks an optional repository missing.

    Only a denied, missing, or credential-demanding remote does; every
    other failure fails the registration (D16.optional).
    """
    return cause in (
        GitFailureCause.ACCESS_REFUSED,
        GitFailureCause.NOT_FOUND,
        GitFailureCause.CREDENTIAL_NOT_RECORDED,
    )


@dataclass(frozen=True)
class FetchedRepository:
    """One repository's fetch outcome: fetched, or missing with git's reason."""

    definition: RepositoryDef
    key: str
    path: PurePosixPath
    missing_reason: str | None
    tips: dict[bytes, ObjectId]


@dataclass(frozen=True)
class FetchedProduct:
    """The confirmed definition with every repository fetched or missing."""

    definition: ProductDefinition
    repositories: tuple[FetchedRepository, ...]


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


def _stale(url: str, commit: str, cause: str) -> HubRefusal:
    return HubRefusal(
        ReasonName.PROPOSAL_STALE,
        f"Proposal is stale for {url} at {commit}: {cause}",
        url=url,
        cause=cause,
    )


def _repo_key(path: PurePosixPath) -> str:
    if path.as_posix() == ".":
        return "primary"
    return path.as_posix().replace("/", "__")


def _has_commit(repo_dir: Path, commit: str, budget: Budget) -> bool:
    with open_bare(repo_dir, limits=Limits(), budget=budget) as repository:
        found = repository.objects.kind(ObjectId(bytes.fromhex(commit)))
    return found is not None


def _tip_commit(repo_dir: Path, name: bytes, budget: Budget) -> str | None:
    """The current tip of a resolved ref name as hex, peeling tags."""
    with open_bare(repo_dir, limits=Limits(), budget=budget) as repository:
        refs = read_refs(repository)
        if name not in refs.refs:
            return None
        current = refs.refs[name]
        for _ in range(16):
            kind = repository.objects.kind(current)
            if kind is None:
                return None
            if kind.value == "commit":
                return bytes(current).hex()
            if kind.value != "tag":
                return None
            current = parse_tag(repository.objects.read(current).data).oid
        return None


def _read_tips(repo_dir: Path, budget: Budget) -> dict[bytes, ObjectId]:
    with open_bare(repo_dir, limits=Limits(), budget=budget) as repository:
        found = dict(read_refs(repository).refs)
    return found


async def _fetch_into(
    git: HubGit,
    path: PurePosixPath,
    url: RemoteUrl,
    credentials: Sequence[GitCredential],
    forbidden: list[Path],
    fetch_bounds: NetworkBounds,
) -> Path:
    repo_dir = await git.init_bare(path)
    try:
        await git.fetch(
            path,
            url,
            list(_FETCH_REFSPECS),
            prune=True,
            credentials=credentials,
            forbidden_roots=forbidden,
            bounds=fetch_bounds,
        )
    except GitRunError:
        raise
    except GitSafetyError as exc:
        raise GitRunError(GitFailureCause.FAILED, url, str(exc)) from exc
    return repo_dir


async def fetch_product(
    paths: HubPaths,
    git: HubGit,
    product: str,
    confirmed: ConfirmedRegistration,
    *,
    fetch_bounds: NetworkBounds = REGISTRATION_FETCH_BOUNDS,
) -> FetchedProduct:
    """Fetch every repository of the confirmed definition, primary first.

    An optional repository the remote denies, reports missing or demands
    an unrecorded credential for is recorded missing with git's reason;
    every other failure fails the registration. The primary fetch must
    succeed; a confirmed commit or definition the remote no longer has
    is ``proposal-stale``. Templates are checked at the confirmed commit.
    """
    check_all(confirmed.credentials, forbidden_roots=[Path(confirmed.layout_root)])
    git_credentials = to_git_credentials(confirmed.credentials)
    forbidden = [Path(confirmed.layout_root)]
    budget = query_budget(900.0)
    sweep_proposals(paths)
    tip_name: bytes | None = None

    if confirmed.source.url is not None:
        try:
            named_url = parse_remote_url(confirmed.source.url)
        except UrlRefused as exc:
            raise HubRefusal(
                ReasonName.URL_REFUSED,
                f"Source url is refused: {exc.url} ({exc.detail})",
                url=exc.url,
            ) from exc
        definition_bytes: bytes | None = None
    else:
        assert confirmed.source.path is not None
        definition_bytes = await asyncio.to_thread(
            read_host_file, Path(confirmed.source.path), query_budget(60.0)
        )
        if definition_digest(definition_bytes) != confirmed.definition_digest:
            raise _stale("", confirmed.commit, "definition-changed")
        host_definition = parse_definition(definition_bytes)
        named_url = next(
            repo.url
            for repo in host_definition.repositories
            if repo.path.as_posix() == "."
        )

    primary_path = PurePosixPath(f"{product}/primary.git")
    if definition_bytes is None:
        try:
            remote = await git.ls_remote(
                named_url,
                credentials=git_credentials,
                forbidden_roots=forbidden,
                bounds=fetch_bounds,
            )
        except GitRunError as exc:
            raise _fetch_failed(".", named_url.text, exc.cause, exc.detail) from exc
        except GitSafetyError as exc:
            raise _fetch_failed(".", named_url.text, "failed", str(exc)) from exc
        tip_name = None
        if confirmed.source.ref is None:
            if remote.head_symref is not None and remote.head_symref in remote.refs:
                tip_name = remote.head_symref
        else:
            for candidate in (
                f"refs/heads/{confirmed.source.ref}".encode(),
                f"refs/tags/{confirmed.source.ref}".encode(),
            ):
                if candidate in remote.refs:
                    tip_name = candidate
                    break
        if tip_name is None:
            raise _stale(named_url.text, confirmed.commit, "ref-not-found")
    try:
        primary_dir = await _fetch_into(
            git, primary_path, named_url, git_credentials, forbidden, fetch_bounds
        )
    except GitRunError as exc:
        raise _fetch_failed(".", named_url.text, exc.cause, exc.detail) from exc
    if not await asyncio.to_thread(_has_commit, primary_dir, confirmed.commit, budget):
        raise _stale(named_url.text, confirmed.commit, "commit-not-found")
    if definition_bytes is None:
        try:
            definition_bytes = await asyncio.to_thread(
                read_file_at_commit,
                primary_dir,
                confirmed.commit,
                "finecode-product.toml",
                max_bytes=1024 * 1024,
                budget=budget,
            )
        except HubRefusal as exc:
            raise _stale(named_url.text, confirmed.commit, "commit-not-found") from exc
        if definition_digest(definition_bytes) != confirmed.definition_digest:
            raise _stale(named_url.text, confirmed.commit, "definition-changed")
        assert tip_name is not None
        tip = await asyncio.to_thread(_tip_commit, primary_dir, tip_name, budget)
        if tip is None:
            raise _stale(named_url.text, confirmed.commit, "ref-not-found")
        if tip != confirmed.commit:
            try:
                tip_bytes = await asyncio.to_thread(
                    read_file_at_commit,
                    primary_dir,
                    tip,
                    "finecode-product.toml",
                    max_bytes=1024 * 1024,
                    budget=budget,
                )
            except HubRefusal as exc:
                raise _stale(named_url.text, tip, "definition-changed") from exc
            if definition_digest(tip_bytes) != confirmed.definition_digest:
                raise _stale(named_url.text, tip, "definition-changed")
    definition = parse_definition(definition_bytes)
    await asyncio.to_thread(
        check_template_dirs,
        primary_dir,
        confirmed.commit,
        definition.templates,
        budget=budget,
    )
    await asyncio.to_thread(
        _supply_and_pin, paths, confirmed, primary_dir, definition, budget
    )

    seen: set[str] = set()
    fetched: list[FetchedRepository] = []
    primary_def = next(
        repo for repo in definition.repositories if repo.path.as_posix() == "."
    )
    ordered = [primary_def] + [
        repo for repo in definition.repositories if repo.path.as_posix() != "."
    ]
    for repo in ordered:
        key = _repo_key(repo.path)
        if key in seen:
            raise HubRefusal(
                ReasonName.DEFINITION_INVALID,
                f"Definition repeats repository path: {repo.path.as_posix()!r}",
                key="repositories",
            )
        seen.add(key)
        if repo is primary_def:
            # The confirmed-commit pin lives only in the Hub-owned
            # repository; the staged store holds the fetched refs alone.
            read_tips = await asyncio.to_thread(_read_tips, primary_dir, budget)
            tips = {
                name: oid
                for name, oid in read_tips.items()
                if not name.startswith(b"refs/finecode-hub/")
            }
            fetched.append(
                FetchedRepository(
                    definition=repo,
                    key=key,
                    path=primary_path,
                    missing_reason=None,
                    tips=tips,
                )
            )
            continue
        path = PurePosixPath(f"{product}/{key}.git")
        try:
            repo_dir = await _fetch_into(
                git, path, repo.url, git_credentials, forbidden, fetch_bounds
            )
        except GitRunError as exc:
            if repo.optional and is_missing_cause(exc.cause):
                fetched.append(
                    FetchedRepository(
                        definition=repo,
                        key=key,
                        path=path,
                        missing_reason=exc.detail,
                        tips={},
                    )
                )
                continue
            raise _fetch_failed(
                repo.path.as_posix(), repo.url.text, exc.cause, exc.detail
            ) from exc
        tips = await asyncio.to_thread(_read_tips, repo_dir, budget)
        fetched.append(
            FetchedRepository(
                definition=repo, key=key, path=path, missing_reason=None, tips=tips
            )
        )
    return FetchedProduct(definition=definition, repositories=tuple(fetched))


def _staging_conflict(path: Path, message: str) -> HubRefusal:
    return HubRefusal(ReasonName.STAGING_CONFLICT, message, path=os.fspath(path))


def _store_conflict(repository: str, message: str) -> HubRefusal:
    return HubRefusal(ReasonName.STORE_CONFLICT, message, repository=repository)


async def build_staged_store(
    git: HubGit,
    hub_rel: PurePosixPath,
    hub_dir: Path,
    staged: Path,
    origin_url: RemoteUrl,
    tips: Mapping[bytes, ObjectId],
) -> dict[bytes, ObjectId]:
    """Build one staged store from a Hub-owned repository's tips.

    The store is written by the Hub's code; the only processes spawned
    pack the Hub-owned repository, never the staged store or a clone.
    A symlink at the staged path refuses; anything else there is
    removed and rebuilt.
    """
    staged_is_link = await asyncio.to_thread(os.path.islink, staged)
    if staged_is_link:
        raise _staging_conflict(staged, f"Staged path is a symlink: {staged}")
    staged_exists = await asyncio.to_thread(os.path.lexists, staged)
    if staged_exists:
        await asyncio.to_thread(shutil.rmtree, staged)
    writer = await asyncio.to_thread(StoreWriter.create, staged, origin_url=origin_url)
    include = list(tips.values())
    workdir = await asyncio.to_thread(tempfile.mkdtemp, dir=os.fspath(hub_dir.parent))
    try:
        into = Path(workdir) / "pack.pack"
        packed = await git.pack_objects(hub_rel, include=include, exclude=[], into=into)
        if packed is not None:
            await asyncio.to_thread(writer.install_pack, packed.pack, packed.index)
            for name, oid in tips.items():
                await asyncio.to_thread(writer.update_ref, name, oid, expected=None)
    finally:
        await asyncio.to_thread(shutil.rmtree, workdir, ignore_errors=True)
    return dict(tips)


async def stage_repositories(
    paths: HubPaths,
    git: HubGit,
    product: str,
    registration_id: str,
    confirmed: ConfirmedRegistration,
    fetched: FetchedProduct,
) -> tuple[tuple[RepositoryDef, StoreStatus, Path | None], ...]:
    """List the layout chain and build a staged store per repository.

    A missing optional repository gets no store; a confirmed existing
    store is used as found and never updated. A finished staged store
    whose content matches is reused and never rebuilt.
    """
    check_layout_root(paths, confirmed.layout_root, None)
    layout_root = Path(confirmed.layout_root)
    git_dir = layout_root / ".shared" / "git"
    staging_home = git_dir / f".staging-{registration_id}"
    existing_requested = set(confirmed.existing_stores)
    for entry in fetched.repositories:
        if entry.missing_reason is not None:
            continue
        if entry.definition.path in existing_requested:
            destination = store_path(layout_root, entry.definition.path)
            try:
                found = os.lstat(destination)
            except FileNotFoundError:
                raise _store_conflict(
                    entry.definition.path.as_posix(),
                    "Confirmed existing store is absent: "
                    f"{entry.definition.path.as_posix()}",
                ) from None
            except OSError as exc:
                raise _store_conflict(
                    entry.definition.path.as_posix(),
                    "Confirmed existing store cannot be read: "
                    f"{entry.definition.path.as_posix()} ({exc})",
                ) from exc
            if stat.S_ISLNK(found.st_mode) or not stat.S_ISDIR(found.st_mode):
                raise _store_conflict(
                    entry.definition.path.as_posix(),
                    "Confirmed existing store is not a directory: "
                    f"{entry.definition.path.as_posix()}",
                )
    specs: list[StagedSpec] = [
        StagedSpec(
            path=layout_root,
            role=StagedPathRole.LAYOUT_ROOT,
            repository=None,
            url=None,
            definition_digest=None,
            tips=None,
        ),
        StagedSpec(
            path=layout_root / ".shared",
            role=StagedPathRole.SHARED,
            repository=None,
            url=None,
            definition_digest=None,
            tips=None,
        ),
        StagedSpec(
            path=git_dir,
            role=StagedPathRole.GIT_DIR,
            repository=None,
            url=None,
            definition_digest=None,
            tips=None,
        ),
        StagedSpec(
            path=staging_home,
            role=StagedPathRole.STAGED_STORE,
            repository=None,
            url=None,
            definition_digest=None,
            tips=None,
        ),
    ]
    buildable = [
        entry
        for entry in fetched.repositories
        if entry.missing_reason is None
        and entry.definition.path not in existing_requested
    ]
    async with targets.hold_window(paths, None):
        _ = staging_mod.ensure_chain(paths, product, registration_id, specs)
    for entry in buildable:
        _append_listed(
            paths,
            product,
            staging_home / f"{entry.key}.git",
            entry.definition.path.as_posix(),
            entry.definition.url.text,
            confirmed.definition_digest,
            entry.tips,
        )
    outcomes: list[tuple[RepositoryDef, StoreStatus, Path | None]] = []
    for entry in fetched.repositories:
        if entry.missing_reason is not None:
            outcomes.append((entry.definition, StoreStatus.MISSING, None))
            continue
        if entry.definition.path in existing_requested:
            outcomes.append(
                (
                    entry.definition,
                    StoreStatus.EXISTING,
                    store_path(layout_root, entry.definition.path),
                )
            )
            continue
        staged = staging_home / f"{entry.key}.git"
        if _is_complete_match(paths, product, staged, entry, confirmed):
            try:
                _ = await _require_placed_dir(staged)
            except HubRefusal:
                # The staged entry is finished but its directory is gone:
                # a previous placement renamed it to its final path. The
                # rerun reuses the placed store when its refs still match
                # and otherwise keeps the refusal.
                final = store_path(layout_root, entry.definition.path)
                current = await asyncio.to_thread(_read_tips_quiet, final)
                if current is None or current != dict(entry.tips):
                    raise
                outcomes.append((entry.definition, StoreStatus.PLACED, final))
                continue
        else:
            staged_is_link = await asyncio.to_thread(os.path.islink, staged)
            if staged_is_link:
                raise _staging_conflict(staged, f"Staged path is a symlink: {staged}")
            staged_exists = await asyncio.to_thread(os.path.lexists, staged)
            if staged_exists:
                staged_is_dir = await asyncio.to_thread(os.path.isdir, staged)
                if not staged_is_dir:
                    raise _staging_conflict(
                        staged, f"Staged path is not a directory: {staged}"
                    )
                await asyncio.to_thread(shutil.rmtree, staged)
            hub_dir = paths.repositories_dir / entry.path
            built = await build_staged_store(
                git,
                entry.path,
                hub_dir,
                staged,
                entry.definition.url,
                entry.tips,
            )
            _ = staging_mod.mark_rebuilt(paths, product, staged, built)
        outcomes.append((entry.definition, StoreStatus.PLACED, staged))
    return tuple(outcomes)


def _append_listed(
    paths: HubPaths,
    product: str,
    staged: Path,
    repository: str,
    url: str,
    definition_digest: str,
    tips: Mapping[bytes, ObjectId],
) -> None:
    """List a staged store path before it is created, once.

    Only an absent path is listed; an existing path is left for the
    caller, which rebuilds an untrusted directory or refuses a symlink.
    A finished entry is never rewritten here.
    """
    listed = staging_mod.read_staging_list(paths, product)
    assert listed is not None
    if any(item.path == staged for item in listed.paths):
        return
    try:
        _ = os.lstat(staged)
    except FileNotFoundError:
        pass
    else:
        raise _staging_conflict(staged, f"Staged path already exists: {staged}")
    entry = StagedPath(
        path=staged,
        role=StagedPathRole.STAGED_STORE,
        state=StagedPathState.LISTED,
        device=None,
        inode=None,
        repository=repository,
        url=url,
        definition_digest=definition_digest,
        tips=dict(tips),
    )
    _ = staging_mod.write_staging_list(
        paths,
        StagingList(
            format=listed.format,
            product=listed.product,
            registration_id=listed.registration_id,
            paths=(*listed.paths, entry),
        ),
    )


def _is_complete_match(
    paths: HubPaths,
    product: str,
    staged: Path,
    entry: FetchedRepository,
    confirmed: ConfirmedRegistration,
) -> bool:
    """Whether the staged store is already built for this confirmation."""
    listed = staging_mod.read_staging_list(paths, product)
    assert listed is not None
    found = [item for item in listed.paths if item.path == staged]
    if not found:
        return False
    current = found[0]
    return (
        current.state == StagedPathState.COMPLETE
        and current.repository == entry.definition.path.as_posix()
        and current.url == entry.definition.url.text
        and current.definition_digest == confirmed.definition_digest
        and current.tips == dict(entry.tips)
    )


async def _require_placed_dir(staged: Path) -> Path:
    """Verify a finished staged store is still a directory, never following it.

    A finished entry's content is trusted, so a symlink, a non-directory
    or a missing directory refuses instead of rebuilding.
    """
    staged_is_link = await asyncio.to_thread(os.path.islink, staged)
    if staged_is_link:
        raise _staging_conflict(staged, f"Staged path is a symlink: {staged}")
    staged_is_dir = await asyncio.to_thread(os.path.isdir, staged)
    if not staged_is_dir:
        raise _staging_conflict(staged, f"Staged path is not a directory: {staged}")
    return staged


def _read_tips_quiet(store: Path) -> dict[bytes, ObjectId] | None:
    """The refs of a placed store, or ``None`` when it is not a bare store.

    Any failure to open or read the store means it is not the placed
    store this registration expects; the caller refuses or rebuilds.
    """
    try:
        with open_bare(store, limits=Limits(), budget=Budget(60.0)) as repository:
            return dict(read_refs(repository).refs)
    except Exception:  # noqa: BLE001
        return None


def _invalid_templates(message: str, value: str, layout_root: str) -> HubRefusal:
    return HubRefusal(
        ReasonName.INVALID_REQUEST,
        message,
        key="templatesHostDir",
        path=value,
        layoutRoot=layout_root,
    )


def _supply_and_pin(
    paths: HubPaths,
    confirmed: ConfirmedRegistration,
    primary_dir: Path,
    definition: ProductDefinition,
    budget: Budget,
) -> None:
    """Supply-check the personal layer and pin the confirmed commit."""
    try:
        mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    except OSError:
        mountinfo = ""
    _ = supply_layer(
        definition,
        host_dir=Path(confirmed.templates_host_dir)
        if confirmed.templates_host_dir is not None
        else None,
        primary_repo=primary_dir,
        commit=confirmed.commit,
        protected=ProtectedPaths(
            layout_root=Path(confirmed.layout_root),
            state_dir=paths.state_dir,
            endpoints_root=paths.endpoints_root,
        ),
        mountinfo=mountinfo,
        budget=budget,
    )
    ref = f"refs/finecode-hub/confirmed/{confirmed.commit}".encode()
    oid = ObjectId(bytes.fromhex(confirmed.commit))
    current = _read_tips(primary_dir, budget).get(ref)
    if current != oid:
        StoreWriter(primary_dir).update_ref(ref, oid, expected=current)


def _check_templates_host_dir(confirmed: ConfirmedRegistration) -> None:
    """Only an empty or non-absolute host directory is refused here.

    Every other host-directory check runs in ``fetch_product`` through
    the supply check, which names the new reason.
    """
    value = confirmed.templates_host_dir
    if value is None:
        return
    if value == "" or not Path(value).is_absolute():
        raise _invalid_templates(
            f"Templates host directory is not an absolute path: {value!r}",
            value,
            confirmed.layout_root,
        )


def _ensure_store_parents(
    paths: HubPaths, product: str, registration_id: str, final: Path, git_dir: Path
) -> None:
    """List and create the parent directories of a nested store path.

    Only absent parents are listed; the ``<L>`` chain itself is already
    listed by the staging step.
    """
    missing: list[Path] = []
    current = final.parent
    while current != git_dir and git_dir in current.parents:
        missing.append(current)
        current = current.parent
    specs = [
        StagedSpec(
            path=parent,
            role=StagedPathRole.GIT_DIR,
            repository=None,
            url=None,
            definition_digest=None,
            tips=None,
        )
        for parent in reversed(missing)
    ]
    if specs:
        _ = staging_mod.ensure_chain(paths, product, registration_id, specs)


async def run_registration(
    paths: HubPaths,
    git: HubGit,
    product: str,
    confirmed: ConfirmedRegistration,
    *,
    context: Any = None,
    registration_id: str | None = None,
    fetch_bounds: NetworkBounds = REGISTRATION_FETCH_BOUNDS,
) -> RegistrationResultJson:
    """Validate, fetch, stage, place and record one product registration.

    The fetch and the staged-store build run before the product
    exclusion is widened; the placement and the record writes run
    under the state lock with the exclusion widened. The registry
    write adding the product is the single commit point.
    """
    check_product_name(product)
    ensure_state_dir(paths)
    check_layout_root(paths, confirmed.layout_root, None)
    _check_templates_host_dir(confirmed)
    fetched = await fetch_product(
        paths, git, product, confirmed, fetch_bounds=fetch_bounds
    )
    listed = staging_mod.read_staging_list(paths, product)
    rid = (
        listed.registration_id
        if listed is not None
        else (registration_id or uuid.uuid4().hex)
    )
    outcomes = await stage_repositories(paths, git, product, rid, confirmed, fetched)
    if context is not None:
        await context.widen_exclusion()
    return await _place_and_record(paths, product, confirmed, fetched, outcomes, rid)


async def _rename_new_store(
    paths: HubPaths,
    product: str,
    registration_id: str,
    git_dir: Path,
    staged: Path,
    final: Path,
    name: str,
    expected_tips: Mapping[bytes, ObjectId],
) -> None:
    """Rename one staged store to its final path, reusing a matching one.

    A final store whose refs already match the confirmation is the
    rerun's own placement and is left alone; anything else there
    refuses naming the path. A recorded store is never replaced.
    """
    current = await asyncio.to_thread(_read_tips_quiet, final)
    if current is not None and current == dict(expected_tips):
        if staged != final and await asyncio.to_thread(os.path.lexists, staged):
            await asyncio.to_thread(shutil.rmtree, staged)
        return
    if current is not None:
        raise HubRefusal(
            ReasonName.STORE_CONFLICT,
            f"Store path already exists: {final}",
            repository=name,
            path=os.fspath(final),
        )
    _ensure_store_parents(paths, product, registration_id, final, git_dir)
    try:
        _ = os.lstat(final)
    except FileNotFoundError:
        pass
    else:
        raise HubRefusal(
            ReasonName.STORE_CONFLICT,
            f"Store path already exists: {final}",
            repository=name,
            path=os.fspath(final),
        )
    if not await asyncio.to_thread(os.path.isdir, staged):
        raise _staging_conflict(staged, f"Staged store is missing: {staged}")
    await asyncio.to_thread(os.rename, staged, final)


async def _describe_new_stores(
    layout_root: Path,
    entries: Sequence[FetchedRepository],
    confirmed: ConfirmedRegistration,
) -> tuple[list[StoreRecord], list[StoreResultJson]]:
    """The records and results of repositories stored by this run.

    A missing repository is recorded missing with git's reason; a
    confirmed existing store is used as found; anything else is the
    placed staged store.
    """
    stores: list[StoreRecord] = []
    results: list[StoreResultJson] = []
    for entry in entries:
        name = entry.definition.path.as_posix()
        if entry.missing_reason is not None:
            stores.append(
                StoreRecord(
                    path=entry.definition.path,
                    url=entry.definition.url,
                    optional=entry.definition.optional,
                    status=StoreStatus.MISSING,
                    reason=entry.missing_reason,
                    store=None,
                    tips=None,
                )
            )
            results.append(
                {
                    "repository": name,
                    "status": "missing",
                    "reason": entry.missing_reason,
                }
            )
            continue
        final = store_path(layout_root, entry.definition.path)
        if entry.definition.path in confirmed.existing_stores:
            current = await asyncio.to_thread(_read_tips_quiet, final)
            stores.append(
                StoreRecord(
                    path=entry.definition.path,
                    url=entry.definition.url,
                    optional=entry.definition.optional,
                    status=StoreStatus.EXISTING,
                    reason=None,
                    store=final,
                    tips=current,
                )
            )
            results.append({"repository": name, "status": "existing", "reason": None})
            continue
        stores.append(
            StoreRecord(
                path=entry.definition.path,
                url=entry.definition.url,
                optional=entry.definition.optional,
                status=StoreStatus.PLACED,
                reason=None,
                store=final,
                tips=dict(entry.tips),
            )
        )
        results.append({"repository": name, "status": "placed", "reason": None})
    return stores, results


async def _place_and_record(
    paths: HubPaths,
    product: str,
    confirmed: ConfirmedRegistration,
    fetched: FetchedProduct,
    outcomes: tuple[tuple[RepositoryDef, StoreStatus, Path | None], ...],
    registration_id: str,
) -> RegistrationResultJson:
    """Place the staged stores and record the product under the state lock.

    A kill before the registry write leaves the product unregistered;
    the rerun reuses the placed stores whose refs still match the
    confirmation and otherwise refuses naming the path.
    """
    layout_root = Path(confirmed.layout_root)
    git_dir = layout_root / ".shared" / "git"
    expected = {
        entry.definition.path.as_posix(): entry for entry in fetched.repositories
    }
    async with targets.hold_window(paths, None):
        with StateLock(paths).hold():
            registry = read_registry(paths.registry_path)
            owned = registry.products.get(product)
            if owned is not None:
                if owned.owner == paths.install.id:
                    raise HubRefusal(
                        ReasonName.ALREADY_REGISTERED,
                        f"Product {product} is already registered here",
                        product=product,
                    )
                raise HubRefusal(
                    ReasonName.NOT_OWNER,
                    f"Product {product} is owned by another install",
                    product=product,
                    install=install_wire(registry, owned.owner),
                )
            states = existing_store_state(
                paths,
                layout_root,
                [entry.definition.path for entry in fetched.repositories],
            )
            by_repo = {state.repository.as_posix(): state for state in states}
            for entry in fetched.repositories:
                if entry.missing_reason is not None:
                    continue
                name = entry.definition.path.as_posix()
                state = by_repo[name]
                if (
                    state.owned_by_product is not None
                    and state.owned_by_product != product
                ):
                    raise HubRefusal(
                        ReasonName.STORE_CONFLICT,
                        f"Store path is owned by product "
                        f"{state.owned_by_product}: {state.path}",
                        repository=name,
                        path=os.fspath(state.path),
                        product=state.owned_by_product,
                    )
                if (
                    state.state != "absent"
                    and entry.definition.path not in confirmed.existing_stores
                ):
                    current = await asyncio.to_thread(
                        _read_tips_quiet, store_path(layout_root, entry.definition.path)
                    )
                    if current is None or current != dict(entry.tips):
                        raise HubRefusal(
                            ReasonName.STORE_CONFLICT,
                            f"Store path already exists: {state.path}",
                            repository=name,
                            path=os.fspath(state.path),
                        )
            for definition, status, staged in outcomes:
                if status is not StoreStatus.PLACED:
                    continue
                assert staged is not None
                name = definition.path.as_posix()
                await _rename_new_store(
                    paths,
                    product,
                    registration_id,
                    git_dir,
                    staged,
                    store_path(layout_root, definition.path),
                    name,
                    expected[name].tips,
                )
            stores, results = await _describe_new_stores(
                layout_root, fetched.repositories, confirmed
            )
            now = datetime.now(UTC).isoformat()
            write_product_data(
                paths,
                product,
                ProductData(
                    format=1,
                    product=product,
                    layout_root=layout_root,
                    source=confirmed.source,
                    commit=confirmed.commit,
                    definition_digest=confirmed.definition_digest,
                    definition=fetched.definition,
                    credentials=confirmed.credentials,
                    templates_host_dir=confirmed.templates_host_dir,
                    stores=tuple(stores),
                    registered_at=now,
                    updated_at=now,
                ),
            )

            def _add(registry: Any) -> None:
                registry.products[product] = ProductEntry(
                    owner=paths.install.id,
                    supported_hub_versions=None,
                    otel_on=False,
                    extra={},
                )

            update_registry(paths.registry_path, _add)
            staging_mod.remove_staging_list(paths, product)
            return registration_result_to_json(
                str(layout_root), confirmed.commit, results
            )


async def run_reconfirmation(
    paths: HubPaths,
    git: HubGit,
    product: str,
    confirmed: ConfirmedRegistration,
    *,
    context: Any = None,
    registration_id: str | None = None,
    fetch_bounds: NetworkBounds = REGISTRATION_FETCH_BOUNDS,
) -> RegistrationResultJson:
    """Fetch, stage the missing stores, and replace the product record.

    A repository already placed or confirmed existing keeps its store
    and is never replaced; a missing one is retried and, when its fetch
    now succeeds, built, placed and recorded. The record's atomic
    replace is the single commit point.
    """
    check_product_name(product)
    ensure_state_dir(paths)
    existing = read_product_data(paths, product)
    if existing is None:
        raise HubRefusal(
            ReasonName.UNKNOWN_PRODUCT,
            f"Unknown product: {product}",
            operation="reconfirm_product",
            product=product,
        )
    check_layout_root(paths, confirmed.layout_root, os.fspath(existing.layout_root))
    _check_templates_host_dir(confirmed)
    stored = {
        entry.path
        for entry in existing.stores
        if entry.status in (StoreStatus.PLACED, StoreStatus.EXISTING)
    }
    for repo in confirmed.existing_stores:
        if repo in stored:
            raise HubRefusal(
                ReasonName.STORE_CONFLICT,
                f"Store is already recorded: {repo.as_posix()}",
                repository=repo.as_posix(),
            )
    fetched = await fetch_product(
        paths, git, product, confirmed, fetch_bounds=fetch_bounds
    )
    known = {repo.path.as_posix() for repo in fetched.definition.repositories}
    for repo in confirmed.existing_stores:
        if repo.as_posix() not in known:
            raise HubRefusal(
                ReasonName.INVALID_REQUEST,
                f"Confirmed store is not in the definition: {repo.as_posix()}",
                key="existingStores",
                repository=repo.as_posix(),
            )
    kept = {
        entry.path.as_posix()
        for entry in existing.stores
        if entry.status in (StoreStatus.PLACED, StoreStatus.EXISTING)
    }
    needed = tuple(
        entry
        for entry in fetched.repositories
        if entry.definition.path.as_posix() not in kept
    )
    listed = staging_mod.read_staging_list(paths, product)
    rid = (
        listed.registration_id
        if listed is not None
        else (registration_id or uuid.uuid4().hex)
    )
    outcomes = await stage_repositories(
        paths,
        git,
        product,
        rid,
        confirmed,
        FetchedProduct(definition=fetched.definition, repositories=needed),
    )
    if context is not None:
        await context.widen_exclusion()
    return await _place_new_and_merge(paths, product, confirmed, fetched, outcomes, rid)


async def _place_new_and_merge(
    paths: HubPaths,
    product: str,
    confirmed: ConfirmedRegistration,
    fetched: FetchedProduct,
    outcomes: tuple[tuple[RepositoryDef, StoreStatus, Path | None], ...],
    registration_id: str,
) -> RegistrationResultJson:
    """Place the newly staged stores and merge them into the record.

    A repository the record already stores keeps its store and its
    record untouched. A kill before the record's atomic replace leaves
    the old record; the rerun reuses the placed stores and completes.
    """
    layout_root = Path(confirmed.layout_root)
    git_dir = layout_root / ".shared" / "git"
    expected = {
        entry.definition.path.as_posix(): entry for entry in fetched.repositories
    }
    async with targets.hold_window(paths, None):
        with StateLock(paths).hold():
            registry = read_registry(paths.registry_path)
            owned = registry.products.get(product)
            if owned is None:
                raise HubRefusal(
                    ReasonName.UNKNOWN_PRODUCT,
                    f"Unknown product: {product}",
                    operation="reconfirm_product",
                    product=product,
                )
            if owned.owner != paths.install.id:
                raise HubRefusal(
                    ReasonName.NOT_OWNER,
                    f"Product {product} is owned by another install",
                    product=product,
                    install=install_wire(registry, owned.owner),
                )
            record_now = read_product_data(paths, product)
            if record_now is None:
                raise HubRefusal(
                    ReasonName.UNKNOWN_PRODUCT,
                    f"Unknown product: {product}",
                    operation="reconfirm_product",
                    product=product,
                )
            kept_records = {
                entry.path.as_posix(): entry
                for entry in record_now.stores
                if entry.status in (StoreStatus.PLACED, StoreStatus.EXISTING)
            }
            states = existing_store_state(
                paths,
                layout_root,
                [entry.definition.path for entry in fetched.repositories],
            )
            by_repo = {state.repository.as_posix(): state for state in states}
            for entry in fetched.repositories:
                name = entry.definition.path.as_posix()
                if name in kept_records:
                    continue
                if entry.missing_reason is not None:
                    continue
                state = by_repo[name]
                if (
                    state.owned_by_product is not None
                    and state.owned_by_product != product
                ):
                    raise HubRefusal(
                        ReasonName.STORE_CONFLICT,
                        f"Store path is owned by product "
                        f"{state.owned_by_product}: {state.path}",
                        repository=name,
                        path=os.fspath(state.path),
                        product=state.owned_by_product,
                    )
                if (
                    state.state != "absent"
                    and entry.definition.path not in confirmed.existing_stores
                ):
                    current = await asyncio.to_thread(
                        _read_tips_quiet, store_path(layout_root, entry.definition.path)
                    )
                    if current is None or current != dict(entry.tips):
                        raise HubRefusal(
                            ReasonName.STORE_CONFLICT,
                            f"Store path already exists: {state.path}",
                            repository=name,
                            path=os.fspath(state.path),
                        )
            for definition, status, staged in outcomes:
                if status is not StoreStatus.PLACED:
                    continue
                assert staged is not None
                name = definition.path.as_posix()
                await _rename_new_store(
                    paths,
                    product,
                    registration_id,
                    git_dir,
                    staged,
                    store_path(layout_root, definition.path),
                    name,
                    expected[name].tips,
                )
            new_entries = [
                entry
                for entry in fetched.repositories
                if entry.definition.path.as_posix() not in kept_records
            ]
            fresh, fresh_results = await _describe_new_stores(
                layout_root, new_entries, confirmed
            )
            new_by_repo: dict[str, tuple[StoreRecord, StoreResultJson]] = {}
            for entry, store, result in zip(
                new_entries, fresh, fresh_results, strict=True
            ):
                new_by_repo[entry.definition.path.as_posix()] = (store, result)
            merged: list[StoreRecord] = []
            results: list[StoreResultJson] = []
            for entry in fetched.repositories:
                name = entry.definition.path.as_posix()
                if name in kept_records:
                    kept_entry = kept_records[name]
                    merged.append(kept_entry)
                    results.append(
                        {
                            "repository": name,
                            "status": kept_entry.status.value,
                            "reason": None,
                        }
                    )
                    continue
                store, result = new_by_repo[name]
                merged.append(store)
                results.append(result)
            recorded = {entry.path.as_posix() for entry in merged}
            for extra in record_now.stores:
                if extra.path.as_posix() in recorded:
                    continue
                merged.append(extra)
                results.append(
                    {
                        "repository": extra.path.as_posix(),
                        "status": extra.status.value,
                        "reason": extra.reason,
                    }
                )
            now = datetime.now(UTC).isoformat()
            write_product_data(
                paths,
                product,
                ProductData(
                    format=1,
                    product=product,
                    layout_root=layout_root,
                    source=confirmed.source,
                    commit=confirmed.commit,
                    definition_digest=confirmed.definition_digest,
                    definition=fetched.definition,
                    credentials=confirmed.credentials,
                    templates_host_dir=confirmed.templates_host_dir,
                    stores=tuple(merged),
                    registered_at=record_now.registered_at,
                    updated_at=now,
                ),
            )
            staging_mod.remove_staging_list(paths, product)
            return registration_result_to_json(
                str(layout_root), confirmed.commit, results
            )
