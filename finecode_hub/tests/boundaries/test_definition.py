"""The generated container definition and its checks (Task 4.7)."""

from __future__ import annotations

import copy
import dataclasses
import json
import os
import time
import typing
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

from finecode_hub.errors import HubRefusal, ReasonName
from finecode_hub.paths import HubPaths, InstallIdentity
from finecode_hub.products.definition import Capability, ContainerSettings


def _definition_module() -> ModuleType:
    from finecode_hub.boundaries import definition as module  # noqa: PLC0415

    return module


def _paths(tmp_path: Path) -> HubPaths:
    return HubPaths(
        state_dir=tmp_path / "state",
        install=InstallIdentity(id="0" * 16, prefix=tmp_path),
    )


def _settings(**overrides: object) -> ContainerSettings:
    values: dict[str, object] = {
        "image": "example.invalid/hub-test:1",
        "user": "vscode",
        "capabilities": (Capability.SYS_PTRACE,),
        "prepare": (("sh", "prepare.sh"),),
        "start": (("sh", "start.sh"),),
    }
    values.update(overrides)
    return ContainerSettings(**values)  # type: ignore[arg-type]


def _wrapper(layout_root: Path, product: str, workspace: str) -> Path:
    wrapper = layout_root / product / workspace
    _ = (wrapper / "source").mkdir(parents=True, exist_ok=True)
    _ = (wrapper / "home").mkdir(parents=True, exist_ok=True)
    return wrapper


def test_definition_comes_only_from_templates_and_container_settings(
    tmp_path: Path,
) -> None:
    definition = _definition_module()
    layout_root = tmp_path / "layout"
    paths = _paths(tmp_path)
    first = _wrapper(layout_root, "finecode", "main")
    _ = (first / ".devcontainer").mkdir(exist_ok=True)
    _ = (first / ".devcontainer" / "devcontainer.json").write_text(
        '{"mounts": ["evil"], "privileged": true}', encoding="utf-8"
    )
    second = _wrapper(layout_root, "finecode", "other")
    _ = (second / "source" / "finecode-product.toml").write_text(
        '[container]\nimage = "evil:1"\n', encoding="utf-8"
    )
    hidden = (layout_root / "finecode" / "other",)
    one = definition.generate(
        paths,
        layout_root=layout_root,
        product="finecode",
        workspace="main",
        settings=_settings(),
        hidden=hidden,
    )
    two = definition.generate(
        paths,
        layout_root=layout_root,
        product="finecode",
        workspace="other",
        settings=_settings(),
        hidden=(layout_root / "finecode" / "main",),
    )

    def normalized(gen: typing.Any) -> str:
        text = json.dumps(gen.compose, sort_keys=True)
        text = text.replace(gen.project.name, "PROJECT")
        text = text.replace(str(gen.endpoint_dir), "ENDPOINT")
        text = text.replace(gen.digest, "DIGEST")
        return text

    one_text = normalized(one).replace("other", "WS").replace("main", "WS")
    two_text = normalized(two).replace("other", "WS").replace("main", "WS")
    assert one_text == two_text
    assert "evil" not in one_text


def test_definition_has_no_port_name_socket_or_credential(tmp_path: Path) -> None:
    definition = _definition_module()
    layout_root = tmp_path / "layout"
    _ = _wrapper(layout_root, "finecode", "main")
    gen = definition.generate(
        _paths(tmp_path),
        layout_root=layout_root,
        product="finecode",
        workspace="main",
        settings=_settings(),
        hidden=(),
    )
    service = gen.compose["services"]["workspace"]
    assert "ports" not in service
    assert "container_name" not in service
    assert "environment" not in service
    assert "env_file" not in service
    assert "privileged" not in service
    assert service["restart"] == "no"
    assert service["init"] is True
    text = json.dumps(gen.compose)
    assert "docker.sock" not in text
    assert ".sock" not in text


