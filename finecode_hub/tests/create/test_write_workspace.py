"""Writing a new workspace's files after its wrapper (Tasks 5w.9b, 5w.9c)."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path, PurePosixPath

from finecode_hub.create.confine import DirIdentity
from finecode_hub.create.supply import SuppliedLayer
from finecode_hub.create.wrapper import MadeWrapper, WrittenWorkspace, write_workspace
from finecode_hub.gitsafe.limits import Budget
from finecode_hub.gitsafe.repository import PathMapping
from finecode_hub.gitsafe.urls import parse_remote_url
from finecode_hub.products.definition import ProductDefinition, parse_definition
from finecode_hub.products.records import (
    ProductData,
    Source,
    SourceKind,
    StoreRecord,
    StoreStatus,
)
from tests.support import forge


def _bare_store(tmp_path: Path, name: str) -> Path:
    repo = forge.init_repo(tmp_path / f"work-{name}")
    _ = (repo / "a.txt").write_bytes(b"a\n")
    _ = forge.git(repo, "add", "-A")
    _ = forge.git(repo, "commit", "-q", "-m", "first")
    store = tmp_path / name
    _ = forge.git(tmp_path, "clone", "-q", "--bare", str(repo), str(store))
    return store


def _definition(text: str) -> ProductDefinition:
    return parse_definition(text.encode())


def _data(
    *,
    layout: Path,
    definition: ProductDefinition,
    stores: tuple[StoreRecord, ...],
) -> ProductData:
    return ProductData(
        format=1,
        product="p",
        layout_root=layout,
        source=Source(
            kind=SourceKind.FETCHED,
            url="git@example.com:a/b.git",
            path=None,
            ref=None,
        ),
        commit="0" * 40,
        definition_digest="0" * 64,
        definition=definition,
        credentials=(),
        templates_host_dir=None,
        stores=stores,
        registered_at="2026-12-18T00:00:00+00:00",
        updated_at="2026-12-18T00:00:00+00:00",
    )


def _store(path: str, store: Path | None, *, optional: bool = False) -> StoreRecord:
    status = StoreStatus.PLACED if store is not None else StoreStatus.MISSING
    return StoreRecord(
        path=PurePosixPath(path),
        url=parse_remote_url("git@example.com:a/b.git"),
        optional=optional,
        status=status,
        reason=None if store is not None else "optional repository has no store",
        store=store,
        tips=None,
    )


def _made(wrapper: Path) -> MadeWrapper:
    _ = wrapper.mkdir(parents=True, exist_ok=True)
    entry = os.stat(wrapper)
    return MadeWrapper(
        wrapper=wrapper,
        identity=DirIdentity(device=entry.st_dev, inode=entry.st_ino),
    )


def _primary_definition() -> ProductDefinition:
    return _definition(
        """
format = 1
[[repositories]]
path = "."
url = "git@example.com:a/b.git"
[[repositories]]
path = "extensions/x"
url = "git@example.com:a/b.git"
[[repositories]]
path = "opt"
url = "git@example.com:a/b.git"
optional = true
[container]
image = "img"
"""
    )


def _snapshot(root: Path) -> dict[str, tuple[str, bytes]]:
    seen: dict[str, tuple[str, bytes]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(dirnames + filenames):
            path = Path(dirpath) / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                seen[relative] = ("link", os.readlink(path).encode())
            elif path.is_dir():
                seen[relative] = ("dir", b"")
            else:
                seen[relative] = ("file", path.read_bytes())
    return seen


def test_declaration_names_the_wrapper_as_the_container_sees_it(tmp_path: Path) -> None:
    """The declaration's `mounted_at` is the inside path of the wrapper.

    A workspace written for a container whose layout mount differs from
    the host path declares the path processes inside will see; with the
    identity mapping the host layout reader accepts the declaration.
    """
    layout = tmp_path / "L"
    store = _bare_store(tmp_path, "primary.git")
    definition = _definition(
        """
