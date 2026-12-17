"""The boundary definition check reads the merged backend definition.

A backend is judged by the definition it actually starts from: every compose
file merged together, plus the managed environment the launcher inherits. A
credential smuggled through any of those layers fails the verdict by name,
naming the mount, variable or secret that carries it.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import typing
from pathlib import Path
from typing import Any, cast

SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "check_boundary_definition.py"
)

_FIXTURES_PATH = Path(__file__).resolve().parents[1] / "managed_fixtures.py"
_fixtures_spec = importlib.util.spec_from_file_location(
    "boundary_definition_fixtures", str(_FIXTURES_PATH)
)
assert _fixtures_spec is not None and _fixtures_spec.loader is not None
_fixtures = importlib.util.module_from_spec(_fixtures_spec)
sys.modules[_fixtures_spec.name] = _fixtures
_fixtures_spec.loader.exec_module(_fixtures)
make_managed_tree = _fixtures.make_managed_tree


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text, encoding="utf-8")


def _managed_source(tmp_path: Path) -> tuple[Any, Path]:
    """A managed source with a managed devcontainer.json; returns (tree, dir)."""
    tree = make_managed_tree(tmp_path, name="ws")
    managed = tree.source / ".devcontainer" / "managed"
    _write_text(
        managed / "devcontainer.json",
        json.dumps(
            {
                "dockerComposeFile": [
                    "../../docker-compose.otel.yml",
                    "../docker-compose.devcontainer.yml",
                    "docker-compose.managed.yml",
                ],
                "service": "workspace",
                "remoteEnv": {
                    "NVM_DIR": "/usr/local/share/nvm",
                    "PATH": "/opt/bin:${containerEnv:PATH}",
                },
                "postCreateCommand": "sh setup-clean.sh",
                "postStartCommand": "sh start-clean.sh",
            }
        ),
    )
    _write_text(
        tree.source / ".devcontainer" / "docker-compose.devcontainer.yml",
        "services: {}\n",
    )
    _write_text(tree.source / "docker-compose.otel.yml", "x: 1\n")
    _write_text(managed / "docker-compose.managed.yml", "services: {}\n")
    _write_text(tree.source / ".devcontainer" / "setup-clean.sh", "# clean\n")
    _write_text(managed / "start-clean.sh", "# clean\n")
    return tree, managed


def _layout_target(tree: Any) -> str:
    return str(tree.wrapper.parent.parent.resolve().as_posix())


def _compose_fixture(
    tmp_path: Path,
    *,
    target: str,
    extra_volumes: list[dict[str, Any]] | None = None,
    environment: dict[str, str] | None = None,
    user: str | None = "vscode",
    service_secrets: Any = None,
    service_ssh: Any = None,
    top_secrets: Any = None,
) -> Path:
    volumes: list[dict[str, Any]] = [
        {"type": "bind", "source": str(tmp_path / "L"), "target": target}
    ]
    volumes.extend(extra_volumes or [])
    service: dict[str, Any] = {"volumes": volumes}
    if environment is not None:
        service["environment"] = environment
    if user is not None:
        service["user"] = user
    if service_secrets is not None:
        service["secrets"] = service_secrets
    if service_ssh is not None:
        service["ssh"] = service_ssh
    document: dict[str, Any] = {"services": {"workspace": service}}
    if top_secrets is not None:
        document["secrets"] = top_secrets
    path = tmp_path / "compose.json"
    _write_text(path, json.dumps(document))
    return path


def _install_fake_docker(tmp_path: Path, monkeypatch: Any, fixture: Path) -> Path:
    bindir = tmp_path / "fakebin"
    bindir.mkdir(parents=True, exist_ok=True)
    record = tmp_path / "docker-argv.log"
    script = bindir / "docker"
    _write_text(
        script,
        "#!/bin/sh\n"
        'echo "$*" >> "$FAKE_DOCKER_RECORD"\n'
        'if [ -n "$FAKE_DOCKER_EXIT" ] && [ "$FAKE_DOCKER_EXIT" != "0" ]; then\n'
        '  echo "$FAKE_DOCKER_ERROR" >&2\n'
        '  exit "$FAKE_DOCKER_EXIT"\n'
        "fi\n"
        'cat "$FAKE_DOCKER_FIXTURE"\n',
    )
    _ = script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("FAKE_DOCKER_RECORD", str(record))
    monkeypatch.setenv("FAKE_DOCKER_FIXTURE", str(fixture))
    monkeypatch.delenv("FAKE_DOCKER_EXIT", raising=False)
    monkeypatch.delenv("FAKE_DOCKER_ERROR", raising=False)
    return record


def _run(source: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--source", str(source)],
        capture_output=True,
        text=True,
        check=False,
    )


def _report(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(proc.stdout))


def test_every_composed_file_is_passed_to_compose(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """The check merges every composed file, never one file alone."""
    tree, _ = _managed_source(tmp_path)
    fixture = _compose_fixture(tmp_path, target=_layout_target(tree))
    record = _install_fake_docker(tmp_path, monkeypatch, fixture)
    proc = _run(tree.source)
    assert proc.returncode == 0, proc.stderr
    lines = record.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    tokens = lines[0].split(" ")
    managed = tree.source / ".devcontainer" / "managed"
    expected = [
        (managed / name).as_posix()
        for name in (
            "../../docker-compose.otel.yml",
            "../docker-compose.devcontainer.yml",
            "docker-compose.managed.yml",
        )
    ]
    assert tokens[0] == "compose", tokens
    assert tokens.count("-f") == 3, tokens
    assert [tokens[i + 1] for i, t in enumerate(tokens) if t == "-f"] == expected
    assert tokens[-3:] == ["config", "--format", "json"], tokens


def test_single_quoted_managed_flag_is_read(tmp_path: Path, monkeypatch: Any) -> None:
    """The flag may name its layout file with a TOML literal (single-quoted) string."""
    tree, _ = _managed_source(tmp_path)
    _write_text(
        tree.source / ".git" / "finecode" / "managed-workspace.toml",
        "format_version = 1\nlayout_file = '../finecode-layout.toml'\n",
    )
    fixture = _compose_fixture(tmp_path, target=_layout_target(tree))
    _ = _install_fake_docker(tmp_path, monkeypatch, fixture)
    proc = _run(tree.source)
    report = _report(proc)
    unreadable = [r for r in report["results"] if r["condition"] == "layout-unreadable"]
    assert unreadable == []
    assert proc.returncode == 0, proc.stdout


def test_current_definition_passes(tmp_path: Path, monkeypatch: Any) -> None:
    """The definition this devcontainer starts from passes every check."""
    tree, _ = _managed_source(tmp_path)
    fixture = _compose_fixture(
        tmp_path,
        target=_layout_target(tree),
        environment={
            "FINECODE_OTLP_ENDPOINT": "",
            "FINECODE_WM_AUTOSTART": "",
            "UV_CACHE_DIR": "/workspaces/finecode/.uv-cache",
        },
    )
    _ = _install_fake_docker(tmp_path, monkeypatch, fixture)
    proc = _run(tree.source)
    assert proc.returncode == 0, proc.stderr
    report = _report(proc)
    assert report["kind"] == "definition"
    assert report["format_version"] == 1
    assert all(r["outcome"] != "fail" for r in report["results"]), report
    assert report["definition_files"], report


def test_root_home_bind_fails_naming_it(tmp_path: Path, monkeypatch: Any) -> None:
    """A bind under the container user's home fails and names the mount."""
    tree, _ = _managed_source(tmp_path)
    fixture = _compose_fixture(
        tmp_path,
        target=_layout_target(tree),
        extra_volumes=[
            {
                "type": "bind",
                "source": "./.claude",
                "target": "/home/vscode/.claude",
            }
        ],
    )
    _ = _install_fake_docker(tmp_path, monkeypatch, fixture)
    proc = _run(tree.source)
    assert proc.returncode == 1, proc.stderr
    report = _report(proc)
    mounts = [r for r in report["results"] if r["check"] == "definition-mounts"]
    assert mounts, report
    assert mounts[0]["outcome"] == "fail"
    assert mounts[0]["condition"] == "root-home-mount"
    assert ".claude" in (mounts[0]["subject"] or "")


