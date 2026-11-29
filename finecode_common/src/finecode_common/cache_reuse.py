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
        # generated at install time, never wheel payload.
        "uv_cache.json",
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


def _archive_dir_for(cache_dir: Path, dist_info_name: str) -> Path | None:
    """Find the uv archive entry holding this distribution, if recognizable.

    uv unpacks each wheel under ``<cache>/archive-v0/<id>/``, mirroring
    site-packages, so the entry holding ``dist_info_name`` is found by
    scanning one level. Anything else fails closed at the call site.
    """
    archive = cache_dir / "archive-v0"
    try:
        entries = list(archive.iterdir())
    except OSError:
        return None
    for entry in entries:
        try:
            if (entry / dist_info_name).is_dir():
                return entry
        except OSError:
            continue
    return None


def verify_installed_payloads(cache_dir: Path, env_dir: Path) -> PayloadReuseReport:
    """Prove every installed payload shares an inode with the uv cache.

    For every non-editable distribution in the env's site-packages, at least
    one RECORD-listed payload file must share ``(st_dev, st_ino)`` with a file
    under the cache's archive entry for that distribution. A file with a
    single link was copied; a missing entry fails closed.
    """
    _require_cache_dir(cache_dir, env_dir)
    env_path = Path(env_dir)
    checked_distributions = 0
    checked_files = 0
    for site_packages in _site_packages_dirs(env_path):
        try:
            dist_infos = sorted(
                p
                for p in site_packages.iterdir()
                if p.name.endswith(".dist-info") and p.is_dir()
            )
        except OSError:
            continue
        for dist_info in dist_infos:
            if _is_editable(dist_info):
                continue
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
            archive = _archive_dir_for(cache_dir, dist_info.name)
            if archive is None:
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
                candidate = archive / rel
                try:
                    same = _identity(candidate) == (
                        installed_stat.st_dev,
                        installed_stat.st_ino,
                    )
                except OSError:
                    same = False
                if not same:
                    raise CacheReuseFailed(
                        "cache-entry-not-found",
                        env_path,
                        f"payload {installed} in env {env_path} shares no "
                        f"inode with cache entry {candidate} "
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