format = 1
[[repositories]]
path = "."
url = "git@example.com:a/b.git"
[container]
image = "img"
"""
    )
    data = _data(layout=layout, definition=definition, stores=(_store(".", store),))
    wrapper = layout / "p" / "w"
    made = _made(wrapper)
    view = PathMapping(inside=PurePosixPath("/workspaces/L"), host=layout)
    _ = write_workspace(
        made,
        data=data,
        workspace="w",
        layer=SuppliedLayer(host_dir=None, files=()),
        view=view,
        budget=Budget(60.0),
    )
    declaration = tomllib.loads(
        (wrapper / "finecode-layout.toml").read_text(encoding="utf-8")
    )
    assert declaration == {
        "format_version": 1,
        "source_root": "source",
        "envs_root": "envs",
        "mounted_at": "/workspaces/L/p/w",
    }

    from finecode_common.env_layout import find_layout  # noqa: PLC0415

    identity = PathMapping(inside=PurePosixPath(str(layout)), host=layout)
    other = _made(layout / "p" / "other")
    _ = write_workspace(
        other,
        data=data,
        workspace="other",
        layer=SuppliedLayer(host_dir=None, files=()),
        view=identity,
        budget=Budget(60.0),
    )
    found = find_layout(other.wrapper / "source")
    assert found is not None
    assert found.source_root == (other.wrapper / "source").resolve()


def test_clone_set_is_the_stored_repositories_and_lacking_ones_are_named(
    tmp_path: Path,
) -> None:
    """Only repositories with a store get a clone; the rest are named lacking.

    An optional repository without a store is written nowhere, and the
    result names it so a later sync can settle it.
    """
    layout = tmp_path / "L"
    primary = _bare_store(tmp_path, "primary.git")
    nested = _bare_store(tmp_path, "nested.git")
    definition = _primary_definition()
    data = _data(
        layout=layout,
        definition=definition,
        stores=(
            _store(".", primary),
            _store("extensions/x", nested),
            _store("opt", None, optional=True),
        ),
    )
    made = _made(layout / "p" / "w")
    view = PathMapping(inside=PurePosixPath(str(layout)), host=layout)
    written = write_workspace(
        made,
        data=data,
        workspace="w",
        layer=SuppliedLayer(host_dir=None, files=()),
        view=view,
        budget=Budget(60.0),
    )
    assert [clone.path.as_posix() for clone in written.clones] == [".", "extensions/x"]
    assert written.lacking == (PurePosixPath("opt"),)
    assert (made.wrapper / "source" / ".git" / "config").is_file()
    assert (made.wrapper / "source" / "extensions" / "x" / ".git" / "config").is_file()
    assert not (made.wrapper / "source" / "opt").exists()


def test_nothing_is_written_under_shared_and_planted_links_are_untouched(
    tmp_path: Path,
) -> None:
    """Create writes nothing under `<L>/.shared/`, links there included.

    A symlink planted at a log or lock path under `.shared/` must not be
    followed or replaced: the tree below `.shared/` is byte-identical
    after the write and the link targets outside keep their bytes.
    """
    layout = tmp_path / "L"
    outside = tmp_path / "outside.txt"
    _ = outside.write_bytes(b"outside\n")
    log_link = layout / ".shared" / "logs" / "create" / "w"
    _ = log_link.parent.mkdir(parents=True)
    log_link.symlink_to(outside)
    lock_link = layout / ".shared" / "personal" / "finecode" / ".home-install.lock"
    _ = lock_link.parent.mkdir(parents=True)
    lock_link.symlink_to(outside)
    before = _snapshot(layout / ".shared")

    store = _bare_store(tmp_path, "primary.git")
    definition = _definition(
        """
