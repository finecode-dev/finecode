#!/usr/bin/env python3
"""One-time adoption of the managed environment layout (private).

Owner-authorized: approving the plan does not authorize the adoption run.
Run on the host from the old checkout::

    python3 scripts/adopt_managed_layout.py host \\
        --layout-root <L> --workspace-name <ws> \\
        --mount-path /workspaces/finecode-layout [--stop-after STEP] [--yes]

then, after the first start with the managed devcontainer config, in the
container::

    python3 scripts/adopt_managed_layout.py container [--delete-holding]

Stdlib only. See the plan for the step order and the rerun rules.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Literal

AdoptionStep = Literal[
    "flag",
    "hold-in-source-envs",
    "move-uv-cache",
    "move-checkout",
    "layout-file",
    "devcontainer-config",
    "hooks-path",
    "env-creation",
    "mcp-entry",
    "vscode-setting",
    "hooks-reinstall",
    "delete-holding",
]

HOST_STEPS: list[str] = [
    "flag",
    "hold-in-source-envs",
    "move-uv-cache",
    "move-checkout",
    "layout-file",
    "devcontainer-config",
    "hooks-path",
]

CONTAINER_INTENDED: list[str] = ["env-creation", "mcp-entry", "vscode-setting"]

MIN_PYTHON = (3, 11)
MIN_COMPOSE = (2, 24, 4)

LAYOUT_FILENAME = "finecode-layout.toml"
FLAG_REL = Path(".git") / "finecode" / "managed-workspace.toml"


def _utcnow() -> str:
    return (
        datetime.datetime.now(datetime.UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _record_path(layout_root: Path, workspace: str) -> Path:
    return layout_root / "finecode" / workspace / "adoption-record.jsonl"


def _read_record(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    entries = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    return entries


def _done_steps(path: Path) -> set[tuple[str, str]]:
    return {
        (e["step"], e["side"]) for e in _read_record(path) if e.get("status") == "done"
    }


def _append_record(
    path: Path,
    *,
    step: str,
    side: str,
    status: str,
    change: str,
    before: str | None,
    after: str | None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "step": step,
        "side": side,
        "status": status,
        "change": change,
        "before": before,
        "after": after,
        "recorded_at": _utcnow(),
    }
    with open(path, "a", encoding="utf-8") as handle:
        _ = handle.write(json.dumps(entry) + "\n")


def check_python_version(
    version: tuple[int, ...] = tuple(sys.version_info[:2]),
) -> None:
    if tuple(version[:2]) < MIN_PYTHON:
        raise SystemExit(
            f"adoption needs host Python >= 3.11, running {version[0]}.{version[1]}"
        )


def _run(
    argv: list[str], cwd: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def parse_compose_version(text: str) -> tuple[int, int, int] | None:
    match = re.search(r"v?(\d+)\.(\d+)\.(\d+)", text)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def check_docker_compose() -> None:
    completed = _run(["docker", "compose", "version"])
    if completed.returncode != 0:
        raise SystemExit(
            "adoption needs `docker compose` on PATH: " + completed.stderr.strip()
        )
    version = parse_compose_version(completed.stdout)
    if version is None or version < MIN_COMPOSE:
        raise SystemExit(
            "adoption needs `docker compose` >= 2.24.4 (for `!override`), "
            f"found: {completed.stdout.strip()}"
        )


def running_containers() -> list[dict[str, Any]]:
    completed = _run(["docker", "ps", "--format", "json"])
    if completed.returncode != 0:
        raise SystemExit("adoption cannot list containers: " + completed.stderr.strip())
    containers: list[dict[str, Any]] = []
    for line in completed.stdout.splitlines():
        line = line.strip()
        if line:
            try:
                containers.append(json.loads(line))
            except ValueError:
                continue
    return containers


def running_compose_projects() -> list[dict[str, Any]]:
    completed = _run(["docker", "compose", "ls", "--format", "json"])
    if completed.returncode != 0:
        return []
    try:
        data = json.loads(completed.stdout)
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def _container_labels(container: dict[str, Any]) -> dict[str, str]:
    raw = container.get("Labels") or {}
    if isinstance(raw, dict):
        return {str(key): str(value) for key, value in raw.items()}
    if isinstance(raw, str):
        try:
            loaded = json.loads(raw)
        except ValueError:
            loaded = None
        if isinstance(loaded, dict):
            return {str(key): str(value) for key, value in loaded.items()}
        parsed: dict[str, str] = {}
        for item in raw.split(","):
            if "=" in item:
                key, _, value = item.partition("=")
                parsed[key.strip()] = value.strip()
        return parsed
    return {}


def check_no_running_containers(checkout: Path) -> None:
    """Refuse when the checkout (or its compose project) still runs."""
    checkout_real = checkout.resolve()
    for container in running_containers():
        labels = _container_labels(container)
        local_folder = labels.get("devcontainer.local_folder")
        if local_folder and Path(local_folder).resolve() == checkout_real:
            raise SystemExit(
                "adoption refuses: a running container was started from this "
                f"checkout ({container.get('ID', container.get('Id', '?'))}); "
                "stop the container first"
            )
    for project in running_compose_projects():
        config_files = project.get("ConfigFiles") or ""
        for config_file in str(config_files).split(","):
            config_file = config_file.strip()
            if not config_file:
                continue
            try:
                inside = checkout_real in Path(config_file).resolve().parents
                same = Path(config_file).resolve() == checkout_real
            except OSError:
                continue
            if inside or same or str(checkout_real) in config_file:
                raise SystemExit(
                    "adoption refuses: compose project "
                    f"'{project.get('Name', '?')}' of this checkout still runs; "
                    "stop the container first"
                )


def check_dedicated_root(layout_root: Path, workspace: str) -> None:
    """<L> holds nothing but layout content (rerun-safe)."""
    if not layout_root.exists():
        return
    try:
        top = {p.name for p in layout_root.iterdir()}
    except OSError as exc:
        raise SystemExit(f"adoption cannot read {layout_root}: {exc}")
    if top <= {"finecode", ".shared"}:
        finecode_dir = layout_root / "finecode"
        if "finecode" in top:
            try:
                if {p.name for p in finecode_dir.iterdir()} - {workspace}:
                    raise SystemExit(
                        f"adoption refuses: {layout_root}/finecode/ holds more than "
                        f"finecode/{workspace}"
                    )
            except OSError as exc:
                raise SystemExit(f"adoption cannot read {finecode_dir}: {exc}")
        shared_dir = layout_root / ".shared"
        if ".shared" in top:
            try:
                if {p.name for p in shared_dir.iterdir()} - {"uv-cache"}:
                    raise SystemExit(
                        f"adoption refuses: {layout_root}/.shared/ holds more than "
                        ".shared/uv-cache"
                    )
            except OSError as exc:
                raise SystemExit(f"adoption cannot read {shared_dir}: {exc}")
        return
    raise SystemExit(
        f"adoption refuses: {layout_root} is not dedicated "
        f"(holds {sorted(top)}); it must be empty or hold only "
        f"finecode/{workspace}/ and .shared/uv-cache"
    )


def check_mount_path(mount_path: str, layout_root: Path) -> Path:
    mount = Path(mount_path)
    if not mount.is_absolute():
        raise SystemExit(f"adoption refuses: --mount-path must be absolute: {mount}")
    if mount.resolve() == layout_root.resolve():
        raise SystemExit(
            "adoption refuses: --mount-path equals the real path of "
            f"--layout-root ({layout_root.resolve()}); the container path "
            "must differ from the host path"
        )
    return mount


def check_same_device(layout_root: Path, checkout: Path) -> None:
    try:
        layout_dev = layout_root.stat().st_dev
        checkout_dev = checkout.stat().st_dev
    except OSError as exc:
        raise SystemExit(f"adoption cannot stat for the device check: {exc}")
    if layout_dev != checkout_dev:
        raise SystemExit(
            f"adoption refuses: {layout_root} and {checkout} are on different "
            "devices; adoption renames across them, which would copy"
        )


def scaffold_layout_root(layout_root: Path, workspace: str) -> None:
    (layout_root / "finecode" / workspace).mkdir(parents=True, exist_ok=True)
    (layout_root / ".shared").mkdir(parents=True, exist_ok=True)


def _strip_jsonc(text: str) -> str:
    """Strip // and /* */ comments outside string literals."""
    out: list[str] = []
    i = 0
    in_string = False
    escaped = False
    while i < len(text):
        char = text[i]
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            i += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            i += 1
            continue
        if char == "/" and nxt == "/":
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        if char == "/" and nxt == "*":
            i += 2
            while i + 1 < len(text) and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(char)
        i += 1
    return "".join(out)


