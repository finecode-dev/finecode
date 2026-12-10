"""Hardlink-reuse proof: same-device passes, copies and gaps fail closed.

Installing into a managed environment must leave payload files sharing
inodes with the shared uv cache. A copied file or a cache entry that cannot
be found fails the install instead of silently degrading to a copy, and a
cross-device cache refuses before anything is installed.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

import finecode_common
from finecode_common import cache_reuse
from finecode_common.cache_reuse import (
    CacheReuseFailed,
    probe_link,
    verify_installed_payloads,
)


def _make_managed_source(tmp_path: Path) -> Path:
    """Minimal S1 declaration (local: the finecode_common env cannot
    import the shared `tests.managed_fixtures` helpers)."""
    wrapper = tmp_path / "L" / "finecode" / "ws"
    source = wrapper / "source"
    (source / ".git" / "finecode").mkdir(parents=True)
    (wrapper / "finecode-layout.toml").write_text(
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{wrapper.resolve().as_posix()}"\n',
        encoding="utf-8",
    )
    (source / ".git" / "finecode" / "managed-workspace.toml").write_text(
        'format_version = 1\nlayout_file = "../finecode-layout.toml"\n',
        encoding="utf-8",
    )
    return source


def _make_flag_only(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    flag = source / ".git" / "finecode" / "managed-workspace.toml"
    flag.parent.mkdir(parents=True)
    flag.write_text("format_version = 1\nlayout_file = 'x.toml'\n", encoding="utf-8")
    return source


def _write(path: Path, data: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _make_fake_install(
    tmp_path: Path, *, dist: str = "pkg-1.0.dist-info", link: bool = True
) -> tuple[Path, Path]:
    """A fake uv cache entry plus an env whose payload is linked or copied."""
    cache = tmp_path / "cache"
    archive_file = cache / "archive-v0" / "ab12" / "pkg" / "__init__.py"
    _write(archive_file, b"payload")
    (cache / "archive-v0" / "ab12" / dist).mkdir(parents=True)
    (cache / "archive-v0" / "ab12" / dist / "METADATA").write_text(
        "Name: pkg\nVersion: 1.0\n", encoding="utf-8"
    )
    record = "pkg/__init__.py,,\n"
    (cache / "archive-v0" / "ab12" / dist / "RECORD").write_text(
        record, encoding="utf-8"
    )

    env = tmp_path / "env"
    site = env / "lib" / "python3.11" / "site-packages"
    installed = site / "pkg" / "__init__.py"
    if link:
        _write(site / "pkg" / "__init__.py")
        os.unlink(site / "pkg" / "__init__.py")
        os.link(archive_file, site / "pkg" / "__init__.py")
    else:
        _write(installed, b"payload")
    (site / dist).mkdir(parents=True)
    (site / dist / "METADATA").write_text("Name: pkg\nVersion: 1.0\n", encoding="utf-8")
    (site / dist / "RECORD").write_text(record, encoding="utf-8")
    return cache, env


def test_probe_and_verify_pass_and_share_inodes(tmp_path: Path) -> None:
    """Linked payloads pass the probe and verify with shared inodes."""
    cache, env = _make_fake_install(tmp_path, link=True)

    probe_link(cache, env)
    report = verify_installed_payloads(cache, env)

    assert report.checked_distributions == 1
    assert report.checked_files == 1
    assert not list(cache.glob(".finecode-link-probe-*"))
    assert not list(env.glob(".finecode-link-probe-*"))


def test_verify_copied_payload_fails(tmp_path: Path) -> None:
    """A single-link payload was copied, not hardlinked: payload-copied."""
    cache, env = _make_fake_install(tmp_path, link=False)

    with pytest.raises(CacheReuseFailed) as exc_info:
        verify_installed_payloads(cache, env)

    assert exc_info.value.condition == "payload-copied"
    assert str(env) in exc_info.value.message


@pytest.mark.parametrize("name", ["uv_cache.json", "uv_build.json"])
def test_uv_written_dist_info_files_are_not_payload(
    tmp_path: Path, name: str
) -> None:
    """uv writes these into an installed dist-info and lists them in RECORD.

    They are generated at install time (``uv_build.json`` holds the build's
    ``config_settings``), so they have one link and no cache twin.
    """
    cache, env = _make_fake_install(tmp_path, link=True)
    dist_info = env / "lib" / "python3.11" / "site-packages" / "pkg-1.0.dist-info"
    (dist_info / name).write_text("{}", encoding="utf-8")
    (dist_info / "RECORD").write_text(
        f"pkg/__init__.py,,\npkg-1.0.dist-info/{name},,\n", encoding="utf-8"
    )

    report = verify_installed_payloads(cache, env)

    assert report.checked_files == 1


def test_verify_missing_cache_entry_fails_closed(tmp_path: Path) -> None:
    """A distribution with no cache entry fails as cache-entry-not-found."""
    cache, env = _make_fake_install(tmp_path, link=True)
    shutil.rmtree(cache / "archive-v0" / "ab12" / "pkg-1.0.dist-info")

    with pytest.raises(CacheReuseFailed) as exc_info:
        verify_installed_payloads(cache, env)

    assert exc_info.value.condition == "cache-entry-not-found"


def test_verify_passes_when_dist_has_several_cache_entries(tmp_path: Path) -> None:
    """uv may unpack one distribution into several archive entries; the env
    is linked to one of them, which must pass even if another sorts first."""
    cache, env = _make_fake_install(tmp_path, link=True)
    decoy = cache / "archive-v0" / "0000"
    _write(decoy / "pkg" / "__init__.py", b"payload")
    (decoy / "pkg-1.0.dist-info").mkdir(parents=True)

    report = verify_installed_payloads(cache, env)

    assert report.checked_files == 1


def _link_second_dist(tmp_path: Path, cache: Path, entry: str, dist: str) -> Path:
    """Add archive entry `entry` holding `dist` and an env linked to it."""
    package = dist.split("-", 1)[0]
    archive_file = cache / "archive-v0" / entry / package / "__init__.py"
    _write(archive_file, b"other payload")
    record = f"{package}/__init__.py,,\n"
    (cache / "archive-v0" / entry / dist).mkdir(parents=True)
    _ = (cache / "archive-v0" / entry / dist / "RECORD").write_text(
        record, encoding="utf-8"
    )
    env = tmp_path / f"env-{package}"
    site = env / "lib" / "python3.11" / "site-packages"
    (site / package).mkdir(parents=True)
    os.link(archive_file, site / package / "__init__.py")
    (site / dist).mkdir(parents=True)
    _ = (site / dist / "RECORD").write_text(record, encoding="utf-8")
    return env


def test_verify_opens_only_archive_entries_not_seen_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long-lived cache holds hundreds of thousands of archive entries;
    re-opening each one for every env made preparing a workspace's envs
    exceed its timeout. A later verify in the same process opens only the
    entries added since, and still finds them."""
    cache, env = _make_fake_install(tmp_path, link=True)
    for n in range(20):
        _write(cache / "archive-v0" / f"decoy{n:02d}" / "x" / "y.py")
    _ = verify_installed_payloads(cache, env)
    second_env = _link_second_dist(tmp_path, cache, "cd34", "other-2.0.dist-info")
    archive_root = os.path.realpath(cache / "archive-v0")
    opened: list[str] = []
    real_scandir = os.scandir

    def counting_scandir(path: object = ".") -> object:
        text = os.path.realpath(os.fspath(path))  # type: ignore[arg-type]
        if os.path.dirname(text) == archive_root:
            opened.append(os.path.basename(text))
        return real_scandir(path)  # type: ignore[arg-type]

    monkeypatch.setattr(cache_reuse.os, "scandir", counting_scandir)

    report = verify_installed_payloads(cache, second_env)

    assert report.checked_files == 1
    assert opened == ["cd34"]