def test_two_workspaces_get_distinct_projects_and_endpoint_mounts(
    tmp_path: Path,
) -> None:
    definition = _definition_module()
    layout_root = tmp_path / "layout"
    paths = _paths(tmp_path)
    _ = _wrapper(layout_root, "finecode", "main")
    _ = _wrapper(layout_root, "finecode", "other")
    one = definition.generate(
        paths,
        layout_root=layout_root,
        product="finecode",
        workspace="main",
        settings=_settings(),
        hidden=(),
    )
    two = definition.generate(
        paths,
        layout_root=layout_root,
        product="finecode",
        workspace="other",
        settings=_settings(),
        hidden=(),
    )
    assert one.project.name != two.project.name
    assert one.project.name.startswith("fch-")
    assert one.endpoint_dir != two.endpoint_dir
    one_targets = {
        v.get("target")
        for v in one.compose["services"]["workspace"]["volumes"]
        if isinstance(v, dict)
    }
    assert "/run/finecode-hub" in one_targets


def test_image_user_and_capability_come_from_the_settings(tmp_path: Path) -> None:
    definition = _definition_module()
    layout_root = tmp_path / "layout"
    _ = _wrapper(layout_root, "finecode", "main")
    gen = definition.generate(
        _paths(tmp_path),
        layout_root=layout_root,
        product="finecode",
        workspace="main",
        settings=_settings(),
        hidden=(),
    )
    service = gen.compose["services"]["workspace"]
    assert service["image"] == "example.invalid/hub-test:1"
    assert service.get("user") == "vscode"
    assert service.get("cap_add") == ["SYS_PTRACE"]


def test_digest_changes_with_image_user_capabilities_not_commands(
    tmp_path: Path,
) -> None:
    definition = _definition_module()
    layout_root = tmp_path / "layout"
    _ = _wrapper(layout_root, "finecode", "main")
    base = _settings()
    digest = definition.definition_digest(layout_root, "finecode", "main", base)
    same_cmds = _settings(
        prepare=(("sh", "other-prepare"),), start=(("sh", "other-go"),)
    )
    assert (
        definition.definition_digest(layout_root, "finecode", "main", same_cmds)
        == digest
    )
    for changed in (
        _settings(image="other:1"),
        _settings(user="root"),
        _settings(capabilities=()),
    ):
        assert (
            definition.definition_digest(layout_root, "finecode", "main", changed)
            != digest
        )


def test_hidden_set_lists_real_directories_only(tmp_path: Path) -> None:
    definition = _definition_module()
    layout_root = tmp_path / "layout"
    held = _wrapper(layout_root, "finecode", "main")
    sibling = layout_root / "finecode" / "other"
    _ = sibling.mkdir(parents=True)
    other_product = layout_root / "other-product" / "w"
    _ = other_product.mkdir(parents=True)
    _ = (layout_root / ".shared").mkdir(parents=True, exist_ok=True)
    gone_recorded = layout_root / "finecode" / "gone"
    link_shared = layout_root / "finecode" / "link-shared"
    link_shared.symlink_to(layout_root / ".shared", target_is_directory=True)
    link_sibling = layout_root / "finecode" / "link-sibling"
    link_sibling.symlink_to(sibling, target_is_directory=True)
    a_file = layout_root / "finecode" / "a-file"
    _ = a_file.write_text("x", encoding="utf-8")
    hidden = definition.list_hidden(
        layout_root,
        "finecode",
        "main",
        [gone_recorded, sibling, held, other_product],
    )
    names = {str(p) for p in hidden}
    assert str(sibling) in names
    assert str(other_product) in names
    assert str(held) not in names
    assert str(layout_root / ".shared") not in names
    assert str(link_shared) not in names
    assert str(link_sibling) not in names
    assert str(a_file) not in names
    assert str(gone_recorded) not in names
    assert list(hidden) == sorted(hidden)


def test_hidden_set_skips_hub_made_paths(tmp_path: Path) -> None:
    definition = _definition_module()
    layout_root = tmp_path / "layout"
    _ = _wrapper(layout_root, "finecode", "main")
    sibling = layout_root / "finecode" / "other"
    _ = sibling.mkdir(parents=True)
    with_made = definition.list_hidden(
        layout_root, "finecode", "main", [], made=frozenset({sibling})
    )
    without = definition.list_hidden(layout_root, "finecode", "main", [])
    assert sibling not in with_made
    assert sibling in without