def load_tracked_devcontainer(source: Path) -> dict[str, Any]:
    path = source / ".devcontainer" / "devcontainer.json"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"adoption cannot read {path}: {exc}")
    try:
        data = json.loads(_strip_jsonc(text))
    except ValueError as exc:
        raise SystemExit(f"adoption cannot parse {path} as JSONC: {exc}")
    if not isinstance(data, dict):
        raise SystemExit(f"adoption refuses: {path} must hold a JSON object")
    return data


def find_in_source_venvs(checkout: Path) -> list[Path]:
    """Every in-source `.venvs` dir plus the top-level `.venv`, if any."""
    found: list[Path] = []
    top_venv = checkout / ".venv"
    try:
        if top_venv.is_dir() and not top_venv.is_symlink():
            found.append(top_venv)
    except OSError:
        pass
    for root, dirs, _files in os.walk(checkout):
        if ".git" in dirs:
            dirs.remove(".git")
        if ".venvs" in dirs:
            found.append(Path(root) / ".venvs")
            dirs.remove(".venvs")
    return sorted(found)


def host_change_list() -> list[tuple[str, str]]:
    return [
        ("flag", "write .git/finecode/managed-workspace.toml"),
        (
            "hold-in-source-envs",
            (
                "rename every in-source .venvs and the top-level .venv "
                "into <L>/finecode/<ws>/adoption-holding/"
            ),
        ),
        ("move-uv-cache", "rename .uv-cache into <L>/.shared/uv-cache"),
        ("move-checkout", "rename the checkout into <L>/finecode/<ws>/source"),
        (
            "layout-file",
            ("write finecode-layout.toml with mounted_at=<mount-path>/finecode/<ws>"),
        ),
        (
            "devcontainer-config",
            (
                "write .devcontainer/managed/devcontainer.json and "
                "docker-compose.managed.yml"
            ),
        ),
        ("hooks-path", "git config --unset core.hooksPath"),
        ("env-creation", "container: prepare the dev_workspace env at first start"),
        ("mcp-entry", "container: register the local MCP entry at first start"),
        (
            "vscode-setting",
            "container: write the VS Code Machine setting at first start",
        ),
    ]


