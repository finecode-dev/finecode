"""A deleted workspace temporary directory comes back owner-only (R7.3).

`/tmp` is shared and periodically cleaned, so the per-workspace directory
can vanish while a WM runs. The next start recreates it owner-only before
anything writes into it; tools always observe a directory only the workspace
owner can read or write.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import stat
import subprocess
import sys

import pytest
from finecode_common.workspace_environment import (
    build_workspace_environment,
    ensure_workspace_temp_dir,
    temp_dir_name,
)

from finecode_common import env_layout
from tests.managed_fixtures import make_managed_tree

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="managed layouts are Linux-only"
)


def _mode(path: pathlib.Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _tool_writes_temp_file(env: dict[str, str], cwd: pathlib.Path) -> pathlib.Path:
    completed = subprocess.run(
        [sys.executable, "-c", "import tempfile;print(tempfile.mkstemp()[1])"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    written = pathlib.Path(completed.stdout.strip())
    assert written.is_file()
    return written


def test_deleted_temp_dir_recreated_at_next_start(tmp_path: pathlib.Path) -> None:
    """Tools see a fresh owner-only TMPDIR again after it is deleted.

    If the directory stayed missing, the next tool would fail creating
    scratch files; if it came back group/world-accessible, another local
    user could read the workspace's temporary data.
    """
    tree = make_managed_tree(tmp_path)
    env = build_workspace_environment(tree.wrapper)
    first = _tool_writes_temp_file(env, tree.source)
    assert first.parent == pathlib.Path(env["TMPDIR"])
    assert _mode(pathlib.Path(env["TMPDIR"])) == 0o700

    shutil.rmtree(pathlib.Path(env["TMPDIR"]), ignore_errors=True)
    assert not pathlib.Path(env["TMPDIR"]).exists()

    ref = env_layout._ref_from_wrapper(tree.wrapper)
    assert ref is not None and ref.layout_root is not None
    recreated = ensure_workspace_temp_dir(ref.wrapper, ref.layout_root)
    assert recreated == pathlib.Path(env["TMPDIR"])
    assert recreated.is_dir()
    assert _mode(recreated) == 0o700
    assert os.stat(recreated).st_uid == os.geteuid()

    second = _tool_writes_temp_file(env, tree.source)
    assert second.parent == pathlib.Path(env["TMPDIR"])
    assert _mode(pathlib.Path(env["TMPDIR"])) == 0o700


def test_temp_dir_missing_before_first_tool_run(tmp_path: pathlib.Path) -> None:
    """The first build creates the directory; the builder writes nothing else.

    Creation is part of building the environment (the same call the ER
    start makes), so no tool ever observes a missing TMPDIR after a start.
    """
    tree = make_managed_tree(tmp_path)
    ref = env_layout._ref_from_wrapper(tree.wrapper)
    assert ref is not None and ref.layout_root is not None
    candidate = pathlib.Path("/tmp") / temp_dir_name(ref.wrapper)
    shutil.rmtree(candidate, ignore_errors=True)
    assert not candidate.exists()
    env = build_workspace_environment(tree.wrapper)
    assert pathlib.Path(env["TMPDIR"]).is_dir()
    assert _mode(pathlib.Path(env["TMPDIR"])) == 0o700
    written = _tool_writes_temp_file(env, tree.source)
    assert written.parent == pathlib.Path(env["TMPDIR"])
