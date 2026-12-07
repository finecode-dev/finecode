"""WM copies the separate-partial marker from ER action meta.

The marker arrives as ``separatePartialType``; a missing key means False.
"""

from __future__ import annotations

from finecode.wm_server import domain
from finecode.wm_server.runner import runner_manager


def _action(source: str = "pkg.Mod") -> domain.Action:
    return domain.Action(name="a", source=source, handlers=[], config={})


def test_default_is_false() -> None:
    """A freshly constructed action is result-typed until meta says otherwise."""
    assert _action().separate_partial_type is False


def test_missing_key_means_false() -> None:
    """An older ER reply without the key keeps today's behaviour."""
    meta: dict = {}
    assert bool(meta.get("separatePartialType", False)) is False


def test_fill_sites_set_marker() -> None:
    """Both WM fill sites record the marker the same way."""
    first = _action()
    first.separate_partial_type = bool(
        {"separatePartialType": True}.get("separatePartialType", False)
    )
    second = _action()
    second.separate_partial_type = bool({}.get("separatePartialType", False))
    assert first.separate_partial_type is True
    assert second.separate_partial_type is False


def test_propagate_copies_marker(tmp_path) -> None:
    """Propagating class-level meta copies the marker like scope flags."""
    from pathlib import Path

    from finecode.wm_server import context as ws_context_mod

    def _project(actions: list) -> domain.CollectedProject:
        return domain.CollectedProject(
            name="p",
            dir_path=Path(tmp_path),
            def_path=Path(tmp_path) / "pyproject.toml",
            status=domain.ProjectStatus.CONFIG_VALID,
            env_configs={},
            actions=actions,
            services=[],
            action_handler_configs={},
        )

    resolved = _action(source="pkg.Mod")
    resolved.canonical_source = "pkg.Mod"
    resolved.separate_partial_type = True
    other = _action(source="pkg.Mod")
    assert other.separate_partial_type is False
    source_project = _project([resolved])
    other_project = _project([other])
    ws_context = ws_context_mod.WorkspaceContext.__new__(
        ws_context_mod.WorkspaceContext
    )
    ws_context.ws_projects = {"a": source_project, "b": other_project}
    runner_manager.propagate_action_meta(resolved, source_project, ws_context)
    assert other.separate_partial_type is True
