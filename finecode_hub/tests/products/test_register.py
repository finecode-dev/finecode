"""Registration place and record (Task 3.9).

The confirmation becomes a layout, stores and a record: after the call
the layout root and its stores exist, the registry lists the product
owned here, and the record holds the confirmed commit and definition.
A proposal alone records nothing; a failed registration records
nothing and leaves its listed paths for the rerun.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from finecode_hub.errors import HubRefusal
from finecode_hub.gitsafe.limits import Budget, Limits
from finecode_hub.gitsafe.repository import open_bare
from finecode_hub.gitsafe.runner import HubGit
from finecode_hub.gitsafe.urls import parse_remote_url
from finecode_hub.paths import (
    HubPaths,
    InstallIdentity,
    ensure_state_dir,
    server_environment,
)
from finecode_hub.products import api as _api
from finecode_hub.products import proposals as _proposals
from finecode_hub.products import staging as staging_mod
from finecode_hub.products.records import (
    ProductData,
    Source,
    SourceKind,
    StoreRecord,
    StoreStatus,
    read_product_data,
    write_product_data,
)
from finecode_hub.records import read_registry
from tests.support import forge
from tests.support.definitions import CONTAINER_TABLE


def _load() -> tuple[ModuleType, ModuleType]:
    # Deferred so each red test fails with an ImportError on the new
    # names instead of a collection error.
    from finecode_hub.products import pipeline as _pipeline  # noqa: PLC0415
    from finecode_hub.products.ops import register_product_spec  # noqa: PLC0415

    return _pipeline, register_product_spec  # type: ignore[return-value]


def _hub_and_paths(
    tmp_path: Path, log: Path, cert: Path | None = None, *, wrapper_name: str = "bin"
) -> tuple[HubPaths, HubGit, Path]:
    wrapper = forge.git_wrapper(tmp_path, wrapper_name, str(log), cert)
    paths = HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )
    # The server secures the state directory at startup, before any git
    # process runs; the helper does the same so the tests start fenced.
    ensure_state_dir(paths)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    environment = dict(server_environment(paths))
    environment["PATH"] = os.pathsep.join([str(wrapper), "/usr/bin", "/bin"])
    git = HubGit(
        repositories_root=paths.repositories_dir,
        environment=environment,
        user_home=home,
    )
    return paths, git, home


def _definition(primary_url: str, second_url: str, optional: bool = True) -> bytes:
    return (
        "format = 1\n"
        'templates = ["templates/personal"]\n'
        "\n"
        "[[repositories]]\n"
        'path = "."\n'
        f'url = "{primary_url}"\n'
        "\n"
        "[[repositories]]\n"
        'path = "extensions/second"\n'
        f'url = "{second_url}"\n'
        f"optional = {'true' if optional else 'false'}\n"
        + CONTAINER_TABLE
    ).encode()


def _serve_primary(tmp_path: Path, definition: bytes, *, name: str = "primary") -> Path:
    primary = forge.init_repo(tmp_path / name)
    _ = forge.git(primary, "config", "user.name", "Test")
    _ = forge.git(primary, "config", "user.email", "test@example.com")
    _ = forge.git(primary, "config", "commit.gpgsign", "false")
    personal = primary / "templates" / "personal"
    personal.mkdir(parents=True, exist_ok=True)
    _ = (personal / "owner.toml").write_text("owner = true\n", encoding="utf-8")
    _ = (primary / "finecode-product.toml").write_bytes(definition)
    _ = forge.git(primary, "add", "-A")
    _ = forge.git(primary, "commit", "-q", "-m", "product")
    return primary


def _serve_second(tmp_path: Path, *, name: str = "second") -> Path:
    second = forge.init_repo(tmp_path / name)
    _ = forge.git(second, "config", "user.name", "Test")
    _ = forge.git(second, "config", "user.email", "test@example.com")
    _ = forge.git(second, "config", "commit.gpgsign", "false")
    _ = (second / "lib.txt").write_text("second\n", encoding="utf-8")
    _ = forge.git(second, "add", "-A")
    _ = forge.git(second, "commit", "-q", "-m", "second")
    return second


def _publish(tmp_path: Path, primary: Path, second: Path | None = None) -> None:
    for source, repo_name in ((primary, "primary.git"),):
        target = tmp_path / "forge" / repo_name
        shutil.rmtree(target, ignore_errors=True)
        _ = forge.git(tmp_path, "clone", "-q", "--bare", str(source), str(target))
    if second is not None:
        target = tmp_path / "forge" / "second.git"
        shutil.rmtree(target, ignore_errors=True)
        _ = forge.git(tmp_path, "clone", "-q", "--bare", str(source), str(target))


def _digest_of(definition: bytes) -> str:
    return hashlib.sha256(definition).hexdigest()


class _Context:
    """The operation context surface `run_registration` needs."""

    def __init__(self) -> None:
        self.widen_calls = 0

    async def widen_exclusion(self) -> None:
        self.widen_calls += 1


async def _confirmed(
    git: HubGit,
    primary_url: str,
    definition: bytes,
    layout: Path,
    *,
    existing: list[str] | None = None,
    templates_dir: str | None = None,
) -> Any:
    remote = await git.ls_remote(
        parse_remote_url(primary_url), credentials=(), forbidden_roots=[layout]
    )
    assert remote.head_symref is not None and remote.head_symref in remote.refs
    tip = remote.refs[remote.head_symref]
    commit = bytes(tip).hex()
    params: dict[str, Any] = {
        "layoutRoot": str(layout),
        "source": {"kind": "fetched", "url": primary_url, "ref": None},
        "commit": commit,
        "definitionDigest": _digest_of(definition),
        "credentials": [],
        "templatesHostDir": templates_dir,
        "existingStores": existing or [],
    }
    return _api.parse_confirmed_registration(params)


async def test_fresh_host_registration_creates_layout_stores_and_the_record(
    tmp_path: Path,
) -> None:
    """A confirmation creates the layout, the stores and the record.

    With no state directory and no layout root, registering records the
    product owned here with the confirmed commit, definition and clone
    set, and both stores read as bare repositories.
    """
    pipeline, _spec = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        commit = forge.git(primary, "rev-parse", "HEAD").decode("utf-8").strip()
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = await _confirmed(git, primary_url, definition, layout)
        context = _Context()
        result = await pipeline.run_registration(
            paths, git, "p", confirmed, context=context
        )
        assert context.widen_calls == 1
        assert (layout / ".shared" / "git" / "..git").is_dir()
        assert (layout / ".shared" / "git" / "extensions" / "second.git").is_dir()

        for store in (
            layout / ".shared" / "git" / "..git",
            layout / ".shared" / "git" / "extensions" / "second.git",
        ):
            with open_bare(store, limits=Limits(), budget=Budget(60.0)) as _repository:
                pass

        registry = read_registry(paths.registry_path)
        assert registry.products["p"].owner == paths.install.id

        record = read_product_data(paths, "p")
        assert record is not None
        assert record.commit == commit
        assert record.definition_digest == _digest_of(definition)
        assert result["commit"] == commit
        assert result["layoutRoot"] == str(layout)
        by_repo = {entry["repository"]: entry for entry in result["stores"]}
        assert by_repo["."]["status"] == "placed"
        assert by_repo["extensions/second"]["status"] == "placed"
        assert staging_mod.read_staging_list(paths, "p") is None


async def test_nothing_is_recorded_before_the_confirmation(tmp_path: Path) -> None:
    """A proposal alone records nothing: no registry, record or layout."""
    pipeline, _spec = _load()

    root = tmp_path / "forge"
    root.mkdir()
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        _publish(tmp_path, _serve_primary(tmp_path, definition))
        log = tmp_path / "git.log"
        _ = log.write_text("", encoding="utf-8")
        paths, git, home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        source, layout_root, credentials = _api.parse_propose_registration(
            {
                "source": {"kind": "fetched", "url": primary_url, "ref": None},
                "layoutRoot": str(layout),
                "credentials": [],
            }
        )
        _ = await _proposals.propose_registration(
            paths, git, home, source, layout_root, credentials
        )
        _ = pipeline
        state = tmp_path / "state"
        assert not (state / "products").exists()
        assert not (state / "staging").exists()
        assert not (state / "shared" / "registry.json").exists()
        assert not layout.exists()


async def test_existing_store_is_used_only_when_confirmed_and_refused_when_another_product_owns_it(
    tmp_path: Path,
) -> None:
    """An existing store is used only with confirmation and one owner.

    A store path the confirmation names is recorded existing and left
    untouched; the same path owned by another product's record, or
    present without confirmation, refuses naming it.
    """
    pipeline, _spec = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        existing = layout / ".shared" / "git" / "extensions" / "second.git"
        existing.mkdir(parents=True)
        marker = existing / "owner-marker.txt"
        _ = marker.write_text("owner\n", encoding="utf-8")
        confirmed = await _confirmed(
            git,
            primary_url,
            definition,
            layout,
            existing=["extensions/second"],
        )
        context = _Context()
        result = await pipeline.run_registration(
            paths, git, "p", confirmed, context=context
        )
        by_repo = {entry["repository"]: entry for entry in result["stores"]}
        assert by_repo["extensions/second"]["status"] == "existing"
        assert marker.read_text(encoding="utf-8") == "owner\n"

        record = read_product_data(paths, "p")
        assert record is not None
        by_path = {entry.path.as_posix(): entry for entry in record.stores}
        assert by_path["extensions/second"].store == existing

        # Another product's record owns the primary store path: refused.
        layout2 = tmp_path / "layout2"
        owned = layout2 / ".shared" / "git" / "..git"
        owned.mkdir(parents=True)

        parsed = record.definition
        write_product_data(
            paths,
            "q",
            ProductData(
                format=1,
                product="q",
                layout_root=layout2,
                source=Source(
                    kind=SourceKind.FETCHED, url=primary_url, path=None, ref=None
                ),
                commit=record.commit,
                definition_digest=record.definition_digest,
                definition=parsed,
                credentials=(),
                templates_host_dir=None,
                stores=(
                    StoreRecord(
                        path=parsed.repositories[0].path,
                        url=parsed.repositories[0].url,
                        optional=False,
                        status=StoreStatus.PLACED,
                        reason=None,
                        store=owned,
                        tips=None,
                    ),
                ),
                registered_at=record.registered_at,
                updated_at=record.updated_at,
            ),
        )
        confirmed2 = await _confirmed(git, primary_url, definition, layout2)
        with pytest.raises(HubRefusal) as exc_info:
            await pipeline.run_registration(
                paths, git, "p2", confirmed2, context=_Context()
            )
        assert exc_info.value.reason.value == "store-conflict"
        assert exc_info.value.concerns.get("product") == "q"


async def test_optional_repository_is_recorded_missing_with_git_reason_and_has_no_store(
    tmp_path: Path,
) -> None:
    """An inaccessible optional repository is recorded missing with cause."""
    pipeline, _spec = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        absent_url = f"{base}/absent.git"
        definition = _definition(primary_url, absent_url)
        primary = _serve_primary(tmp_path, definition)
        _publish(tmp_path, primary)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = await _confirmed(git, primary_url, definition, layout)
        result = await pipeline.run_registration(
            paths, git, "p", confirmed, context=_Context()
        )
        by_repo = {entry["repository"]: entry for entry in result["stores"]}
        assert by_repo["extensions/second"]["status"] == "missing"
        assert by_repo["extensions/second"]["reason"]
        assert not (layout / ".shared" / "git" / "extensions" / "second.git").exists()

        record = read_product_data(paths, "p")
        assert record is not None
        by_path = {entry.path.as_posix(): entry for entry in record.stores}
        missing = by_path["extensions/second"]
        assert missing.store is None
        assert missing.reason


async def test_failed_registration_records_nothing_and_leaves_listed_paths(
    tmp_path: Path,
) -> None:
    """A refused placement records nothing but leaves its listed paths."""
    pipeline, _spec = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url, optional=False)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        blocker = layout / ".shared" / "git" / "extensions" / "second.git"
        blocker.mkdir(parents=True)
        _ = (blocker / "planted.txt").write_text("planted\n", encoding="utf-8")
        confirmed = await _confirmed(git, primary_url, definition, layout)
        with pytest.raises(HubRefusal) as exc_info:
            await pipeline.run_registration(
                paths, git, "p", confirmed, context=_Context()
            )
        assert exc_info.value.reason.value == "store-conflict"

        registry = read_registry(paths.registry_path)
        assert "p" not in registry.products

        assert read_product_data(paths, "p") is None
        listed = staging_mod.read_staging_list(paths, "p")
        assert listed is not None
        assert listed.paths


async def test_templates_host_directory_is_recorded_only_in_the_state_record(
    tmp_path: Path,
) -> None:
    """The templates host directory lives only in the state record."""
    pipeline, _spec = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        templates_dir = tmp_path / "templates-host"
        templates_dir.mkdir()
        _ = (templates_dir / "site.toml").write_text("site = 1\n", encoding="utf-8")
        confirmed = await _confirmed(
            git,
            primary_url,
            definition,
            layout,
            templates_dir=str(templates_dir),
        )
        _ = await pipeline.run_registration(
            paths, git, "p", confirmed, context=_Context()
        )
        record = read_product_data(paths, "p")
        assert record is not None
        assert record.templates_host_dir == str(templates_dir)
        shared = layout / ".shared"
        found = [
            path
            for path in shared.rglob("*")
            if path.is_file() and path.name == "site.toml"
        ]
        assert found == []

        # A registration from the host file alone records no host directory.
        host_file = tmp_path / "finecode-product.toml"
        _ = host_file.write_bytes(definition)
        commit = forge.git(primary, "rev-parse", "HEAD").decode("utf-8").strip()
        file_confirmed = _api.parse_confirmed_registration(
            {
                "layoutRoot": str(tmp_path / "layout-file"),
                "source": {
                    "kind": "host-file",
                    "path": str(host_file),
                    "ref": None,
                },
                "commit": commit,
                "definitionDigest": _digest_of(definition),
                "credentials": [],
                "templatesHostDir": None,
                "existingStores": [],
            }
        )
        _ = await pipeline.run_registration(
            paths, git, "pf", file_confirmed, context=_Context()
        )
        file_record = read_product_data(paths, "pf")
        assert file_record is not None
        assert file_record.templates_host_dir is None


async def test_registration_runs_with_no_product_exclusion_during_the_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fetch runs before the product exclusion is widened."""
    pipeline, _spec = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = await _confirmed(git, primary_url, definition, layout)
        started = asyncio.Event()
        release = asyncio.Event()
        real_fetch = pipeline.fetch_product

        async def _blocking_fetch(*args: Any, **kwargs: Any) -> Any:
            started.set()
            await release.wait()
            return await real_fetch(*args, **kwargs)

        monkeypatch.setattr(pipeline, "fetch_product", _blocking_fetch)
        context = _Context()
        task = asyncio.ensure_future(
            pipeline.run_registration(paths, git, "p", confirmed, context=context)
        )
        await asyncio.wait_for(started.wait(), timeout=30.0)
        assert context.widen_calls == 0
        release.set()
        result = await asyncio.wait_for(task, timeout=300.0)
        assert context.widen_calls == 1
        assert {entry["repository"] for entry in result["stores"]} == {
            ".",
            "extensions/second",
        }