def _confirm(question: str, assume_yes: bool) -> None:
    print(question)
    if assume_yes:
        return
    try:
        answer = input("Type 'yes' to proceed: ")
    except EOFError:
        raise SystemExit("adoption aborted (no answer)")
    if answer.strip() != "yes":
        raise SystemExit("adoption aborted (owner authorization required)")


def do_flag(source: Path) -> tuple[str, str | None, str]:
    flag = source / FLAG_REL
    before = flag.read_text(encoding="utf-8") if flag.exists() else None
    flag.parent.mkdir(parents=True, exist_ok=True)
    content = "format_version = 1\nlayout_file = '../finecode-layout.toml'\n"
    _ = flag.write_text(content, encoding="utf-8")
    return ("write " + str(flag), before, content)


def do_hold(source: Path, holding: Path) -> tuple[str, str | None, str]:
    found = find_in_source_venvs(source)
    if not found:
        return ("no in-source .venvs or .venv found; nothing to hold", None, "none")
    moved = []
    for path in found:
        rel = path.relative_to(source)
        dest = holding / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            _ = shutil.rmtree(dest)
        _ = shutil.move(str(path), str(dest))
        moved.append(f"{rel} -> adoption-holding/{rel.as_posix()}")
    return (
        f"held {len(moved)} in-source environment dir(s) outside the env root",
        "; ".join(str(p.relative_to(source)) for p in found),
        "; ".join(moved),
    )


