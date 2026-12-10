"""hardlink-reuse proof for managed environments.

Stdlib only. Importable on Python >= 3.8: no third-party imports and no
syntax newer than 3.8.

Every install in a managed workspace must prove its payload files share
inodes with the shared uv cache (same device, hardlinked) instead of
silently copying. ``probe_link`` proves the link works before mutation;
``verify_installed_payloads`` proves the payloads after a zero-exit install.
Anything unrecognized fails closed.

CLI (seed use):
    python cache_reuse.py {probe|verify}
        --project-dir P --env-dir E --cache-dir C
exit 0 = passed, or unmanaged (prints "unmanaged: skipped");
exit 2 = CacheReuseFailed or DeclarationRefused.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import errno
import json
import os
import secrets
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

try:
    from finecode_common import env_layout
except ImportError:  # loaded by file path (scripts/fc-env, seed)
    import importlib.util as _ilu

    _spec = _ilu.spec_from_file_location(
        "finecode_common.env_layout",
        Path(__file__).resolve().parent / "env_layout.py",
    )
    if _spec is None or _spec.loader is None:  # pragma: no cover
        raise
    env_layout = _ilu.module_from_spec(_spec)
    sys.modules[_spec.name] = env_layout
    _spec.loader.exec_module(env_layout)

__all__ = [
    "CacheReuseFailed",
    "PayloadReuseReport",
    "ReuseCondition",
    "probe_link",
    "verify_installed_payloads",
]

ReuseCondition = Literal[
    "cache-dir-missing",
    "link-probe-failed",
    "link-probe-not-shared",
    "payload-copied",
    "cache-entry-not-found",
]


class CacheReuseFailed(Exception):
    def __init__(self, condition: ReuseCondition, env_dir: Path, message: str) -> None:
        super().__init__(message)
        self.condition = condition
        self.env_dir = env_dir
        self.message = message


@dataclass(frozen=True)
class PayloadReuseReport:
    checked_distributions: int
    checked_files: int


def _identity(path: Path) -> tuple[int, int]:
    st = path.stat()
    return (st.st_dev, st.st_ino)


def _errno_name(exc: OSError) -> str:
    code = exc.errno
    if isinstance(code, int):
        return errno.errorcode.get(code, str(code))
    return str(code)


def _require_cache_dir(cache_dir: Path, env_dir: Path) -> None:
    try:
        is_dir = cache_dir.is_dir()
    except OSError:
        is_dir = False
    if not is_dir:
        raise CacheReuseFailed(
            "cache-dir-missing",
            env_dir,
            f"uv cache directory {cache_dir} is missing for env {env_dir}; "
            "refusing a copy install (condition cache-dir-missing)",
        )


def probe_link(cache_dir: Path, env_dir: Path) -> None:
    """Prove ``env_dir`` accepts hardlinks to ``cache_dir`` before mutation.

    Creates a scratch file in the cache, links it into the env and requires
    identical ``(st_dev, st_ino)``. Both scratch files are removed in every
    outcome.
    """
    _require_cache_dir(cache_dir, env_dir)
    token = f".finecode-link-probe-{os.getpid()}-{secrets.token_hex(8)}"
    src = cache_dir / token
    dst = Path(env_dir) / token
    try:
        try:
            _ = src.write_bytes(b"finecode-link-probe")
        except OSError as exc:
            name = _errno_name(exc)
            raise CacheReuseFailed(
                "link-probe-failed",
                env_dir,
                f"cannot write probe file in cache {cache_dir} for env "
                f"{env_dir}: {name} (condition link-probe-failed)",
            ) from exc
        try:
            os.link(src, dst)
        except OSError as exc:
            name = _errno_name(exc)
            raise CacheReuseFailed(
                "link-probe-failed",
                env_dir,
                f"cannot hardlink {src} into env {env_dir}: {name} "
                "(condition link-probe-failed)",
            ) from exc
        if _identity(src) != _identity(dst):
            raise CacheReuseFailed(
                "link-probe-not-shared",
                env_dir,
                f"probe link {dst} does not share identity with cache file "
                f"{src} (condition link-probe-not-shared)",
            )
    finally:
        for scratch in (dst, src):
            with contextlib.suppress(OSError):
                os.unlink(scratch)


_EXCLUDED_NAMES = frozenset(
    [
        "RECORD",
        "INSTALLER",
        "REQUESTED",
        "direct_url.json",
        # uv-written cache bookkeeping, same class as INSTALLER/REQUESTED:
        # generated at install time, never wheel payload. uv_build.json
        # records the config_settings of a distribution uv built from source.
        "uv_cache.json",
        "uv_build.json",
    ]
)
_BIN_DIRS = frozenset(["bin", "Scripts"])


def _payload_paths(record_text: str) -> list[str]:
    paths: list[str] = []
    for row in csv.reader(record_text.splitlines()):
        if not row:
            continue
        rel = row[0].strip()
        if not rel:
            continue
        if rel.endswith(".pyc"):
            continue
        first = rel.split("/", 1)[0].split("\\", 1)[0]
        if first in _BIN_DIRS:
            continue
        # Paths escaping site-packages (``../../../bin/tool``) are console
        # scripts and other installer-written files: uv generates them, so
        # they never share an inode with the cache and have no archive twin.
        if first == "..":
            continue
        if rel.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] in _EXCLUDED_NAMES:
            continue
        if rel.endswith("/"):
            continue
        paths.append(rel)
    return paths


def _site_packages_dirs(env_dir: Path) -> list[Path]:
    candidates = list(env_dir.glob("lib/python*/site-packages"))
    candidates.extend(env_dir.glob("lib/site-packages"))
    candidates.append(env_dir / "Lib" / "site-packages")
    return [c for c in candidates if c.is_dir()]


def _is_editable(dist_info: Path) -> bool:
    try:
        text = (dist_info / "direct_url.json").read_text(encoding="utf-8")
    except OSError:
        return False
    try:
        data = json.loads(text)
    except ValueError:
        return False
    dir_info: object = data.get("dir_info", {}) if isinstance(data, dict) else {}
    return isinstance(dir_info, dict) and dir_info.get("editable", False) is True


class _ArchiveIndex:
    """Which dist-info names each entry of one ``archive-v0`` holds.

    Opening every entry costs seconds per hundred thousand, and a long-lived
    cache holds hundreds of thousands, while listing the top level alone is
    cheap. uv never changes an archive entry after unpacking it, so an entry
    is opened once per process; each refresh lists the top level, opens only
    entries not seen before and forgets entries no longer listed.
    """

    def __init__(self) -> None:
        self._dist_infos: dict[str, tuple[str, ...]] = {}

    def refresh(self, archive_root: Path) -> None:
        with os.scandir(archive_root) as entries:
            listed = {entry.name: entry.path for entry in entries}
        for name in self._dist_infos.keys() - listed.keys():
            del self._dist_infos[name]
        for name, path in listed.items():
            if name in self._dist_infos:
                continue
            try:
                children = os.scandir(path)
            except OSError:
                continue
            with children:
                self._dist_infos[name] = tuple(
                    child.name
                    for child in children
                    if child.name.endswith(".dist-info")
                )

    def entries_holding(
        self, archive_root: Path, dist_info_names: set[str]
    ) -> dict[str, list[Path]]:
        index: dict[str, list[Path]] = {}
        for name, dist_infos in self._dist_infos.items():
            for dist_info in dist_infos:
                if dist_info in dist_info_names:
                    index.setdefault(dist_info, []).append(archive_root / name)
        return index


_ARCHIVE_INDEXES: dict[str, _ArchiveIndex] = {}
_ARCHIVE_INDEXES_LOCK = threading.Lock()


def _index_archive_entries(
    cache_dir: Path, dist_info_names: set[str]
) -> dict[str, list[Path]]:
    """Map each wanted dist-info name to every uv archive entry holding it.

    uv unpacks each wheel under ``<cache>/archive-v0/<id>/``, mirroring
    site-packages, so the entries are found by scanning one level. The same
    distribution can be unpacked more than once (re-downloads, other
    indexes, a cache shared across envs), and an env is linked to exactly
    one of them, so callers must accept a match against any. The scan is
    kept per process (see `_ArchiveIndex`). A name with no entry fails
    closed at the call site.
    """
    if not dist_info_names:
        return {}
    archive_root = cache_dir / "archive-v0"
    with _ARCHIVE_INDEXES_LOCK:
        archive_index = _ARCHIVE_INDEXES.setdefault(
            os.path.realpath(archive_root), _ArchiveIndex()
        )
        try:
            archive_index.refresh(archive_root)
        except OSError:
            return {}
        index = archive_index.entries_holding(archive_root, dist_info_names)
    for found in index.values():
        found.sort()
    return index


def _shares_inode(candidates: list[Path], identity: tuple[int, int]) -> bool:
    for candidate in candidates:
        try:
            if _identity(candidate) == identity:
                return True
        except OSError:
            continue
    return False


def verify_installed_payloads(cache_dir: Path, env_dir: Path) -> PayloadReuseReport:
    """Prove every installed payload shares an inode with the uv cache.

    For every non-editable distribution in the env's site-packages, at least
    one RECORD-listed payload file must share ``(st_dev, st_ino)`` with a file
    under one of the cache's archive entries for that distribution. A file
    with a single link was copied; a missing entry fails closed.
    """
    _require_cache_dir(cache_dir, env_dir)
    env_path = Path(env_dir)
    checked_distributions = 0
    checked_files = 0
    to_check: list[tuple[Path, Path]] = []
    for site_packages in _site_packages_dirs(env_path):
        try:
            dist_infos = sorted(
                p
                for p in site_packages.iterdir()
                if p.name.endswith(".dist-info") and p.is_dir()
            )
        except OSError:
            continue
        to_check.extend((site_packages, d) for d in dist_infos if not _is_editable(d))
    index = _index_archive_entries(cache_dir, {d.name for _, d in to_check})
    for site_packages, dist_info in to_check:
        checked_distributions += 1
        try:
            record_text = (dist_info / "RECORD").read_text(encoding="utf-8")
        except OSError:
            raise CacheReuseFailed(
                "cache-entry-not-found",
                env_path,
                f"distribution {dist_info.name} in env {env_path} has no "
                f"RECORD; cannot prove cache reuse (condition "
                f"cache-entry-not-found)",
            ) from None
        archives = index.get(dist_info.name, [])
        if not archives:
            raise CacheReuseFailed(
                "cache-entry-not-found",
                env_path,
                f"distribution {dist_info.name} in env {env_path} has no "
                f"entry in uv cache {cache_dir} (condition "
                f"cache-entry-not-found)",
            )
        for rel in _payload_paths(record_text):
            installed = site_packages / rel
            try:
                installed_stat = installed.stat()
            except OSError:
                continue
            if installed_stat.st_nlink == 1:
                raise CacheReuseFailed(
                    "payload-copied",
                    env_path,
                    f"payload {installed} in env {env_path} has a single "
                    f"link; it was copied, not hardlinked from cache "
                    f"{cache_dir} (condition payload-copied)",
                )
            candidates = [archive / rel for archive in archives]
            same = _shares_inode(
                candidates, (installed_stat.st_dev, installed_stat.st_ino)
            )
            if not same:
                raise CacheReuseFailed(
                    "cache-entry-not-found",
                    env_path,
                    f"payload {installed} in env {env_path} shares no "
                    f"inode with any cache entry "
                    f"{', '.join(str(c) for c in candidates)} "
                    f"(condition cache-entry-not-found)",
                )
            checked_files += 1
    return PayloadReuseReport(
        checked_distributions=checked_distributions,
        checked_files=checked_files,
    )


def _run_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="cache_reuse")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("probe", "verify"):
        cmd = sub.add_parser(name)
        _ = cmd.add_argument("--project-dir", required=True)
        _ = cmd.add_argument("--env-dir", required=True)
        _ = cmd.add_argument("--cache-dir", required=True)
    args = parser.parse_args(argv)
    try:
        layout = env_layout.find_layout(Path(args.project_dir))
    except env_layout.DeclarationRefused as exc:
        print(f"cache_reuse: {exc.case}: {exc.message}", file=sys.stderr)
        return 2
    if layout is None:
        print("unmanaged: skipped")
        return 0
    try:
        if args.command == "probe":
            probe_link(Path(args.cache_dir), Path(args.env_dir))
        else:
            report = verify_installed_payloads(Path(args.cache_dir), Path(args.env_dir))
            print(
                f"verified {report.checked_distributions} distributions, "
                f"{report.checked_files} files share inodes with the cache"
            )
    except CacheReuseFailed as exc:
        print(f"cache_reuse: {exc.condition}: {exc.message}", file=sys.stderr)
        return 2
    print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(_run_cli(sys.argv[1:]))