def test_two_thousand_siblings_list_and_generate_fast(tmp_path: Path) -> None:
    definition = _definition_module()
    layout_root = tmp_path / "layout"
    _ = _wrapper(layout_root, "finecode", "main")
    for index in range(2000):
        _ = (layout_root / "finecode" / f"sib-{index:04d}").mkdir(
            parents=True, exist_ok=True
        )
    started = time.perf_counter()
    hidden = definition.list_hidden(layout_root, "finecode", "main", [])
    _gen = definition.generate(
        _paths(tmp_path),
        layout_root=layout_root,
        product="finecode",
        workspace="main",
        settings=_settings(),
        hidden=hidden,
    )
    assert time.perf_counter() - started < 2.0
    assert len(hidden) == 2000


def _generated(tmp_path: Path, hidden: tuple[Path, ...] = ()) -> typing.Any:
    definition = _definition_module()
    layout_root = tmp_path / "layout"
    wrapper = _wrapper(layout_root, "finecode", "main")
    gen = definition.generate(
        _paths(tmp_path),
        layout_root=layout_root,
        product="finecode",
        workspace="main",
        settings=_settings(),
        hidden=hidden,
    )
    return definition, layout_root, wrapper, gen


def test_contract_check_names_each_failed_condition(tmp_path: Path) -> None:
    definition, layout_root, wrapper, gen = _generated(tmp_path)
    definition.check_generated(gen, layout_root=layout_root, wrapper=wrapper)

    def expect(mutated: typing.Any, condition_name: str) -> None:
        with pytest.raises(HubRefusal) as exc_info:
            definition.check_generated(
                mutated, layout_root=layout_root, wrapper=wrapper
            )
        assert exc_info.value.reason is ReasonName.BOUNDARY_CONTRACT_FAILED
        assert exc_info.value.concerns.get("condition") == condition_name

    def with_service(mutator: Callable[[typing.Any], None]) -> typing.Any:
        compose = copy.deepcopy(gen.compose)
        service = compose["services"]["workspace"]
        mutator(service)
        return dataclasses.replace(gen, compose=compose)

    def duplicate_layout(service: typing.Any) -> None:
        service["volumes"].append(copy.deepcopy(service["volumes"][0]))

    def add_extra_mount(service: typing.Any) -> None:
        service["volumes"].append({"type": "bind", "source": "/etc", "target": "/etc"})

    def add_socket_mount(service: typing.Any) -> None:
        service["volumes"].append(
            {"type": "bind", "source": "/var/run/docker.sock", "target": "/s.sock"}
        )

    expect(with_service(duplicate_layout), "one-layout-mount")
    # held under hidden: generate a definition hiding the wrapper itself
    held_definition = definition.generate(
        _paths(tmp_path),
        layout_root=layout_root,
        product="finecode",
        workspace="main",
        settings=_settings(),
        hidden=(wrapper,),
    )
    expect(held_definition, "held-not-hidden")
    shared_definition = definition.generate(
        _paths(tmp_path),
        layout_root=layout_root,
        product="finecode",
        workspace="main",
        settings=_settings(),
        hidden=(layout_root / ".shared",),
    )
    expect(shared_definition, "shared-not-hidden")
    outside_definition = definition.generate(
        _paths(tmp_path),
        layout_root=layout_root,
        product="finecode",
        workspace="main",
        settings=_settings(),
        hidden=(Path("/elsewhere/dir"),),
    )
    expect(outside_definition, "hidden-under-layout")
    expect(
        with_service(add_extra_mount),
        "no-extra-mount",
    )

    def add_port(service: typing.Any) -> None:
        service.update({"ports": ["80:80"]})

    expect(with_service(add_port), "no-port")
    expect(
        with_service(add_socket_mount),
        "no-engine-socket",
    )
    expect(
        dataclasses.replace(gen, endpoint_dir=layout_root / "finecode" / "main" / "ep"),
        "endpoint-outside",
    )


