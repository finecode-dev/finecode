"""The Docker adapter against a stub ``docker`` executable (Task 4.6)."""

from __future__ import annotations

import json
import time
import typing
from collections.abc import Mapping
from pathlib import Path

import pytest

from finecode_hub.boundaries.docker import DockerEngine, find_docker
from finecode_hub.boundaries.engine import (
    ComposeProject,
    EngineAbsent,
    EngineCommandFailed,
    EngineUnavailable,
)
from tests.support.stub_docker import install_stub_docker


def _setup(
    tmp_path: Path,
    fixture: dict[str, object],
    extra_env: Mapping[str, str] | None = None,
) -> tuple[DockerEngine, Path, Path]:
    bin_dir = tmp_path / "bin"
    stub = install_stub_docker(bin_dir)
    log = tmp_path / "stub.log"
    fixture_path = tmp_path / "fixture.json"
    _ = fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "STUB_LOG": str(log),
        "STUB_FIXTURE": str(fixture_path),
    }
    if extra_env:
        env.update(extra_env)
    engine = DockerEngine(stub, environment=env, work_dir=work, call_bound_s=5.0)
    return engine, log, work


def _log_entries(log: Path) -> list[dict[str, object]]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


async def test_every_call_runs_from_the_work_dir_with_the_server_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCKER_HOST", "tcp://evil")
    monkeypatch.setenv("COMPOSE_FILE", "/evil.yml")
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "evil")
    monkeypatch.setenv("MARKER_SECRET", "evil")
    engine, log, work = _setup(tmp_path, {"ps": {"stdout": ""}})
    env_path = tmp_path / "bin" / "docker"
    assert await engine.list_containers() == ()
    entries = _log_entries(log)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["cwd"] == str(work)
    env = entry["env"]
    assert isinstance(env, dict)
    for forbidden in (
        "DOCKER_HOST",
        "COMPOSE_FILE",
        "COMPOSE_PROJECT_NAME",
        "MARKER_SECRET",
    ):
        assert forbidden not in env
    assert find_docker({"PATH": str(env_path.parent)}) == env_path


async def test_create_never_recreates_and_never_pulls(tmp_path: Path) -> None:
    engine, log, _work = _setup(
        tmp_path,
        {
            "compose_create": {"stdout": ""},
            "compose_ps": {"stdout": "abc123containerid\n"},
        },
    )
    project_file = tmp_path / "boundaries" / "compose.json"
    project_file.parent.mkdir(parents=True)
    _ = project_file.write_text("{}", encoding="utf-8")
    project = ComposeProject(
        name="fch-abc", file=project_file, directory=project_file.parent
    )
    container_id = await engine.create(project)
    assert container_id == "abc123containerid"
    argv_seen: list[list[str]] = [
        typing.cast(list[str], entry["argv"]) for entry in _log_entries(log)
    ]
    create_argv = next(argv for argv in argv_seen if "create" in argv)
    assert create_argv[-4:] == ["create", "--no-recreate", "--pull", "never"]
    assert all("up" not in argv for argv in argv_seen)


async def test_exec_passes_env_and_argv_as_separate_arguments(tmp_path: Path) -> None:
    engine, log, _work = _setup(tmp_path, {"exec": {"stdout": "done"}})
    result = await engine.exec(
        "cid",
        ["sh", "-c", "; rm -rf /"],
        user="vscode",
        workdir="/work",
        env={"A": "img;$(x)"},
        bound_s=5.0,
    )
    assert result.exit_status == 0
    assert result.output_tail == "done"
    entries = _log_entries(log)
    argv = entries[0]["argv"]
    assert isinstance(argv, list)
    assert argv[:2] == ["exec", "cid"] or argv[:2] == ["exec", "--user"]
    assert "; rm -rf /" in argv
    assert "img;$(x)" in " ".join(str(a) for a in argv)
    assert "--env" in argv
    assert "A=img;$(x)" in argv


async def test_inconsistent_or_unparseable_answers_are_unavailable(
    tmp_path: Path,
) -> None:
    engine, _log, _work = _setup(
        tmp_path,
        {"ps": {"stdout": "id1\n"}, "inspect": {"stdout": "[]"}},
    )
    with pytest.raises(EngineUnavailable):
        _ = await engine.list_containers()

    engine2, _log2, _work2 = _setup(
        tmp_path / "second",
        {"ps": {"stdout": "id1\n"}, "inspect": {"stdout": "not json"}},
    )
    with pytest.raises(EngineUnavailable):
        _ = await engine2.list_containers()