def test_credential_variable_in_remote_env_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A credential in the launcher environment fails like a compose one."""
    tree, _ = _managed_source(tmp_path)
    managed_json = tree.source / ".devcontainer" / "managed" / "devcontainer.json"
    document = cast(
        dict[str, Any], json.loads(managed_json.read_text(encoding="utf-8"))
    )
    remote = cast(dict[str, str], document["remoteEnv"])
    remote["SSH_AUTH_SOCK"] = "/tmp/forwarded.sock"
    _write_text(managed_json, json.dumps(document))
    fixture = _compose_fixture(tmp_path, target=_layout_target(tree))
    _ = _install_fake_docker(tmp_path, monkeypatch, fixture)
    proc = _run(tree.source)
    assert proc.returncode == 1, proc.stderr
    report = _report(proc)
    variables = [r for r in report["results"] if r["check"] == "definition-variables"]
    assert variables, report
    assert variables[0]["outcome"] == "fail"
    assert variables[0]["condition"] == "credential-variable"
    assert variables[0]["subject"] == "SSH_AUTH_SOCK"


def test_secrets_fail(tmp_path: Path, monkeypatch: Any) -> None:
    """A declared secret fails instead of reaching the boundary."""
    tree, _ = _managed_source(tmp_path)
    fixture = _compose_fixture(
        tmp_path, target=_layout_target(tree), top_secrets={"deploy-token": {}}
    )
    _ = _install_fake_docker(tmp_path, monkeypatch, fixture)
    proc = _run(tree.source)
    assert proc.returncode == 1, proc.stderr
    report = _report(proc)
    secrets = [r for r in report["results"] if r["check"] == "definition-secrets"]
    assert secrets, report
    assert secrets[0]["outcome"] == "fail"
    assert secrets[0]["condition"] == "secret-declared"


def test_compose_failure_is_reported_never_single_file_fallback(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A compose failure is reported, not worked around with one file."""
    tree, _ = _managed_source(tmp_path)
    fixture = _compose_fixture(tmp_path, target=_layout_target(tree))
    record = _install_fake_docker(tmp_path, monkeypatch, fixture)
    monkeypatch.setenv("FAKE_DOCKER_EXIT", "1")
    monkeypatch.setenv("FAKE_DOCKER_ERROR", "compose boom")
    proc = _run(tree.source)
    assert proc.returncode == 1, proc.stderr
    report = _report(proc)
    assert any(r["condition"] == "compose-config-failed" for r in report["results"]), (
        report
    )
    assert len(record.read_text(encoding="utf-8").splitlines()) == 1