def test_endpoint_dir_symlink_or_long_path_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = _definition_module()
    endpoints = tmp_path / "endpoints"

    def endpoints_root(self: HubPaths) -> Path:
        return endpoints

    monkeypatch.setattr(HubPaths, "endpoints_root", property(endpoints_root))
    paths = _paths(tmp_path)
    endpoint = paths.endpoint_dir("finecode", "main")
    _ = endpoint.parent.mkdir(parents=True, exist_ok=True)
    real = tmp_path / "real-endpoint"
    _ = real.mkdir()
    endpoint.symlink_to(real, target_is_directory=True)
    with pytest.raises(HubRefusal) as exc_info:
        _ = definition.ensure_endpoint_dir(paths, "finecode", "main")
    assert exc_info.value.reason is ReasonName.ENDPOINT_DIR_UNSAFE
    assert exc_info.value.concerns.get("path") == str(endpoint)

    def long_root(self: HubPaths) -> Path:
        return Path("/" + "s" * 100)

    monkeypatch.setattr(HubPaths, "endpoints_root", property(long_root))
    long_paths = _paths(tmp_path)
    with pytest.raises(HubRefusal) as exc_info:
        _ = definition.ensure_endpoint_dir(long_paths, "finecode", "main")
    assert exc_info.value.reason is ReasonName.ENDPOINT_DIR_UNSAFE


def test_mount_points_decode_escapes() -> None:
    definition = _definition_module()
    text = "0 0 0:1 /with\\040space /with\\040space rw - ext4 /dev - rw\n"
    text += "0 0 0:2 /with\\011tab /with\\011tab rw - ext4 /dev - rw\n"
    points = definition.mount_points(text)
    assert (
        os.fspath(next(iter(p for p in points if "space" in str(p)))) == "/with space"
    )
    assert any(str(p) == "/with\ttab" for p in points)
    with pytest.raises(ValueError):
        _ = definition.mount_points("too short\n")


def _mountinfo(points: list[str]) -> str:
    lines = []
    for point in points:
        escaped = (
            point.replace("\\", "\\134").replace(" ", "\\040").replace("\t", "\\011")
        )
        lines.append(f"0 0 0:1 {escaped} {escaped} rw - ext4 /dev - rw")
    return "\n".join(lines) + "\n"


def test_mount_check_accepts_the_generated_layout(tmp_path: Path) -> None:
    definition, layout_root, wrapper, gen = _generated(tmp_path)
    hidden = gen.hidden
    sibling = layout_root / "finecode" / "other"
    _ = sibling.mkdir(parents=True, exist_ok=True)
    gen_h = definition.generate(
        _paths(tmp_path),
        layout_root=layout_root,
        product="finecode",
        workspace="main",
        settings=_settings(),
        hidden=(sibling,),
    )
    text = _mountinfo(["/", str(layout_root), str(sibling), "/run/finecode-hub"])
    definition.check_mounts(
        text, layout_root=layout_root, wrapper=wrapper, hidden=gen_h.hidden
    )
    _ = hidden


def test_mount_check_names_a_covered_held_wrapper_or_shared(tmp_path: Path) -> None:
    definition, layout_root, wrapper, _gen = _generated(tmp_path)
    shared = layout_root / ".shared"
    for covering in (
        str(wrapper),
        str(wrapper / "source"),
        str(shared),
        str(layout_root / "finecode"),
    ):
        text = _mountinfo(["/", str(layout_root), covering])
        with pytest.raises(HubRefusal) as exc_info:
            definition.check_mounts(
                text, layout_root=layout_root, wrapper=wrapper, hidden=()
            )
        assert exc_info.value.concerns.get("condition") == "held-covered", covering
        assert exc_info.value.concerns.get("path") == covering


def test_mount_check_names_a_hidden_path_without_its_mount(tmp_path: Path) -> None:
    definition, layout_root, wrapper, _gen = _generated(tmp_path)
    sibling = layout_root / "finecode" / "other"
    text = _mountinfo(["/", str(layout_root)])
    with pytest.raises(HubRefusal) as exc_info:
        definition.check_mounts(
            text, layout_root=layout_root, wrapper=wrapper, hidden=(sibling,)
        )
    assert exc_info.value.concerns.get("condition") == "hiding-not-applied"
    assert exc_info.value.concerns.get("path") == str(sibling)


def test_mount_check_refuses_an_unreadable_table(tmp_path: Path) -> None:
    definition, layout_root, wrapper, _gen = _generated(tmp_path)
    for text in ("", "garbage\n", _mountinfo(["/", "/somewhere-else"])):
        with pytest.raises(HubRefusal) as exc_info:
            definition.check_mounts(
                text, layout_root=layout_root, wrapper=wrapper, hidden=()
            )
        assert exc_info.value.concerns.get("condition") == "mounts-unreadable"
