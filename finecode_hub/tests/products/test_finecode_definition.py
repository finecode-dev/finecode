"""FineCode's own product definition at the repository root (Task 4.4)."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from finecode_hub.products.definition import parse_definition

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_finecode_definition_parses_with_its_container_settings() -> None:
    parsed = parse_definition((REPO_ROOT / "finecode-product.toml").read_bytes())
    assert parsed.unknown_keys == ()
    assert parsed.container is not None
    compose = (
        REPO_ROOT / ".devcontainer" / "docker-compose.devcontainer.yml"
    ).read_text(encoding="utf-8")
    image = re.search(r"^\s*image:\s*(\S+)", compose, re.MULTILINE)
    user = re.search(r"^\s*user:\s*(\S+)", compose, re.MULTILINE)
    cap = re.search(r"cap_add:\s*\[([^\]]+)\]", compose)
    assert image is not None and user is not None and cap is not None
    assert parsed.container.image == image.group(1)
    assert parsed.container.user == user.group(1)
    assert [c.value for c in parsed.container.capabilities] == [
        c.strip() for c in cap.group(1).split(",")
    ]


def test_finecode_start_command_sets_the_autostart_variable() -> None:
    parsed = parse_definition((REPO_ROOT / "finecode-product.toml").read_bytes())
    assert parsed.container is not None
    joined = [" ".join(command) for command in parsed.container.start]
    assert any(
        "FINECODE_WM_AUTOSTART=" in text
        and not text.split("FINECODE_WM_AUTOSTART=", 1)[1].startswith((" ", '"', "'0'"))
        and "start-wm-server.sh" in text
        for text in joined
    )


def test_finecode_start_command_sets_the_otlp_endpoint() -> None:
    """FineCode's WM exports to the product's otel stack through its forwarder."""
    parsed = parse_definition((REPO_ROOT / "finecode-product.toml").read_bytes())
    assert parsed.unknown_keys == ()
    assert parsed.container is not None
    joined = [" ".join(command) for command in parsed.container.start]
    assert any(
        "FINECODE_WM_AUTOSTART=1" in text
        and "FINECODE_OTLP_ENDPOINT=http://otel-lgtm:4317" in text
        and "start-wm-server.sh" in text
        for text in joined
    )


def test_finecode_definition_lists_its_personal_layer() -> None:
    """FineCode's definition names its personal files, home files and templates.

    A developer registering FineCode sees exactly the files a new
    workspace receives from the templates: the three personal files in
    the source tree, the two assistant settings files in the home, and
    the one published template directory holding their placeholders.
    """
    parsed = parse_definition((REPO_ROOT / "finecode-product.toml").read_bytes())
    assert parsed.personal_files == (
        PurePosixPath(".env"),
        PurePosixPath("finecode-user.toml"),
        PurePosixPath("finecode-workspace-user.toml"),
    )
    assert parsed.home_files == (
        PurePosixPath(".claude/settings.json"),
        PurePosixPath(".codex/config.toml"),
    )
    assert parsed.templates == (PurePosixPath("templates/personal"),)


def test_finecode_publishes_a_template_for_every_listed_file(tmp_path: Path) -> None:
    """Every file FineCode lists is supplied by its published templates alone.

    Registering or creating from the published templates never needs the
    owner's host directory to satisfy the definition: each listed file
    has a placeholder in `templates/personal` at the same commit.
    """
    import shutil  # noqa: PLC0415

    from finecode_hub.create.roots import ProtectedPaths  # noqa: PLC0415
    from finecode_hub.create.supply import supply_layer  # noqa: PLC0415
    from finecode_hub.gitsafe.limits import Budget  # noqa: PLC0415
    from tests.support import forge  # noqa: PLC0415

    parsed = parse_definition((REPO_ROOT / "finecode-product.toml").read_bytes())
    repo = forge.init_repo(tmp_path / "repo")
    _ = shutil.copyfile(
        REPO_ROOT / "finecode-product.toml", repo / "finecode-product.toml"
    )
    templates = REPO_ROOT / "templates" / "personal"
    if templates.is_dir():
        _ = shutil.copytree(templates, repo / "templates" / "personal")
    _ = forge.git(repo, "add", "-A")
    _ = forge.git(repo, "commit", "-q", "-m", "publish templates")
    commit = forge.git(repo, "rev-parse", "HEAD").decode().strip()
    layer = supply_layer(
        parsed,
        host_dir=None,
        primary_repo=repo / ".git",
        commit=commit,
        protected=ProtectedPaths(
            layout_root=tmp_path / "L",
            state_dir=tmp_path / "state",
            endpoints_root=tmp_path / "endpoints",
        ),
        mountinfo="",
        budget=Budget(60.0),
    )
    listed = {(f.file_list.value, f.path.as_posix()) for f in layer.files}
    assert listed == {
        ("personal_files", ".env"),
        ("personal_files", "finecode-user.toml"),
        ("personal_files", "finecode-workspace-user.toml"),
        ("home_files", ".claude/settings.json"),
        ("home_files", ".codex/config.toml"),
    }