format = 1
[[repositories]]
path = "."
url = "git@example.com:a/b.git"
[container]
image = "img"
"""
    )
    data = _data(layout=layout, definition=definition, stores=(_store(".", store),))
    made = _made(layout / "p" / "w")
    view = PathMapping(inside=PurePosixPath(str(layout)), host=layout)
    _ = write_workspace(
        made,
        data=data,
        workspace="w",
        layer=SuppliedLayer(host_dir=None, files=()),
        view=view,
        budget=Budget(60.0),
    )
    assert _snapshot(layout / ".shared") == before
    assert outside.read_bytes() == b"outside\n"


def test_planted_shared_templates_and_completeness_change_nothing(
    tmp_path: Path,
) -> None:
    """Nothing planted under `.shared/` supplies a new workspace.

    Files a previous tool left below `<L>/.shared/personal/...` are not
    a source for the written declaration or clone configuration: with
    them planted, the written bytes are the same as without them.
    """
    layout = tmp_path / "L"
    planted = layout / ".shared" / "personal" / "finecode" / "templates" / "source"
    _ = planted.mkdir(parents=True)
    _ = (planted / ".env").write_bytes(b"planted\n")
    completeness = layout / ".shared" / "personal" / "finecode" / "complete.json"
    _ = completeness.write_bytes(b"{}")

    store = _bare_store(tmp_path, "primary.git")
    definition = _definition(
        """
format = 1
[[repositories]]
path = "."
url = "git@example.com:a/b.git"
[container]
image = "img"
"""
    )
    data = _data(layout=layout, definition=definition, stores=(_store(".", store),))
    view = PathMapping(inside=PurePosixPath(str(layout)), host=layout)
    clean = _made(layout / "p" / "clean")
    _ = write_workspace(
        clean,
        data=data,
        workspace="clean",
        layer=SuppliedLayer(host_dir=None, files=()),
        view=view,
        budget=Budget(60.0),
    )
    made = _made(layout / "p" / "w")
    _ = write_workspace(
        made,
        data=data,
        workspace="w",
        layer=SuppliedLayer(host_dir=None, files=()),
        view=view,
        budget=Budget(60.0),
    )
    clean_declaration = (clean.wrapper / "finecode-layout.toml").read_bytes()
    made_declaration = (made.wrapper / "finecode-layout.toml").read_bytes()
    assert made_declaration == clean_declaration.replace(b"clean", b"w")
    clean_config = (clean.wrapper / "source" / ".git" / "config").read_bytes()
    made_config = (made.wrapper / "source" / ".git" / "config").read_bytes()
    assert made_config == clean_config.replace(b"clean", b"w")
    assert not (made.wrapper / "source" / ".env").exists()


import json

import pytest

from finecode_hub.create.confine import CreateWriteFailed, WriteFailureCause
from finecode_hub.create.supply import FileList, SuppliedFile


def _layered_definition(extra: str = "") -> ProductDefinition:
    return _definition(
        f"""
format = 1
[[repositories]]
path = "."
url = "git@example.com:a/b.git"
[[repositories]]
path = "opt"
url = "git@example.com:a/b.git"
optional = true
personal_files = [".env", "opt/nested.txt"]
[container]
image = "img"
{extra}
"""
    )


def _only_primary(extra: str = "") -> ProductDefinition:
    return _definition(
        f"""