def test_verify_sees_archive_entries_removed_after_an_earlier_verify(
    tmp_path: Path,
) -> None:
    """An entry deleted from the cache (`uv cache prune`) after an earlier
    verify is not reported as a match: its env fails closed."""
    cache, env = _make_fake_install(tmp_path, link=True)
    _ = verify_installed_payloads(cache, env)
    shutil.rmtree(cache / "archive-v0" / "ab12")

    with pytest.raises(CacheReuseFailed) as exc_info:
        _ = verify_installed_payloads(cache, env)

    assert exc_info.value.condition == "cache-entry-not-found"
    assert "has no entry in uv cache" in exc_info.value.message


def test_verify_skips_files_outside_site_packages(tmp_path: Path) -> None:
    """Console scripts recorded as ``../../../bin/x`` are installer-written
    copies, not cache payloads, and are not checked."""
    cache, env = _make_fake_install(tmp_path, link=True)
    _write(env / "bin" / "tool", b"#!python")
    site = env / "lib" / "python3.11" / "site-packages"
    record = site / "pkg-1.0.dist-info" / "RECORD"
    record.write_text("pkg/__init__.py,,\n../../../bin/tool,,\n", encoding="utf-8")

    report = verify_installed_payloads(cache, env)

    assert report.checked_files == 1