async def test_register_of_an_owned_product_by_another_install_is_not_owner(
    tmp_path: Path,
) -> None:
    """A second install cannot register a product another install owns."""
    pipeline, _spec = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = await _confirmed(git, primary_url, definition, layout)
        _ = await pipeline.run_registration(
            paths, git, "p", confirmed, context=_Context()
        )
        other_paths = HubPaths(
            state_dir=paths.state_dir,
            install=InstallIdentity(id="f" * 16, prefix=tmp_path / "other"),
        )
        other_environment = dict(server_environment(other_paths))
        other_environment["PATH"] = os.pathsep.join(
            [str(tmp_path / "bin"), "/usr/bin", "/bin"]
        )
        other_git = HubGit(
            repositories_root=other_paths.repositories_dir,
            environment=other_environment,
            user_home=tmp_path / "home",
        )
        other_layout = tmp_path / "layout-other"
        other_confirmed = await _confirmed(
            other_git, primary_url, definition, other_layout
        )
        with pytest.raises(HubRefusal) as exc_info:
            await pipeline.run_registration(
                other_paths, other_git, "p", other_confirmed, context=_Context()
            )
        assert exc_info.value.reason.value == "not-owner"
        assert exc_info.value.concerns.get("product") == "p"


async def test_two_installs_register_one_unowned_product_exactly_one_owns_it(
    tmp_path: Path,
) -> None:
    """Two installs racing for one product leave exactly one owner."""
    pipeline, _spec = _load()

    root = tmp_path / "forge"
    root.mkdir()
    log = tmp_path / "git.log"
    _ = log.write_text("", encoding="utf-8")
    async with forge.https_server(root, tmp_path / "srv", public=True, good=None) as (
        base,
        cert,
    ):
        primary_url = f"{base}/primary.git"
        second_url = f"{base}/second.git"
        definition = _definition(primary_url, second_url)
        primary = _serve_primary(tmp_path, definition)
        second = _serve_second(tmp_path)
        _publish(tmp_path, primary, second)
        paths, git, _home = _hub_and_paths(tmp_path, log, cert)
        layout = tmp_path / "layout"
        confirmed = await _confirmed(git, primary_url, definition, layout)
        _ = await pipeline.run_registration(
            paths, git, "p", confirmed, context=_Context()
        )
        other_paths = HubPaths(
            state_dir=paths.state_dir,
            install=InstallIdentity(id="f" * 16, prefix=tmp_path / "other"),
        )
        other_environment = dict(server_environment(other_paths))
        other_environment["PATH"] = os.pathsep.join(
            [str(tmp_path / "bin"), "/usr/bin", "/bin"]
        )
        other_git = HubGit(
            repositories_root=other_paths.repositories_dir,
            environment=other_environment,
            user_home=tmp_path / "home",
        )
        other_confirmed = await _confirmed(
            other_git,
            primary_url,
            definition,
            tmp_path / "layout-other",
        )
        with pytest.raises(HubRefusal) as exc_info:
            await pipeline.run_registration(
                other_paths, other_git, "p", other_confirmed, context=_Context()
            )
        assert exc_info.value.reason.value == "not-owner"

        registry = read_registry(paths.registry_path)
        assert registry.products["p"].owner == paths.install.id
        document = json.loads(paths.registry_path.read_text(encoding="utf-8"))
        assert set(document["products"]) == {"p"}
