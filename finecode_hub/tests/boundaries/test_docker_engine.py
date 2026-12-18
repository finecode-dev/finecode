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
    PublishedPort,
)
from tests.support.fake_engine import FakeEngine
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


def _inspect_payload(ports: object, *, include_networks: bool = True) -> str:
    entry: dict[str, object] = {
        "Id": "cid1",
        "Name": "/x",
        "Image": "sha256:abc",
        "State": {"Status": "running"},
        "Config": {"Labels": {}},
        "Mounts": [],
    }
    if include_networks:
        entry["NetworkSettings"] = {"Ports": ports}
    return json.dumps([entry])


async def test_stop_allows_the_whole_grace_period_before_the_call_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A container that ignores SIGTERM takes the full grace to stop; that is not a failure."""
    engine, _log, _work = _setup(tmp_path, {"stop": {"stdout": ""}})
    bounds: list[float | None] = []
    real_run = engine._run  # pyright: ignore[reportPrivateUsage]

    async def recording_run(
        args: typing.Sequence[str],
        *,
        bound_s: float | None = None,
        **kwargs: typing.Any,
    ) -> typing.Any:
        bounds.append(bound_s)
        return await real_run(args, bound_s=bound_s, **kwargs)

    monkeypatch.setattr(engine, "_run", recording_run)
    await engine.stop("cid", 30.0)
    assert len(bounds) == 1
    assert bounds[0] is not None and bounds[0] > 30.0


async def test_exposed_but_unpublished_port_reads_as_none_published(
    tmp_path: Path,
) -> None:
    """Docker reports an image's EXPOSEd, unpublished port as `"6379/tcp": null`."""
    payload = _inspect_payload(
        {"6379/tcp": None, "3000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "49153"}]}
    )
    engine, _log, _work = _setup(
        tmp_path, {"ps": {"stdout": "cid1\n"}, "inspect": {"stdout": payload}}
    )
    containers = await engine.list_containers()
    assert containers[0].published == (
        PublishedPort(
            private_port=3000, protocol="tcp", host_ip="127.0.0.1", host_port=49153
        ),
    )


async def test_published_ports_are_parsed_and_absent_map_is_empty(
    tmp_path: Path,
) -> None:
    """Published ports come from inspect; absent maps read as none."""
    payload = _inspect_payload(
        {"3000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "49153"}]}
    )
    engine, _log, _work = _setup(
        tmp_path, {"ps": {"stdout": "cid1\n"}, "inspect": {"stdout": payload}}
    )
    containers = await engine.list_containers()
    published = containers[0].published
    assert published == (
        PublishedPort(
            private_port=3000, protocol="tcp", host_ip="127.0.0.1", host_port=49153
        ),
    )

    for label, ports, include in (
        ("null", None, True),
        ("missing", None, False),
    ):
        payload = _inspect_payload(ports, include_networks=include)
        engine, _log, _work = _setup(
            tmp_path / label,
            {"ps": {"stdout": "cid1\n"}, "inspect": {"stdout": payload}},
        )
        containers = await engine.list_containers()
        assert containers[0].published == ()

    bad = _inspect_payload({"3000/tcp": "oops"})
    engine, _log, _work = _setup(
        tmp_path / "bad",
        {"ps": {"stdout": "cid1\n"}, "inspect": {"stdout": bad}},
    )
    with pytest.raises(EngineUnavailable):
        _ = await engine.list_containers()


async def test_copy_in_runs_docker_cp_and_raises_on_failure(tmp_path: Path) -> None:
    """`copy_in` copies one file into a container and names refusals."""
    source = tmp_path / "config.yaml"
    _ = source.write_text("key: value\n", encoding="utf-8")
    engine, log, _work = _setup(tmp_path, {"cp": {"stdout": ""}})
    await engine.copy_in("cid1", source, "/otel-lgtm/otelcol-config.yaml")
    argv_seen = [typing.cast(list[str], e["argv"]) for e in _log_entries(log)]
    assert argv_seen == [["cp", str(source), "cid1:/otel-lgtm/otelcol-config.yaml"]]

    failing, _log, _work = _setup(
        tmp_path / "fail", {"cp": {"exit": 1, "stderr": "no such container"}}
    )
    with pytest.raises(EngineCommandFailed):
        await failing.copy_in("cid1", source, "/dest")


async def test_remove_volume_treats_no_such_volume_as_done(tmp_path: Path) -> None:
    """Removing an absent volume succeeds; other refusals are named."""
    engine, log, _work = _setup(
        tmp_path,
        {"volume": {"exit": 1, "stderr": "Error: remove proj_data: no such volume"}},
    )
    await engine.remove_volume("proj_data")
    argv_seen = [typing.cast(list[str], e["argv"]) for e in _log_entries(log)]
    assert argv_seen == [["volume", "rm", "proj_data"]]

    failing, _log, _work = _setup(
        tmp_path / "fail",
        {"volume": {"exit": 1, "stderr": "volume is in use"}},
    )
    with pytest.raises(EngineCommandFailed):
        await failing.remove_volume("proj_data")


async def test_fake_engine_publishes_copies_and_removes_volumes(tmp_path: Path) -> None:
    """The fake assigns host ports, records copies and drops volumes."""
    project_file = tmp_path / "compose.json"
    _ = project_file.write_text(
        json.dumps(
            {
                "services": {
                    "otel": {
                        "image": "img:1",
                        "labels": {"dev.finecode.hub.service-product": "p"},
                        "ports": [
                            {"target": 3000, "host_ip": "127.0.0.1", "protocol": "tcp"}
                        ],
                        "volumes": [
                            {"type": "volume", "source": "data", "target": "/data"}
                        ],
                    }
                },
                "volumes": {"data": {}},
                "networks": {},
            }
        ),
        encoding="utf-8",
    )
    project = ComposeProject(name="fchs-otel", file=project_file, directory=tmp_path)
    fake = FakeEngine()
    container_id = await fake.create(project)
    source = tmp_path / "config.yaml"
    _ = source.write_bytes(b"copied-bytes")
    await fake.copy_in(container_id, source, "/dest/config.yaml")
    assert fake.copies == [(container_id, "/dest/config.yaml", b"copied-bytes")]

    await fake.start(container_id)
    published = fake.containers[container_id].published
    assert len(published) == 1
    assert published[0].private_port == 3000
    assert published[0].host_ip == "127.0.0.1"
    assert published[0].host_port > 0

    volume_name = "fchs-otel_data"
    assert volume_name in fake.volumes
    await fake.remove_volume(volume_name)
    assert volume_name not in fake.volumes
    await fake.remove_volume(volume_name)

    fake.fail_on.add("copy_in")
    with pytest.raises(EngineCommandFailed):
        await fake.copy_in(container_id, source, "/dest/other.yaml")