def test_probe_missing_cache_dir_fails(tmp_path: Path) -> None:
    """A missing cache directory refuses before anything is installed."""
    with pytest.raises(CacheReuseFailed) as exc_info:
        probe_link(tmp_path / "no-cache", tmp_path / "env")

    assert exc_info.value.condition == "cache-dir-missing"


def test_probe_cross_device_fails_with_errno_name(tmp_path: Path) -> None:
    """A cache on another device refuses naming EXDEV (skipped when same)."""
    repo_root = Path(finecode_common.__file__).resolve().parents[3]
    if os.stat(repo_root).st_dev == os.stat(tmp_path).st_dev:
        pytest.skip("checkout and tmp share a device")
    holder = Path(tempfile.mkdtemp(dir=repo_root, prefix=".probe-cache-"))
    try:
        env = tmp_path / "env"
        env.mkdir()
        with pytest.raises(CacheReuseFailed) as exc_info:
            probe_link(holder, env)
    finally:
        shutil.rmtree(holder, ignore_errors=True)

    assert exc_info.value.condition == "link-probe-failed"
    assert "EXDEV" in exc_info.value.message


def test_editable_distributions_are_skipped(tmp_path: Path) -> None:
    """Editable installs have no cache payload to prove: they are skipped."""
    cache, env = _make_fake_install(tmp_path, link=True)
    site = env / "lib" / "python3.11" / "site-packages"
    (site / "pkg-1.0.dist-info" / "direct_url.json").write_text(
        '{"dir_info": {"editable": true}, "url": "file:///src/pkg"}',
        encoding="utf-8",
    )

    report = verify_installed_payloads(cache, env)

    assert report.checked_distributions == 0
    assert report.checked_files == 0


def test_cli_probe_unmanaged_skips(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a declaration the CLI skips with exit 0."""
    code = cache_reuse._run_cli(
        [
            "probe",
            "--project-dir",
            str(tmp_path),
            "--env-dir",
            str(tmp_path / "env"),
            "--cache-dir",
            str(tmp_path / "cache"),
        ]
    )
    assert code == 0
    assert "unmanaged: skipped" in capsys.readouterr().out


def test_cli_refusal_exits_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A broken declaration exits 2 naming the case."""
    source = _make_flag_only(tmp_path)
    code = cache_reuse._run_cli(
        [
            "verify",
            "--project-dir",
            str(source),
            "--env-dir",
            str(source / "env"),
            "--cache-dir",
            str(source / "cache"),
        ]
    )
    assert code == 2
    assert "flag-without-layout" in capsys.readouterr().err


def test_cli_verify_managed_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A managed declaration on one device verifies with exit 0."""
    source = _make_managed_source(tmp_path)
    cache, env = _make_fake_install(tmp_path, link=True)
    code = cache_reuse._run_cli(
        [
            "verify",
            "--project-dir",
            str(source),
            "--env-dir",
            str(env),
            "--cache-dir",
            str(cache),
        ]
    )
    assert code == 0
    assert "share inodes" in capsys.readouterr().out