format = 1
[[repositories]]
path = "."
url = "git@example.com:a/b.git"
{extra}
[container]
image = "img"
"""
    )


def _write(
    tmp_path: Path,
    *,
    definition: ProductDefinition,
    stores: tuple[StoreRecord, ...],
    layer: SuppliedLayer,
    name: str = "w",
) -> tuple[MadeWrapper, WrittenWorkspace]:
    layout = tmp_path / "L"
    data = _data(layout=layout, definition=definition, stores=stores)
    made = _made(layout / "p" / name)
    view = PathMapping(inside=PurePosixPath(str(layout)), host=layout)
    written = write_workspace(
        made,
        data=data,
        workspace=name,
        layer=layer,
        view=view,
        budget=Budget(60.0),
    )
    return made, written


def test_personal_and_home_files_are_written_byte_for_byte(tmp_path: Path) -> None:
    """Listed personal and home files land byte for byte where they belong.

    What the supply check read is what the workspace holds, at the
    source-relative and home-relative paths the definition names.
    """
    store = _bare_store(tmp_path, "primary.git")
    definition = _layered_definition('home_files = [".config/tool.json"]\n')
    layer = SuppliedLayer(
        host_dir=None,
        files=(
            SuppliedFile(
                FileList.PERSONAL, PurePosixPath(".env"), "root", False, b"TOKEN=x\n"
            ),
            SuppliedFile(
                FileList.HOME,
                PurePosixPath(".config/tool.json"),
                "root",
                False,
                b"{}\n",
            ),
        ),
    )
    made, written = _write(
        tmp_path,
        definition=definition,
        stores=(_store(".", store), _store("opt", None, optional=True)),
        layer=layer,
    )
    assert (made.wrapper / "source" / ".env").read_bytes() == b"TOKEN=x\n"
    assert (made.wrapper / "home" / ".config" / "tool.json").read_bytes() == b"{}\n"
    assert dict(written.personal) == {PurePosixPath(".env"): b"TOKEN=x\n"}


def test_personal_file_under_a_lacking_repository_is_not_written(
    tmp_path: Path,
) -> None:
    """A personal file below a repository with no store is skipped, named.

    There is no clone there to hold the file, so the write records it as
    skipped instead of inventing a directory for it.
    """
    store = _bare_store(tmp_path, "primary.git")
    definition = _layered_definition()
    layer = SuppliedLayer(
        host_dir=None,
        files=(
            SuppliedFile(
                FileList.PERSONAL, PurePosixPath(".env"), "root", False, b"a\n"
            ),
            SuppliedFile(
                FileList.PERSONAL,
                PurePosixPath("opt/nested.txt"),
                "root",
                False,
                b"b\n",
            ),
        ),
    )
    made, written = _write(
        tmp_path,
        definition=definition,
        stores=(_store(".", store), _store("opt", None, optional=True)),
        layer=layer,
    )
    assert written.skipped == (PurePosixPath("opt/nested.txt"),)
    assert not (made.wrapper / "source" / "opt").exists()
    assert (made.wrapper / "source" / ".env").read_bytes() == b"a\n"


def test_host_file_rewritten_after_the_check_fails_naming_it(tmp_path: Path) -> None:
    """A host file changed since the supply check fails the write, named.

    The bytes checked are the bytes written: rewriting, removing or
    replacing the host file with a symlink after the check refuses the
    write naming the host file, and nothing outside is touched.
    """
    store = _bare_store(tmp_path, "primary.git")
    definition = _only_primary('personal_files = [".env"]\n')
    host_dir = tmp_path / "host"
    source_dir = host_dir / "source"
    _ = source_dir.mkdir(parents=True)
    target_file = source_dir / ".env"
    _ = target_file.write_bytes(b"checked\n")
    layer = SuppliedLayer(
        host_dir=host_dir,
        files=(
            SuppliedFile(
                FileList.PERSONAL,
                PurePosixPath(".env"),
                str(host_dir),
                True,
                b"checked\n",
            ),
        ),
    )
    stores = (_store(".", store),)

    def rewritten() -> None:
        _ = target_file.write_bytes(b"changed\n")

    def removed() -> None:
        target_file.unlink()

    for name, mutate in (("rewritten", rewritten), ("removed", removed)):
        _ = target_file.write_bytes(b"checked\n")
        mutate()
        with pytest.raises(CreateWriteFailed) as exc_info:
            _ = _write(
                tmp_path,
                definition=definition,
                stores=stores,
                layer=layer,
                name=name,
            )
        assert exc_info.value.cause is WriteFailureCause.FILE_CHANGED
        assert exc_info.value.path == target_file

    outside = tmp_path / "outside.txt"
    _ = outside.write_bytes(b"outside\n")
    _ = target_file.write_bytes(b"checked\n")
    _ = target_file.unlink()
    target_file.symlink_to(outside)
    with pytest.raises(CreateWriteFailed) as exc_info:
        _ = _write(
            tmp_path,
            definition=definition,
            stores=stores,
            layer=layer,
            name="linked",
        )
    assert exc_info.value.cause is WriteFailureCause.FILE_CHANGED
    assert exc_info.value.path == target_file
    assert outside.read_bytes() == b"outside\n"


def test_home_holds_managed_settings_and_pi_directories(tmp_path: Path) -> None:
    """A new home holds both managed settings files and the `.pi` directories.

    With nothing supplied, the assistant settings carry the Hub's managed
    keys alone, naming the paths as the container sees them, and the
    `.pi/agent` directory exists for the agent that starts in it.
    """
    store = _bare_store(tmp_path, "primary.git")
    definition = _only_primary()
    made, _written = _write(
        tmp_path,
        definition=definition,
        stores=(_store(".", store),),
        layer=SuppliedLayer(host_dir=None, files=()),
    )
    claude = json.loads(
        (made.wrapper / "home" / ".claude" / "settings.json").read_text(
            encoding="utf-8"
        )
    )
    layout = tmp_path / "L"
    assert "EnterWorktree" in claude["permissions"]["deny"]
    assert (
        str(layout / ".shared" / "issues")
        in claude["permissions"]["additionalDirectories"]
    )
    codex = tomllib.loads(
        (made.wrapper / "home" / ".codex" / "config.toml").read_text(encoding="utf-8")
    )
    assert codex["features"]["worktrees"] is False
    assert codex["project"]["path"] == str(made.wrapper / "source")
    assert codex["project"]["trust"] is True
    assert (made.wrapper / "home" / ".pi" / "agent").is_dir()


def test_home_file_at_pi_agent_fails_naming_the_path(tmp_path: Path) -> None:
    """A listed home file at `home/.pi/agent` fails naming that path.

    The Hub makes `.pi/agent` as a directory for the agent home before
    home files are written, so a file listed there cannot be written and
    the refusal names the path it collided with.
    """
    store = _bare_store(tmp_path, "primary.git")
    definition = _only_primary('home_files = [".pi/agent"]\n')
    layer = SuppliedLayer(
        host_dir=None,
        files=(
            SuppliedFile(
                FileList.HOME, PurePosixPath(".pi/agent"), "root", False, b"x\n"
            ),
        ),
    )
    with pytest.raises(CreateWriteFailed) as exc_info:
        _ = _write(
            tmp_path,
            definition=definition,
            stores=(_store(".", store),),
            layer=layer,
        )
    assert exc_info.value.path == tmp_path / "L" / "p" / "w" / "home" / ".pi" / "agent"


def test_reconfirmed_template_reaches_only_later_writes(tmp_path: Path) -> None:
    """A layer supplied at a later commit reaches only later writes.

    Re-confirming a product changes what the next create writes; a
    workspace already written keeps the bytes it was made with.
    """
    store = _bare_store(tmp_path, "primary.git")
    definition = _only_primary('personal_files = [".env"]\n')
    stores = (_store(".", store),)

    def layer(data: bytes) -> SuppliedLayer:
        return SuppliedLayer(
            host_dir=None,
            files=(
                SuppliedFile(
                    FileList.PERSONAL, PurePosixPath(".env"), "root", False, data
                ),
            ),
        )

    first, _w1 = _write(
        tmp_path, definition=definition, stores=stores, layer=layer(b"A\n"), name="one"
    )
    second, _w2 = _write(
        tmp_path, definition=definition, stores=stores, layer=layer(b"B\n"), name="two"
    )
    assert (second.wrapper / "source" / ".env").read_bytes() == b"B\n"
    assert (first.wrapper / "source" / ".env").read_bytes() == b"A\n"
