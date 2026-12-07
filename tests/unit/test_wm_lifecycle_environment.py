"""Clients build the defined environment before spawning the WM."""

from __future__ import annotations

import pathlib
from types import SimpleNamespace
from typing import Any

import pytest

from finecode.wm_server import wm_lifecycle
from finecode_common.workspace_environment import WorkspaceEnvironmentRefused


def _patch_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    cache = tmp_path / "cache"

    def _fake_cache_dir() -> pathlib.Path:
        return cache

    monkeypatch.setattr(wm_lifecycle, "_cache_dir", _fake_cache_dir)
    return cache


def _fake_ref(wrapper: pathlib.Path) -> Any:
    return SimpleNamespace(wrapper=wrapper, layout_root=wrapper.parent)


def test_ensure_running_passes_defined_environment_and_flag(tmp_path, monkeypatch) -> None:
    """A shared spawn carries the built mapping and the applied marker."""
    wrapper = tmp_path / "wrapper"
    wrapper.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    _patch_cache(monkeypatch, tmp_path)
    captured: dict[str, Any] = {}
    monkeypatch.setattr(wm_lifecycle, "is_running", lambda: bool(captured))
    monkeypatch.setattr(
        "finecode_common.env_layout.workspace_of_interpreter",
        lambda prefix: _fake_ref(wrapper),
    )
    defined = {"HOME": str(wrapper / "home"), "PATH": "/x"}
    calls: list[pathlib.Path] = []

    def _fake_build(w: pathlib.Path, **kwargs: Any) -> dict[str, str]:
        calls.append(pathlib.Path(w))
        return dict(defined)

    monkeypatch.setattr(
        "finecode_common.workspace_environment.build_workspace_environment",
        _fake_build,
    )

    class _FakePopen:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured["args"] = args
            captured["kwargs"] = kwargs

    monkeypatch.setattr(wm_lifecycle.subprocess, "Popen", _FakePopen)
    wm_lifecycle.ensure_running(source)
    assert calls == [wrapper]
    raw_cmd = captured["kwargs"].get("command")
    if raw_cmd is None:
        raw_cmd = captured["args"][0] if captured["args"] else []
    assert "--environment-applied" in list(raw_cmd)
    assert captured["kwargs"].get("env") == defined


def test_ensure_running_attaching_never_builds(tmp_path, monkeypatch) -> None:
    """Attaching to a running WM never rebuilds or respawns."""
    source = tmp_path / "source"
    source.mkdir()
    _patch_cache(monkeypatch, tmp_path)
    monkeypatch.setattr(wm_lifecycle, "is_running", lambda: True)

    def _fail_build(*args: Any, **kwargs: Any) -> dict[str, str]:
        raise AssertionError("must not build when attaching")

    monkeypatch.setattr(
        "finecode_common.workspace_environment.build_workspace_environment",
        _fail_build,
    )

    def _fail_popen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("must not spawn when attaching")

    monkeypatch.setattr(wm_lifecycle.subprocess, "Popen", _fail_popen)
    wm_lifecycle.ensure_running(source)


def test_ensure_running_refusal_spawns_nothing(tmp_path, monkeypatch) -> None:
    """A broken workspace stops the spawn with the named cause."""
    wrapper = tmp_path / "wrapper"
    wrapper.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    _patch_cache(monkeypatch, tmp_path)
    monkeypatch.setattr(wm_lifecycle, "is_running", lambda: False)
    monkeypatch.setattr(
        "finecode_common.env_layout.workspace_of_interpreter",
        lambda prefix: _fake_ref(wrapper),
    )

    def _refuse(w: pathlib.Path, **kwargs: Any) -> dict[str, str]:
        raise WorkspaceEnvironmentRefused("HOME", "workspace home missing")

    monkeypatch.setattr(
        "finecode_common.workspace_environment.build_workspace_environment",
        _refuse,
    )
    spawned: list[bool] = []

    def _fail_popen(*args: Any, **kwargs: Any) -> Any:
        spawned.append(True)
        raise AssertionError("must not spawn on refusal")

    monkeypatch.setattr(wm_lifecycle.subprocess, "Popen", _fail_popen)
    with pytest.raises(WorkspaceEnvironmentRefused):
        wm_lifecycle.ensure_running(source)
    assert spawned == []


def test_start_own_server_passes_defined_environment_and_flag(tmp_path, monkeypatch) -> None:
    """A dedicated spawn carries the built mapping and the applied marker."""
    wrapper = tmp_path / "wrapper"
    wrapper.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    _patch_cache(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "finecode_common.env_layout.workspace_of_interpreter",
        lambda prefix: _fake_ref(wrapper),
    )
    defined = {"HOME": str(wrapper / "home"), "PATH": "/x"}

    def _fake_build(w: pathlib.Path, **kwargs: Any) -> dict[str, str]:
        return dict(defined)

    monkeypatch.setattr(
        "finecode_common.workspace_environment.build_workspace_environment",
        _fake_build,
    )
    captured: dict[str, Any] = {}

    class _FakePopen:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured["args"] = args
            captured["kwargs"] = kwargs

    monkeypatch.setattr(wm_lifecycle.subprocess, "Popen", _FakePopen)
    port_file = tmp_path / "dedicated.port"
    wm_lifecycle.start_own_server(source, port_file=port_file)
    raw_cmd = captured["kwargs"].get("command")
    if raw_cmd is None:
        raw_cmd = captured["args"][0] if captured["args"] else []
    assert "--environment-applied" in list(raw_cmd)
    assert captured["kwargs"].get("env") == defined
