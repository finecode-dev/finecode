#!/usr/bin/env python3
"""Check a workspace boundary definition from outside it.

Stdlib only; runs with the host's ``python3`` where the repository packages
are not installed. It reads the managed ``devcontainer.json``, merges every
composed file through ``docker compose config``, and prints one JSON boundary
report. It never prints a credential or configuration value: subjects name
mounts, variable names, secrets and script lines only.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Literal, TypedDict

PropertyName = Literal[
    "placement",
    "cache-reuse",
    "recorded-paths",
    "whole-wrappers",
    "home-and-launch-set",
    "network-and-credentials",
    "nesting",
    "unit",
    "platform",
]
CheckName = Literal[
    "wrapper-resolves",
    "recorded-path",
    "wrapper-directories",
    "link-proof",
    "defined-environment",
    "environment-credentials",
    "home-credential-files",
    "installations-record",
    "assistant-home",
    "root-home-mount",
    "wm-environment",
    "nesting-available",
    "definition-mounts",
    "definition-variables",
    "definition-secrets",
    "start-scripts",
]
CheckOutcome = Literal["pass", "fail", "info", "not-run"]


class CheckResult(TypedDict):
    property: PropertyName
    check: CheckName
    workspace: str | None
    outcome: CheckOutcome
    condition: str | None
    subject: str | None
    detail: str


class PlatformDoc(TypedDict):
    system: str
    release: str
    machine: str
    python: str


class DefinitionFileDoc(TypedDict):
    path: str
    sha256: str


class BoundaryReport(TypedDict):
    format_version: Literal[1]
    kind: Literal["inside", "definition"]
    checked_at: str
    platform: PlatformDoc
    layout_root: str | None
    source_revision: str | None
    definition_files: list[DefinitionFileDoc]
    results: list[CheckResult]


CREDENTIAL_EXACT = frozenset(
    [
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "SSH_AUTH_SOCK",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
    ]
)
CREDENTIAL_PREFIXES = ("UV_PUBLISH_", "TWINE_")


def is_credential_name(name: str) -> bool:
    """Name an environment variable that carries a credential (D4.kinds)."""
    if name in CREDENTIAL_EXACT:
        return True
    if name.startswith(CREDENTIAL_PREFIXES):
        return True
    return name.startswith("FINECODE_SERVICE_CONFIG_") and "CREDENTIALS" in name


def _platform_doc() -> PlatformDoc:
    return PlatformDoc(
        system=platform.system(),
        release=platform.release(),
        machine=platform.machine(),
        python=platform.python_version(),
    )


def _now() -> str:
    return (
        datetime.datetime.now(datetime.UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _pass_result(
    prop: PropertyName, check: CheckName, workspace: str | None, detail: str
) -> CheckResult:
    return CheckResult(
        property=prop,
        check=check,
        workspace=workspace,
        outcome="pass",
        condition=None,
        subject=None,
        detail=detail,
    )


def _fail_result(
    prop: PropertyName,
    check: CheckName,
    workspace: str | None,
    condition: str,
    subject: str,
    detail: str,
) -> CheckResult:
    return CheckResult(
        property=prop,
        check=check,
        workspace=workspace,
        outcome="fail",
        condition=condition,
        subject=subject,
        detail=detail,
    )


def _info_result(
    prop: PropertyName,
    check: CheckName,
    workspace: str | None,
    condition: str,
    subject: str,
    detail: str,
) -> CheckResult:
    return CheckResult(
        property=prop,
        check=check,
        workspace=workspace,
        outcome="info",
        condition=condition,
        subject=subject,
        detail=detail,
    )


def _toml_string(text: str, key: str) -> str | None:
    """A one-line TOML string value: basic (``"..."``) or literal (``'...'``)."""
    match = re.search(
        r"(?m)^\s*" + re.escape(key) + r"\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", text
    )
    if match is None:
        return None
    return match.group(1) if match.group(1) is not None else match.group(2)


def _expected_layout_target(source: Path) -> str:
    """The container path of ``<L>`` from the managed declaration.

    Reads the managed flag below ``source`` and the layout file it names,
    then drops the trailing ``/finecode/<ws>`` from ``mounted_at``.
    """
    flag = source / ".git" / "finecode" / "managed-workspace.toml"
    try:
        flag_text = flag.read_text(encoding="utf-8")
    except OSError as exc:
        raise _LayoutUnreadable(f"cannot read {flag}: {exc}") from exc
    layout_name = _toml_string(flag_text, "layout_file")
    if layout_name is None:
        raise _LayoutUnreadable(f"managed flag {flag} names no layout_file")
    try:
        layout_text = (source / layout_name).read_text(encoding="utf-8")
    except OSError as exc:
        raise _LayoutUnreadable(
            f"cannot read layout file {source / layout_name}: {exc}"
        ) from exc
    mounted_at = _toml_string(layout_text, "mounted_at")
    if mounted_at is None:
        raise _LayoutUnreadable(
            f"layout file {source / layout_name} holds no mounted_at"
        )
    parts = mounted_at.rstrip("/").split("/")
    if len(parts) < 3:
        raise _LayoutUnreadable(f"mounted_at {mounted_at} names no wrapper")
    return "/".join(parts[:-2]) or "/"


class _LayoutUnreadable(Exception):
    pass


def _run_compose_config(source: Path, files: list[str]) -> dict[str, object]:
    exe = shutil.which("docker")
    if exe is None:
        raise _ComposeFailed("docker is not on PATH")
    argv = [exe, "compose"]
    for name in files:
        argv.extend(["-f", name])
    argv.extend(["config", "--format", "json"])
    try:
        completed = subprocess.run(
            argv,
            cwd=str(source),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise _ComposeFailed(f"cannot run docker compose: {exc}") from exc
    if completed.returncode != 0:
        first = completed.stderr.splitlines()
        raise _ComposeFailed(first[0] if first else "docker compose config failed")
    try:
        document = json.loads(completed.stdout)
    except ValueError as exc:
        raise _ComposeFailed(f"docker compose config is not JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise _ComposeFailed("docker compose config holds no JSON object")
    return document


class _ComposeFailed(Exception):
    pass


def _environment_names(environment: object) -> list[str]:
    if isinstance(environment, dict):
        return [str(name) for name in environment]
    if isinstance(environment, list):
        names: list[str] = []
        for entry in environment:
            text = str(entry)
            name, _, _ = text.partition("=")
            names.append(name)
        return names
    return []


def _container_home(user: object) -> str | None:
    if not isinstance(user, str) or not user:
        return None
    name, _, _ = user.partition(":")
    if name == "root" or name == "0":
        return "/root"
    return f"/home/{name}"


def _is_within(child: str, parent: str) -> bool:
    return child != parent and child.startswith(parent.rstrip("/") + "/")


def _check_mounts(
    service_name: str,
    service: dict[str, Any],
    expected: str | None,
) -> list[CheckResult]:
    results: list[CheckResult] = []
    if expected is None:
        return results
    volumes = service.get("volumes", [])
    if not isinstance(volumes, list):
        return [
            _fail_result(
                "network-and-credentials",
                "definition-mounts",
                None,
                "extra-mount",
                str(volumes),
                f"service {service_name} volumes are not a list",
            )
        ]
    home = _container_home(service.get("user"))
    binds = 0
    for volume in volumes:
        if not isinstance(volume, dict):
            results.append(
                _fail_result(
                    "network-and-credentials",
                    "definition-mounts",
                    None,
                    "extra-mount",
                    str(volume),
                    f"service {service_name} holds a non-object volume",
                )
            )
            continue
        vtype = volume.get("type")
        vsource = volume.get("source")
        vtarget = volume.get("target")
        subject = f"{vtype}:{vsource}->{vtarget}"
        if vtype == "bind" and vtarget == expected:
            binds += 1
            if binds > 1:
                results.append(
                    _fail_result(
                        "network-and-credentials",
                        "definition-mounts",
                        None,
                        "extra-mount",
                        subject,
                        f"service {service_name} binds the layout more than once",
                    )
                )
            continue
        if (
            isinstance(vtarget, str)
            and home is not None
            and (vtarget == home or _is_within(vtarget, home))
        ):
            results.append(
                _fail_result(
                    "network-and-credentials",
                    "definition-mounts",
                    None,
                    "root-home-mount",
                    subject,
                    f"service {service_name} mounts under the container home",
                )
            )
            continue
        if (
            isinstance(vtarget, str)
            and home is None
            and (vtarget == "/home" or vtarget.startswith("/home/"))
        ):
            results.append(
                _fail_result(
                    "network-and-credentials",
                    "definition-mounts",
                    None,
                    "user-unknown",
                    subject,
                    f"service {service_name} mounts under /home with no user",
                )
            )
            continue
        results.append(
            _fail_result(
                "network-and-credentials",
                "definition-mounts",
                None,
                "extra-mount",
                subject,
                f"service {service_name} mounts beyond the layout bind",
            )
        )
    if binds == 0:
        results.append(
            _fail_result(
                "network-and-credentials",
                "definition-mounts",
                None,
                "missing-layout-bind",
                service_name,
                f"service {service_name} binds no layout directory",
            )
        )
    elif not any(r["outcome"] == "fail" for r in results):
        results.append(
            _pass_result(
                "network-and-credentials",
                "definition-mounts",
                None,
                f"service {service_name} binds only the layout directory",
            )
        )
    return results


def _check_variables(
    service: dict[str, Any], remote_env: dict[str, Any]
) -> list[CheckResult]:
    results: list[CheckResult] = []
    names = _environment_names(service.get("environment")) + [
        name for name in remote_env
    ]
    results.extend(
        _fail_result(
            "network-and-credentials",
            "definition-variables",
            None,
            "credential-variable",
            name,
            "the merged definition sets a credential variable",
        )
        for name in sorted(set(names))
        if is_credential_name(name)
    )
    if not results:
        results.append(
            _pass_result(
                "network-and-credentials",
                "definition-variables",
                None,
                "the merged definition sets no credential variable",
            )
        )
    return results


def _secret_entry_name(entry: object) -> str:
    if isinstance(entry, dict):
        source = entry.get("source", entry.get("target", entry))
        return str(source)
    return str(entry)


def _check_secrets(document: dict[str, object], service_name: str) -> list[CheckResult]:
    results: list[CheckResult] = []
    top = document.get("secrets")
    if isinstance(top, dict):
        results.extend(
            _fail_result(
                "network-and-credentials",
                "definition-secrets",
                None,
                "secret-declared",
                name,
                "the definition declares a top-level secret",
            )
            for name in sorted(str(name) for name in top)
        )
    services = document.get("services")
    service: dict[str, Any] = {}
    if isinstance(services, dict):
        candidate = services.get(service_name)
        if isinstance(candidate, dict):
            service = candidate
    declared = service.get("secrets")
    if isinstance(declared, list):
        results.extend(
            _fail_result(
                "network-and-credentials",
                "definition-secrets",
                None,
                "secret-declared",
                f"{service_name}/{_secret_entry_name(entry)}",
                f"service {service_name} declares a secret",
            )
            for entry in declared
        )
    elif isinstance(declared, dict):
        for name in sorted(str(name) for name in declared):
            results.append(
                _fail_result(
                    "network-and-credentials",
                    "definition-secrets",
                    None,
                    "secret-declared",
                    f"{service_name}/{name}",
                    f"service {service_name} declares a secret",
                )
            )
    ssh = service.get("ssh")
    if isinstance(ssh, list):
        results.extend(
            _fail_result(
                "network-and-credentials",
                "definition-secrets",
                None,
                "secret-declared",
                f"{service_name}/ssh:{entry}",
                f"service {service_name} forwards ssh",
            )
            for entry in ssh
        )
    elif ssh:
        results.append(
            _fail_result(
                "network-and-credentials",
                "definition-secrets",
                None,
                "secret-declared",
                f"{service_name}/ssh",
                f"service {service_name} forwards ssh",
            )
        )
    if not results:
        results.append(
            _pass_result(
                "network-and-credentials",
                "definition-secrets",
                None,
                "the definition declares no secret",
            )
        )
    return results


START_SCRIPT_TOKENS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "SSH_AUTH_SOCK",
    "ASKPASS",
    ".git-credentials",
    ".ssh/",
    "gh auth",
    "ssh-agent",
    ".netrc",
    ".pypirc",
    "docker login",
    ".docker/config",
    "TWINE_",
    "UV_PUBLISH_",
    "credential",
)

_OTHER_SHELLS = ("bash", "dash", "zsh")


def _display_path(source: Path, path: Path) -> str:
    try:
        return str(path.relative_to(source))
    except ValueError:
        return str(path)


def _resolve_under_source(source: Path, raw: str) -> Path | None:
    candidate = source / raw
    try:
        real = candidate.resolve()
    except OSError:
        return None
    try:
        source_real = source.resolve()
    except OSError:
        source_real = source.absolute()
    if real != source_real and source_real not in real.parents:
        return None
    try:
        if not real.is_file():
            return None
    except OSError:
        return None
    return real


def _segment_script(source: Path, segment: str) -> tuple[Path | None, bool]:
    """Resolve a command segment to a script, or mark it unscanned."""
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return None, True
    if not tokens:
        return None, False
    if tokens[0] in ("sh", "."):
        if len(tokens) > 1:
            resolved = _resolve_under_source(source, tokens[1])
            if resolved is not None:
                return resolved, False
        return None, True
    if tokens[0] in _OTHER_SHELLS:
        return None, True
    return None, False


def _check_start_scripts(
    source: Path, post_create: object, post_start: object
) -> list[CheckResult]:
    results: list[CheckResult] = []
    queue: list[Path] = []
    seen: set[str] = set()
    for value in (post_create, post_start):
        items = value if isinstance(value, list) else [value]
        for item in items:
            if not isinstance(item, str):
                results.append(
                    _info_result(
                        "network-and-credentials",
                        "start-scripts",
                        None,
                        "unscanned-command",
                        str(item),
                        "a start command is not a string and cannot be scanned",
                    )
                )
                continue
            for segment in re.split(r"&&|;", item):
                script, unscanned = _segment_script(source, segment)
                if script is not None:
                    key = os.path.realpath(script)
                    if key not in seen:
                        seen.add(key)
                        queue.append(script)
                elif unscanned:
                    results.append(
                        _info_result(
                            "network-and-credentials",
                            "start-scripts",
                            None,
                            "unscanned-command",
                            segment.strip(),
                            "a start command is not a plain sh invocation",
                        )
                    )
    scanned: list[str] = []
    while queue:
        script = queue.pop(0)
        scanned.append(_display_path(source, script))
        try:
            lines = script.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for lineno, line in enumerate(lines, 1):
            for token in START_SCRIPT_TOKENS:
                if token in line:
                    results.append(
                        _fail_result(
                            "network-and-credentials",
                            "start-scripts",
                            None,
                            "credential-reference",
                            f"{_display_path(source, script)}:{lineno}",
                            f"a start script names {token}",
                        )
                    )
            nested, _ = _segment_script(source, line)
            if nested is not None:
                key = os.path.realpath(nested)
                if key not in seen:
                    seen.add(key)
                    queue.append(nested)
    failed = any(r["outcome"] == "fail" for r in results)
    if not failed:
        if scanned:
            detail = "scanned start scripts: " + ", ".join(sorted(scanned))
        else:
            detail = "no start scripts referenced"
        results.append(
            _pass_result("network-and-credentials", "start-scripts", None, detail)
        )
    return results


def _definition_files(
    source: Path, managed_dir: Path, files: list[str]
) -> tuple[list[DefinitionFileDoc], list[CheckResult]]:
    documents: list[DefinitionFileDoc] = []
    problems: list[CheckResult] = []
    for name in files:
        path = managed_dir / name
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            problems.append(
                _fail_result(
                    "network-and-credentials",
                    "definition-mounts",
                    None,
                    "definition-file-unreadable",
                    str(path),
                    f"cannot read composed file {path}: {exc}",
                )
            )
            continue
        try:
            relative = str(path.relative_to(source))
        except ValueError:
            relative = str(path)
        documents.append(DefinitionFileDoc(path=relative, sha256=digest))
    return documents, problems


def _source_revision(source: Path) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "-C", str(source), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def _check_hub_mounts(
    service_name: str,
    service: dict[str, Any],
    layout_root: str,
    held: str,
) -> list[CheckResult]:
    results: list[CheckResult] = []
    volumes = service.get("volumes", [])
    if not isinstance(volumes, list):
        return [
            _fail_result(
                "network-and-credentials",
                "definition-mounts",
                None,
                "extra-mount",
                str(volumes),
                f"service {service_name} volumes are not a list",
            )
        ]
    shared = layout_root.rstrip("/") + "/.shared"
    binds = 0
    endpoints = 0
    for volume in volumes:
        if not isinstance(volume, dict):
            results.append(
                _fail_result(
                    "network-and-credentials",
                    "definition-mounts",
                    None,
                    "extra-mount",
                    str(volume),
                    f"service {service_name} holds a non-object volume",
                )
            )
            continue
        vtype = volume.get("type")
        vsource = volume.get("source")
        vtarget = volume.get("target")
        subject = f"{vtype}:{vsource}->{vtarget}"
        if vtype == "bind" and vsource == layout_root and vtarget == layout_root:
            binds += 1
            if binds > 1:
                results.append(
                    _fail_result(
                        "network-and-credentials",
                        "definition-mounts",
                        None,
                        "extra-mount",
                        subject,
                        f"service {service_name} binds the layout more than once",
                    )
                )
            continue
        if (
            vtype == "bind"
            and vtarget == "/run/finecode-hub"
            and isinstance(vsource, str)
            and vsource != layout_root
            and not _is_within(vsource, layout_root)
        ):
            endpoints += 1
            if endpoints > 1:
                results.append(
                    _fail_result(
                        "network-and-credentials",
                        "definition-mounts",
                        None,
                        "extra-mount",
                        subject,
                        f"service {service_name} binds the endpoint directory more than once",
                    )
                )
            continue
        if (
            vtype == "tmpfs"
            and volume.get("read_only") is True
            and isinstance(vtarget, str)
            and _is_within(vtarget, layout_root)
            and vtarget != held
            and vtarget != shared
            and not _is_within(held, vtarget)
            and not _is_within(shared, vtarget)
            and not _is_within(vtarget, held)
            and not _is_within(vtarget, shared)
        ):
            continue
        results.append(
            _fail_result(
                "network-and-credentials",
                "definition-mounts",
                None,
                "extra-mount",
                subject,
                f"service {service_name} mounts beyond the layout, hiding and endpoint mounts",
            )
        )
    if binds == 0:
        results.append(
            _fail_result(
                "network-and-credentials",
                "definition-mounts",
                None,
                "missing-layout-bind",
                service_name,
                f"service {service_name} binds no layout directory",
            )
        )
    elif not any(r["outcome"] == "fail" for r in results):
        results.append(
            _pass_result(
                "network-and-credentials",
                "definition-mounts",
                None,
                f"service {service_name} mounts only the layout, hiding and endpoint mounts",
            )
        )
    return results


def _hub_main(
    definition_path: Path, layout_root: str, held: str, output: str | None
) -> int:
    try:
        text = definition_path.read_text(encoding="utf-8")
        document = json.loads(text)
    except (OSError, ValueError) as exc:
        _ = sys.stderr.write(
            f"check_boundary_definition: cannot read {definition_path}: {exc}\n"
        )
        return 2
    if not isinstance(document, dict):
        _ = sys.stderr.write(
            f"check_boundary_definition: {definition_path} holds no object\n"
        )
        return 2
    services = document.get("services")
    service: dict[str, Any] = {}
    if isinstance(services, dict):
        candidate = services.get("workspace")
        if isinstance(candidate, dict):
            service = candidate
    results: list[CheckResult] = []
    if not service:
        results.append(
            _fail_result(
                "network-and-credentials",
                "definition-mounts",
                None,
                "service-unknown",
                "workspace",
                "the Hub definition holds no service workspace",
            )
        )
    else:
        results.extend(_check_hub_mounts("workspace", service, layout_root, held))
    try:
        digest = hashlib.sha256(definition_path.read_bytes()).hexdigest()
    except OSError:
        digest = ""
    report = BoundaryReport(
        format_version=1,
        kind="definition",
        checked_at=_now(),
        platform=_platform_doc(),
        layout_root=layout_root,
        source_revision=None,
        definition_files=[DefinitionFileDoc(path=str(definition_path), sha256=digest)],
        results=results,
    )
    text_out = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if output is not None:
        try:
            _ = Path(output).write_text(text_out, encoding="utf-8")
        except OSError as exc:
            _ = sys.stderr.write(
                f"check_boundary_definition: cannot write {output}: {exc}\n"
            )
            return 2
    _ = sys.stdout.write(text_out)
    if any(r["outcome"] == "fail" for r in results):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="check_boundary_definition.py")
    _ = parser.add_argument("--source", required=False, default=None)
    _ = parser.add_argument("--hub-definition", required=False, default=None)
    _ = parser.add_argument("--layout-root", required=False, default=None)
    _ = parser.add_argument("--held", required=False, default=None)
    _ = parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)
    if args.hub_definition is not None:
        if args.source is not None or args.layout_root is None or args.held is None:
            parser.error(
                "--hub-definition needs --layout-root and --held and no --source"
            )
        return _hub_main(
            Path(args.hub_definition), args.layout_root, args.held, args.output
        )
    if args.source is None:
        parser.error("one of --source or --hub-definition is required")
    source = Path(args.source)
    managed_dir = source / ".devcontainer" / "managed"
    devcontainer_path = managed_dir / "devcontainer.json"
    try:
        devcontainer_text = devcontainer_path.read_text(encoding="utf-8")
    except OSError:
        _ = sys.stderr.write(
            f"check_boundary_definition: missing {devcontainer_path}\n"
        )
        return 2
    try:
        devcontainer = json.loads(devcontainer_text)
    except ValueError as exc:
        _ = sys.stderr.write(
            f"check_boundary_definition: cannot parse {devcontainer_path}: {exc}\n"
        )
        return 2
    if not isinstance(devcontainer, dict):
        _ = sys.stderr.write(
            f"check_boundary_definition: {devcontainer_path} holds no object\n"
        )
        return 2
    compose_files = devcontainer.get("dockerComposeFile", [])
    if not isinstance(compose_files, list) or not all(
        isinstance(name, str) for name in compose_files
    ):
        _ = sys.stderr.write(
            f"check_boundary_definition: {devcontainer_path} "
            "holds no dockerComposeFile list\n"
        )
        return 2
    service_name = devcontainer.get("service", "")
    remote_env: dict[str, Any] = {}
    remote_candidate = devcontainer.get("remoteEnv")
    if isinstance(remote_candidate, dict):
        remote_env = remote_candidate
    try:
        expected = _expected_layout_target(source)
    except _LayoutUnreadable as exc:
        expected = None
        layout_error = str(exc)
    else:
        layout_error = None
    try:
        resolved = [(managed_dir / name).as_posix() for name in compose_files]
        document = _run_compose_config(source, resolved)
    except _ComposeFailed as exc:
        results = [
            _fail_result(
                "network-and-credentials",
                "definition-mounts",
                None,
                "compose-config-failed",
                "docker compose",
                str(exc),
            )
        ]
        if layout_error is not None:
            results.append(
                _fail_result(
                    "network-and-credentials",
                    "definition-mounts",
                    None,
                    "layout-unreadable",
                    str(source),
                    layout_error,
                )
            )
    else:
        services = document.get("services")
        service: dict[str, Any] = {}
        if isinstance(services, dict):
            candidate = services.get(service_name)
            if isinstance(candidate, dict):
                service = candidate
        results = []
        if layout_error is not None:
            results.append(
                _fail_result(
                    "network-and-credentials",
                    "definition-mounts",
                    None,
                    "layout-unreadable",
                    str(source),
                    layout_error,
                )
            )
        if not service:
            results.append(
                _fail_result(
                    "network-and-credentials",
                    "definition-mounts",
                    None,
                    "service-unknown",
                    str(service_name),
                    f"the merged definition holds no service {service_name}",
                )
            )
        else:
            results.extend(_check_mounts(service_name, service, expected))
        results.extend(_check_variables(service, remote_env))
        results.extend(_check_secrets(document, service_name))
    results.extend(
        _check_start_scripts(
            source,
            devcontainer.get("postCreateCommand", ""),
            devcontainer.get("postStartCommand", ""),
        )
    )
    files, file_problems = _definition_files(source, managed_dir, compose_files)
    results.extend(file_problems)
    try:
        dev_digest = hashlib.sha256(devcontainer_path.read_bytes()).hexdigest()
    except OSError:
        dev_digest = ""
    try:
        dev_relative = str(devcontainer_path.relative_to(source))
    except ValueError:
        dev_relative = str(devcontainer_path)
    files.append(DefinitionFileDoc(path=dev_relative, sha256=dev_digest))
    report = BoundaryReport(
        format_version=1,
        kind="definition",
        checked_at=_now(),
        platform=_platform_doc(),
        layout_root=None,
        source_revision=_source_revision(source),
        definition_files=files,
        results=results,
    )
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output is not None:
        try:
            _ = Path(args.output).write_text(text, encoding="utf-8")
        except OSError as exc:
            _ = sys.stderr.write(
                f"check_boundary_definition: cannot write {args.output}: {exc}\n"
            )
            return 2
    _ = sys.stdout.write(text)
    if any(r["outcome"] == "fail" for r in results):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