async def test_a_hanging_engine_call_ends_at_its_bound(tmp_path: Path) -> None:
    engine, _log, _work = _setup(tmp_path, {"ps": {"stdout": "", "sleep_s": 10}})
    engine = DockerEngine(
        install_stub_docker(tmp_path / "bin"),
        environment={
            "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin",
            "STUB_FIXTURE": str(tmp_path / "fixture.json"),
        },
        work_dir=_work,
        call_bound_s=0.5,
    )
    started = time.monotonic()
    with pytest.raises(EngineUnavailable):
        _ = await engine.list_containers()
    assert time.monotonic() - started < 3.0


async def test_missing_docker_is_unavailable(tmp_path: Path) -> None:
    engine = DockerEngine(None, environment={}, work_dir=tmp_path)
    with pytest.raises(EngineUnavailable, match="docker not found"):
        _ = await engine.list_containers()


async def test_pull_refusal_names_the_image_with_the_output_tail(
    tmp_path: Path,
) -> None:
    engine, _log, _work = _setup(
        tmp_path, {"pull": {"exit": 1, "stderr": "manifest unknown for img:1"}}
    )
    with pytest.raises(EngineCommandFailed) as exc_info:
        _ = await engine.pull("img:1")
    assert "manifest unknown" in exc_info.value.output_tail
    assert "pull" in exc_info.value.argv


async def test_hub_labels_are_parsed_and_others_ignored(tmp_path: Path) -> None:
    """Hub labels are exposed sorted so services can be found by product."""
    payload = json.dumps(
        [
            {
                "Id": "cid1",
                "Name": "/x",
                "Image": "sha256:abc",
                "State": {"Status": "running"},
                "Config": {
                    "Labels": {
                        "dev.finecode.hub.service-product": "p1",
                        "dev.finecode.hub.service": "falkordb",
                        "com.docker.compose.project": "fchs-abc",
                        "other": 1,
                    }
                },
                "Mounts": [],
            }
        ]
    )
    engine, _log, _work = _setup(
        tmp_path, {"ps": {"stdout": "cid1\n"}, "inspect": {"stdout": payload}}
    )
    containers = await engine.list_containers()
    assert containers[0].hub_labels == (
        ("dev.finecode.hub.service", "falkordb"),
        ("dev.finecode.hub.service-product", "p1"),
    )


async def test_missing_docker_raises_engine_absent(tmp_path: Path) -> None:
    """An absent docker program is distinguishable from an unanswering engine."""
    engine = DockerEngine(None, environment={}, work_dir=tmp_path)
    with pytest.raises(EngineAbsent):
        _ = await engine.list_containers()
    with pytest.raises(EngineUnavailable):
        _ = await engine.list_containers()


async def test_ensure_network_creates_with_labels_then_accepts_it(
    tmp_path: Path,
) -> None:
    """The services network is created once with the product label."""
    engine, log, _work = _setup(
        tmp_path,
        {
            "network_inspect": {"exit": 1, "stderr": "Error: No such network: fchs-x"},
            "network_create": {"stdout": "abc\n"},
        },
    )
    await engine.ensure_network("fchs-x", {"dev.finecode.hub.service-product": "p"})
    labelled = json.dumps(
        [{"Name": "fchs-x", "Labels": {"dev.finecode.hub.service-product": "p"}}]
    )
    _ = (tmp_path / "fixture.json").write_text(
        json.dumps({"network_inspect": {"stdout": labelled}}), encoding="utf-8"
    )
    await engine.ensure_network("fchs-x", {"dev.finecode.hub.service-product": "p"})
    argv_seen = [typing.cast(list[str], e["argv"]) for e in _log_entries(log)]
    creates = [a for a in argv_seen if a[:2] == ["network", "create"]]
    assert creates == [
        ["network", "create", "--label", "dev.finecode.hub.service-product=p", "fchs-x"]
    ]


async def test_ensure_network_refuses_a_foreign_network(tmp_path: Path) -> None:
    """A network of the same name without the label must not be reused."""
    payload = json.dumps([{"Name": "fchs-x", "Labels": {"other": "1"}}])
    engine, _log, _work = _setup(tmp_path, {"network_inspect": {"stdout": payload}})
    with pytest.raises(EngineCommandFailed) as exc:
        await engine.ensure_network("fchs-x", {"dev.finecode.hub.service-product": "p"})
    assert "fchs-x" in exc.value.output_tail or "fchs-x" in " ".join(exc.value.argv)