def do_move_uv_cache(source: Path, layout_root: Path) -> tuple[str, str | None, str]:
    src = source / ".uv-cache"
    dest = layout_root / ".shared" / "uv-cache"
    if not src.exists() and dest.exists():
        return ("uv cache already at " + str(dest), None, str(dest))
    if not src.exists():
        return ("no .uv-cache present; nothing to move", None, "none")
    size_before = _du(src)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        both_exist = (
            f"adoption refuses: both {src} and {dest} exist; resolve manually and rerun"
        )
        raise SystemExit(both_exist)
    _ = shutil.move(str(src), str(dest))
    return (
        f"renamed .uv-cache into .shared/uv-cache ({size_before} bytes)",
        f"{src} ({size_before} bytes)",
        str(dest),
    )


def _du(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


def do_move_checkout(
    checkout: Path, layout_root: Path, workspace: str
) -> tuple[str, str | None, str]:
    dest = layout_root / "finecode" / workspace / "source"
    if not checkout.exists() and dest.exists():
        return ("checkout already at " + str(dest), str(checkout), str(dest))
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        both_exist = (
            f"adoption refuses: both {checkout} and {dest} exist; "
            "resolve manually and rerun"
        )
        raise SystemExit(both_exist)
    _ = shutil.move(str(checkout), str(dest))
    return (
        f"renamed checkout into finecode/{workspace}/source",
        str(checkout),
        str(dest),
    )


def do_layout_file(
    layout_root: Path, workspace: str, mount: Path
) -> tuple[str, str | None, str]:
    path = layout_root / "finecode" / workspace / LAYOUT_FILENAME
    before = path.read_text(encoding="utf-8") if path.exists() else None
    content = (
        "format_version = 1\n"
        'source_root = "source"\n'
        'envs_root = "envs"\n'
        f'mounted_at = "{(mount / "finecode" / workspace).as_posix()}"\n'
    )
    _ = path.write_text(content, encoding="utf-8")
    return ("write " + str(path), before, content)


def do_devcontainer_config(
    source: Path, layout_root: Path, workspace: str, mount: Path
) -> tuple[str, str | None, str]:
    tracked = load_tracked_devcontainer(source)
    managed_dir = source / ".devcontainer" / "managed"
    managed_dir.mkdir(parents=True, exist_ok=True)
    devcontainer = dict(tracked)
    devcontainer["dockerComposeFile"] = [
        "../../docker-compose.otel.yml",
        "../docker-compose.devcontainer.yml",
        "docker-compose.managed.yml",
    ]
    devcontainer["workspaceFolder"] = (
        mount / "finecode" / workspace / "source"
    ).as_posix()
    dev_path = managed_dir / "devcontainer.json"
    before_dev = dev_path.read_text(encoding="utf-8") if dev_path.exists() else None
    _ = dev_path.write_text(json.dumps(devcontainer, indent=2) + "\n", encoding="utf-8")
    compose = (
        "services:\n"
        "  workspace:\n"
        "    volumes: !override\n"
        f'      - "{layout_root.as_posix()}:{mount.as_posix()}:cached"\n'
        '      - "./.claude:/home/vscode/.claude:cached"\n'
        f'    working_dir: "{(mount / "finecode" / workspace / "source").as_posix()}"\n'
        "    environment:\n"
        f'      - "UV_CACHE_DIR={(mount / ".shared" / "uv-cache").as_posix()}"\n'
        "  otel-lgtm:\n"
        "    volumes:\n"
        f'      - "{(layout_root / "finecode").as_posix()}:/workspace-envs:ro"\n'
    )
    compose_path = managed_dir / "docker-compose.managed.yml"
    before_compose = (
        compose_path.read_text(encoding="utf-8") if compose_path.exists() else None
    )
    _ = compose_path.write_text(compose, encoding="utf-8")
    return (
        "write .devcontainer/managed/devcontainer.json and docker-compose.managed.yml",
        before_dev if before_dev is not None else before_compose,
        "devcontainer.json + docker-compose.managed.yml written",
    )


def do_hooks_path(source: Path) -> tuple[str, str | None, str]:
    completed = _run(["git", "config", "--get", "core.hooksPath"], cwd=source)
    before = completed.stdout.strip() or None
    unset = _run(["git", "config", "--unset", "core.hooksPath"], cwd=source)
    if unset.returncode != 0 and before is not None:
        raise SystemExit(
            "adoption cannot unset core.hooksPath: " + unset.stderr.strip()
        )
    return (
        "git config --unset core.hooksPath",
        before if before is not None else "(unset)",
        "(unset)",
    )


def report_helper_scripts(checkout: Path) -> list[str]:
    """Untracked helper scripts naming in-source env paths (reported, not edited)."""
    hits: list[str] = []
    for root, dirs, files in os.walk(checkout):
        if ".git" in dirs:
            dirs.remove(".git")
        for name in files:
            if not name.endswith((".sh", ".py")):
                continue
            path = Path(root) / name
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if ".venvs" in text or "/workspaces/finecode" in text:
                try:
                    tracked = _run(
                        ["git", "ls-files", "--error-unmatch", str(path)], cwd=checkout
                    )
                    is_tracked = tracked.returncode == 0
                except OSError:
                    is_tracked = False
                if not is_tracked:
                    hits.append(str(path.relative_to(checkout)))
    return sorted(hits)


def cmd_host(args: argparse.Namespace) -> int:
    check_python_version()
    checkout = Path.cwd().resolve()
    layout_root = Path(args.layout_root).resolve()
    workspace = args.workspace_name
    record = _record_path(layout_root, workspace)
    first_run = not record.exists()

    if first_run:
        check_docker_compose()
        check_no_running_containers(checkout)
    mount = check_mount_path(args.mount_path, layout_root)
    check_dedicated_root(layout_root, workspace)
    scaffold_layout_root(layout_root, workspace)
    if first_run:
        check_same_device(layout_root, checkout)
    done = _done_steps(record)

    pending = [s for s in HOST_STEPS if (s, "host") not in done]
    if not pending and all((s, "container") in done for s in CONTAINER_INTENDED):
        print("adoption already complete; nothing to do")
        return 0

    print("Adoption plan (owner authorization required):")
    for index, (step, what) in enumerate(host_change_list(), 1):
        print(f"  {index}. [{step}] {what}")
    helpers = report_helper_scripts(checkout)
    if helpers:
        print("Untracked helper scripts naming .venvs or /workspaces/finecode")
        print("(reported, not edited):")
        for helper in helpers:
            print(f"  - {helper}")
    _confirm("Apply the changes above?", args.yes)

    if args.stop_after is not None and args.stop_after not in HOST_STEPS:
        raise SystemExit(f"unknown step for --stop-after: {args.stop_after}")

    source = checkout
    for step in HOST_STEPS:
        if (step, "host") in done:
            continue
        if step == "move-checkout":
            pass
        _append_record(
            record,
            step=step,
            side="host",
            status="intended",
            change=dict(host_change_list())[step],
            before=None,
            after=None,
        )
        if step == "flag":
            change, before, after = do_flag(source)
        elif step == "hold-in-source-envs":
            holding = layout_root / "finecode" / workspace / "adoption-holding"
            change, before, after = do_hold(source, holding)
        elif step == "move-uv-cache":
            change, before, after = do_move_uv_cache(source, layout_root)
        elif step == "move-checkout":
            change, before, after = do_move_checkout(checkout, layout_root, workspace)
            source = layout_root / "finecode" / workspace / "source"
        elif step == "layout-file":
            change, before, after = do_layout_file(layout_root, workspace, mount)
        elif step == "devcontainer-config":
            change, before, after = do_devcontainer_config(
                source, layout_root, workspace, mount
            )
        elif step == "hooks-path":
            change, before, after = do_hooks_path(source)
        else:  # pragma: no cover
            raise SystemExit(f"unknown host step {step}")
        _append_record(
            record,
            step=step,
            side="host",
            status="done",
            change=change,
            before=before,
            after=after,
        )
        if args.stop_after == step:
            print(f"stopped after {step} (--stop-after)")
            return 0

    for step in CONTAINER_INTENDED:
        present = {(e["step"], e["side"]) for e in _read_record(record)}
        if (step, "container") not in present:
            _append_record(
                record,
                step=step,
                side="container",
                status="intended",
                change=dict(host_change_list())[step],
                before=None,
                after=None,
            )
    print("host steps complete; record at " + str(record))
    print(
        "Next: open "
        + str(layout_root / "finecode" / workspace / "source")
        + " with the managed devcontainer config, then run the container command."
    )
    return 0


def _load_env_layout() -> Any:
    here = Path(__file__).resolve()
    mod_path = (
        here.parent.parent
        / "finecode_common"
        / "src"
        / "finecode_common"
        / "env_layout.py"
    )
    if mod_path.exists():
        import importlib.util as _ilu

        spec = _ilu.spec_from_file_location("adopt_env_layout", str(mod_path))
        if spec is None or spec.loader is None:
            raise SystemExit("adoption cannot load env_layout")
        module = _ilu.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    try:
        from finecode_common import env_layout as installed

        return installed
    except ImportError:
        raise SystemExit("adoption cannot load env_layout")


def cmd_container(args: argparse.Namespace) -> int:
    source = Path.cwd().resolve()
    env_layout = _load_env_layout()
    try:
        layout = env_layout.find_layout(source)
    except env_layout.DeclarationRefused as exc:
        raise SystemExit(f"adoption refuses: {exc.case}: {exc.message}")
    if layout is None:
        raise SystemExit("adoption refuses: no managed declaration at " + str(source))
    record = layout.envs_root.parent / "adoption-record.jsonl"
    checkout_fc_env = source / "scripts" / "fc-env"
    if checkout_fc_env.exists():
        fc_env = checkout_fc_env
    else:
        fc_env = Path(__file__).resolve().parent / "fc-env"

    def fc_env_run(*parts: str) -> subprocess.CompletedProcess[str]:
        return _run(
            [sys.executable, str(fc_env), "run", ".", "dev_workspace", *parts],
            cwd=source,
        )

    def mark_done(step: str, change: str) -> None:
        _append_record(
            record,
            step=step,
            side="container",
            status="done",
            change=change,
            before=None,
            after=None,
        )

    # 1. Check the post-create effects, then mark them done.
    address = env_layout.env_address(source, "dev_workspace")
    address_str = address.as_posix()
    python = address / "bin" / "python"
    if not python.exists():
        raise SystemExit(
            "adoption refuses: dev_workspace env missing at " + address_str
        )
    mark_done("env-creation", "dev_workspace env present at " + address_str)

    claude = shutil.which("claude")
    if claude is None:
        mark_done("mcp-entry", "skipped: 'claude' not on PATH")
    else:
        listed = _run([claude, "mcp", "list"], cwd=source)
        if address_str not in listed.stdout:
            raise SystemExit("adoption refuses: MCP entry does not name " + address_str)
        mark_done("mcp-entry", "local MCP entry names " + address_str)

    settings_path = (
        Path.home() / ".vscode-server" / "data" / "Machine" / "settings.json"
    )
    try:
        settings: dict[str, Any] = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        settings = {}
    expected_python = address_str + "/bin/python"
    map_entry = settings.get("finecode.devWorkspacePythonPaths")
    map_hit = (
        isinstance(map_entry, dict)
        and map_entry.get(source.as_posix()) == expected_python
    )
    if (
        settings.get("finecode.devWorkspacePythonPath") != expected_python
        and not map_hit
    ):
        raise SystemExit(
            "adoption refuses: VS Code setting does not name "
            + address_str
            + "/bin/python"
        )
    mark_done("vscode-setting", "Machine setting names " + address_str)

    # 2. Reinstall hooks with force.
    reinstall = fc_env_run("-m", "finecode", "run", "install_git_hooks", "--force=true")
    if reinstall.returncode != 0:
        raise SystemExit(
            "adoption refuses: hooks reinstall failed:\n"
            + reinstall.stdout
            + reinstall.stderr
        )
    mark_done("hooks-reinstall", "install_git_hooks --force=true exited 0")

    # 3. Pass checks.
    prepare = fc_env_run("-m", "finecode", "prepare-envs", "--shared-server")
    if prepare.returncode != 0:
        raise SystemExit(
            "adoption refuses: prepare-envs failed:\n" + prepare.stdout + prepare.stderr
        )
    ac1 = _measure_ac1(source)
    if ac1[0] != ac1[2] or ac1[1] != ac1[3]:
        raise SystemExit(
            "adoption refuses: AC 1 counts differ "
            f"(py unpruned={ac1[0]} pruned={ac1[2]}, "
            f"all unpruned={ac1[1]} pruned={ac1[3]})"
        )
    tests = fc_env_run(
        "-m",
        "finecode",
        "run",
        "--shared-server",
        "--project=finecode_common",
        "run_tests",
    )
    if tests.returncode != 0:
        raise SystemExit(
            "adoption refuses: finecode_common run_tests failed:\n"
            + tests.stdout
            + tests.stderr
        )

    # 4. Holding and report.
    holding = layout.envs_root.parent / "adoption-holding"
    checks_passed = True
    if args.delete_holding:
        if holding.exists():
            shutil.rmtree(holding)
        mark_done("delete-holding", "adoption-holding removed after passing checks")
    else:
        _append_record(
            record,
            step="delete-holding",
            side="container",
            status="intended",
            change="adoption-holding kept (rerun with --delete-holding to remove)",
            before=str(holding) if holding.exists() else None,
            after=None,
        )
    _write_report(record, layout.envs_root.parent, source, ac1, checks_passed)
    status = _run(["git", "status", "--porcelain"], cwd=source)
    tracked_changes = [
        line for line in status.stdout.splitlines() if not line.startswith("??")
    ]
    if tracked_changes:
        raise SystemExit(
            "adoption refuses: tracked files changed by adoption (P-5):\n"
            + "\n".join(tracked_changes)
        )
    print("container steps complete; report beside the record")
    return 0


def _measure_ac1(source: Path) -> tuple[int, int, int, int]:
    """(py unpruned, all unpruned, py pruned, all pruned) per AC 1."""
    skip = {".uv-cache", ".venvs", ".venv"}

    def _count(prune: bool) -> tuple[int, int]:
        py = total = 0
        for _root, dirs, files in os.walk(source):
            if prune:
                dirs[:] = [d for d in dirs if d not in skip]
            for name in files:
                total += 1
                if name.endswith(".py"):
                    py += 1
        return py, total

    py_all, n_all = _count(False)
    py_pruned, n_pruned = _count(True)
    return (py_all, n_all, py_pruned, n_pruned)


def _write_report(
    record: Path,
    wrapper: Path,
    source: Path,
    ac1: tuple[int, int, int, int],
    checks_passed: bool,
) -> None:
    entries = _read_record(record)
    lines = ["# Adoption report", ""]
    lines.append(f"- wrapper: {wrapper.as_posix()}")
    lines.append(
        f"- AC 1 counts: py unpruned={ac1[0]} pruned={ac1[2]}, "
        f"all unpruned={ac1[1]} pruned={ac1[3]}"
    )
    lines.append(f"- pass checks: {'passed' if checks_passed else 'FAILED'}")
    try:
        cache_dir = wrapper.parent.parent / ".shared" / "uv-cache"
        lines.append(f"- uv cache size now (bytes): {_du(cache_dir)}")
    except OSError:
        pass
    lines.append("")
    lines.append("## Record")
    lines.append("")
    for entry in entries:
        lines.append(
            f"- {entry['step']} [{entry['side']}/{entry['status']}]: {entry['change']}"
        )
    lines.append("")
    lines.append("## `git status --porcelain` (after)")
    lines.append("")
    status = _run(["git", "status", "--porcelain"], cwd=source)
    lines.append("```")
    lines.append(status.stdout.rstrip() or "(clean)")
    lines.append("```")
    _ = (wrapper / "adoption-report.md").write_text("\n".join(lines), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="adopt_managed_layout")
    sub = parser.add_subparsers(dest="command", required=True)

    host = sub.add_parser("host")
    _ = host.add_argument("--layout-root", required=True)
    _ = host.add_argument("--workspace-name", required=True)
    _ = host.add_argument("--mount-path", required=True)
    _ = host.add_argument("--stop-after", default=None)
    _ = host.add_argument("--yes", action="store_true")

    container = sub.add_parser("container")
    _ = container.add_argument("--delete-holding", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "host":
        return cmd_host(args)
    return cmd_container(args)


if __name__ == "__main__":
    sys.exit(main())
