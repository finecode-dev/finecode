"""Handlerless actions found during runner start are logged at DEBUG only.

Presets declare handlerless actions on purpose, as slots for other extensions,
so a WARNING here fired on healthy workspaces once per project. Running an
action without handlers still warns at the point of use.
"""

from __future__ import annotations

from pathlib import Path

from loguru import logger

from finecode.wm_server.runner import runner_manager


def test_handlerless_actions_are_logged_at_debug_with_project_paths() -> None:
    project_dirs = [Path("/ws/project-a"), Path("/ws/project-b")]
    handlerless = {
        "fine_dist_artifacts.VerifyArtifactPublishedToRegistryAction": project_dirs,
        "fine_tasks.CheckTasks": project_dirs,
    }
    records: list[tuple[str, str]] = []
    sink_id = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])),
        level="DEBUG",
    )
    try:
        runner_manager._log_handlerless_actions(handlerless)
    finally:
        logger.remove(sink_id)

    assert [level for level, _ in records] == ["DEBUG", "DEBUG"]
    for source, (_, message) in zip(sorted(handlerless), records, strict=True):
        assert source in message
        assert all(str(project_dir) in message for project_dir in project_dirs)