REPO_ROOT = Path(__file__).resolve().parents[2]


def _real_scripts_source(tmp_path: Path) -> tuple[Any, Path]:
    """A managed source running copies of the real devcontainer scripts."""
    tree = make_managed_tree(tmp_path, name="ws")
    source = Path(str(tree.source))
    for name in (
        "setup-node.sh",
        "setup-installations.sh",
        "post-create-dev-workspace.sh",
        "setup-shell.sh",
        "setup-managed-clients.sh",
        "start-wm-server.sh",
    ):
        target = source / ".devcontainer" / name
        _write_text(
            target, (REPO_ROOT / ".devcontainer" / name).read_text(encoding="utf-8")
        )
    scripts_dir = source / "scripts"
    _write_text(
        scripts_dir / "setup-dev-workspace.sh",
        (REPO_ROOT / "scripts" / "setup-dev-workspace.sh").read_text(encoding="utf-8"),
    )
    managed = source / ".devcontainer" / "managed"
    _write_text(
        managed / "devcontainer.json",
        json.dumps(
            {
                "dockerComposeFile": ["docker-compose.managed.yml"],
                "service": "workspace",
                "remoteEnv": {},
                "postCreateCommand": "sh .devcontainer/setup-node.sh && sh .devcontainer/setup-installations.sh && sh .devcontainer/post-create-dev-workspace.sh && sh .devcontainer/setup-shell.sh",
                "postStartCommand": "sh .devcontainer/start-wm-server.sh",
            }
        ),
    )
    _write_text(managed / "docker-compose.managed.yml", "services: {}\n")
    return tree, source


def test_current_scripts_scanned_and_clean(tmp_path: Path, monkeypatch: Any) -> None:
    """The scripts this devcontainer starts from carry no credential use."""
    tree, source = _real_scripts_source(tmp_path)
    tree_target = _layout_target(tree)
    fixture = _compose_fixture(tmp_path, target=tree_target)
    _ = _install_fake_docker(tmp_path, monkeypatch, fixture)
    proc = _run(source)
    assert proc.returncode == 0, proc.stderr
    report = _report(proc)
    starts = [r for r in report["results"] if r["check"] == "start-scripts"]
    assert starts, report
    assert not any(r["outcome"] == "fail" for r in starts), report
    assert any(r["outcome"] == "pass" for r in starts), report


def test_nested_script_reference_fails_with_line(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A credential use in a nested script fails naming file and line."""
    tree = make_managed_tree(tmp_path, name="ws")
    source = tree.source
    managed = source / ".devcontainer" / "managed"
    _write_text(
        managed / "devcontainer.json",
        json.dumps(
            {
                "dockerComposeFile": ["docker-compose.managed.yml"],
                "service": "workspace",
                "remoteEnv": {},
                "postCreateCommand": "sh top.sh",
                "postStartCommand": "sh ok.sh",
            }
        ),
    )
    _write_text(managed / "docker-compose.managed.yml", "services: {}\n")
    _write_text(source / "top.sh", "#!/bin/sh\nsh sub/nested.sh\n")
    _write_text(source / "ok.sh", "#!/bin/sh\necho ok\n")
    _write_text(
        source / "sub" / "nested.sh",
        "#!/bin/sh\nexport GH_TOKEN=secret\n",
    )
    fixture = _compose_fixture(
        tmp_path, target=tree.wrapper.parent.parent.resolve().as_posix()
    )
    _ = _install_fake_docker(tmp_path, monkeypatch, fixture)
    proc = _run(source)
    assert proc.returncode == 1, proc.stderr
    report = _report(proc)
    starts = [r for r in report["results"] if r["check"] == "start-scripts"]
    assert starts, report
    fails = [r for r in starts if r["outcome"] == "fail"]
    assert fails, report
    assert fails[0]["condition"] == "credential-reference"
    assert "nested.sh:2" in (fails[0]["subject"] or "")


def test_report_shapes_and_credential_names_match_inside_script(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Both boundary scripts speak the same report and credential language."""
    del tmp_path, monkeypatch

    def _load(name: str, path: Path) -> Any:
        spec = importlib.util.spec_from_file_location(name, str(path))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module

    repo_scripts = Path(__file__).resolve().parents[2] / "scripts"
    inside = _load("boundary_inside_drift", repo_scripts / "check_boundary_inside.py")
    definition = _load(
        "boundary_definition_drift", repo_scripts / "check_boundary_definition.py"
    )
    assert set(inside.CheckResult.__annotations__) == set(
        definition.CheckResult.__annotations__
    )
    assert set(typing.get_args(inside.PropertyName)) == set(
        typing.get_args(definition.PropertyName)
    )
    assert set(typing.get_args(inside.CheckName)) == set(
        typing.get_args(definition.CheckName)
    )
    assert inside.CREDENTIAL_EXACT == definition.CREDENTIAL_EXACT
    assert inside.CREDENTIAL_PREFIXES == definition.CREDENTIAL_PREFIXES
    names = [
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "SSH_AUTH_SOCK",
        "UV_PUBLISH_TOKEN",
        "TWINE_PASSWORD",
        "FINECODE_SERVICE_CONFIG_REPOSITORY_CREDENTIALS_BY_REPOSITORY",
        "PATH",
        "HOME",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "FINECODE_OTLP_ENDPOINT",
        "FINECODE_SERVICE_CONFIG_REPOSITORY",
    ]
    for name in names:
        assert inside.is_credential_name(name) == definition.is_credential_name(name), (
            name
        )


HUB_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "hub-definition.json"
HUB_LAYOUT = "/workspaces/finecode-layout"
HUB_HELD = "/workspaces/finecode-layout/finecode/main"


def _run_hub(definition: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--hub-definition",
            str(definition),
            "--layout-root",
            HUB_LAYOUT,
            "--held",
            HUB_HELD,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _hub_document() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(HUB_FIXTURE.read_text(encoding="utf-8")))


def _write_hub(tmp_path: Path, document: dict[str, Any]) -> Path:
    path = tmp_path / "hub-definition.json"
    _write_text(path, json.dumps(document))
    return path


def test_hub_definition_with_hiding_and_endpoint_mounts_passes() -> None:
    """A Hub generated definition passes with its hiding and endpoint mounts."""
    proc = _run_hub(HUB_FIXTURE)
    report = _report(proc)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not [r for r in report["results"] if r["outcome"] == "fail"]


def test_hub_definition_with_an_extra_mount_fails_extra_mount(tmp_path: Path) -> None:
    document = _hub_document()
    document["services"]["workspace"]["volumes"].append(
        {"type": "bind", "source": "/etc", "target": "/etc"}
    )
    proc = _run_hub(_write_hub(tmp_path, document))
    report = _report(proc)
    assert proc.returncode == 1
    assert any(
        r["condition"] == "extra-mount" and r["outcome"] == "fail"
        for r in report["results"]
    )


def test_hiding_the_held_wrapper_or_shared_fails(tmp_path: Path) -> None:
    for target in (HUB_HELD, HUB_LAYOUT + "/.shared"):
        document = _hub_document()
        document["services"]["workspace"]["volumes"].append(
            {"type": "tmpfs", "target": target, "read_only": True}
        )
        proc = _run_hub(_write_hub(tmp_path, document))
        report = _report(proc)
        assert proc.returncode == 1, target
        assert any(
            r["condition"] == "extra-mount" and r["outcome"] == "fail"
            for r in report["results"]
        ), target


def test_source_mode_still_refuses_extra_mounts(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Guard: the --source mode still refuses an extra mount."""
    tree, _ = _managed_source(tmp_path)
    fixture = _compose_fixture(
        tmp_path,
        target=_layout_target(tree),
        extra_volumes=[{"type": "bind", "source": "/etc", "target": "/etc"}],
    )
    _ = _install_fake_docker(tmp_path, monkeypatch, fixture)
    proc = _run(tree.source)
    report = _report(proc)
    assert proc.returncode == 1
    assert any(
        r["condition"] == "extra-mount" and r["outcome"] == "fail"
        for r in report["results"]
    )
