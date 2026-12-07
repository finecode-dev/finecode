"""Every managed-tree test user is classified (P2.7, D37.cost-test-fixtures/G11).

A test that runs the development interpreter against another workspace of the
same layout is refused since P2. Each file below that builds or serves a
managed tree is classified:

- (a) subprocess with ``managed_python(tree)`` — the subprocess interpreter
  sits inside the tree's env root, so the layout maps it to that workspace;
- (b) in-process with the interpreter mapping controlled in-test — the
  lookup is patched or ``sys.prefix`` points at a fake env dir of the tree;
- (c) needs no change — the tree lives under its own layout root (a
  temporary ``<tmp>/L``), which the refusal never treats as another
  workspace of the development interpreter's layout.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_PATTERNS = (
    "make_managed_tree",
    "finecode-layout.toml",
    "managed-workspace.toml",
    "_make_managed_source",
    "adopt_managed_layout",
)

# (a)/(b)/(c) per the module docstring. Temporary trees under their own
# layout root are (c): only same-layout siblings ever refuse.
CLASSIFIED: dict[str, str] = {
    # Seven make_managed_tree users: every tree lives under its own layout
    # root (<tmp>/L), which the refusal never treats as another workspace
    # of the development interpreter's layout.
    "tests/e2e/bootstrap/test_bootstrap.py": "(c) tmp tree, subprocess cwd",
    "tests/e2e/cli/test_managed_cli_refusal.py": "(c) tmp tree, subprocess cwd",
    "tests/e2e/conftest.py": "(c) tmp tree fixture, WM serves own-layout dirs",
    "tests/e2e/managed/test_managed_env_layout.py": "(c) tmp tree, pure address math",
    "tests/e2e/managed/test_managed_prepare_envs.py": "(c) tmp tree, subprocess cwd",
    "tests/integration/test_managed_add_dir_refusal.py": "(c) tmp tree, other layout root",
    "tests/managed_fixtures.py": "(builder definitions, not a user)",
    # Other builders: same reason — tmp layout roots, no same-layout sibling.
    "extensions/fine_git_hooks/tests/test_managed_install_git_hooks.py": "(c) tmp tree hook fixtures",
    "extensions/fine_python_pip/tests/test_install_deps_in_env_handler.py": "(c) tmp tree address fixtures",
    "extensions/fine_python_uv/tests/test_install_deps_managed_reuse.py": "(c) tmp tree address fixtures",
    "extensions/fine_python_virtualenv/tests/test_managed_refusal.py": "(c) tmp tree refusal fixtures",
    "finecode_common/tests/test_cache_reuse.py": "(c) tmp tree, pure function inputs",
    "finecode_common/tests/test_env_layout.py": "(c) tmp tree reader fixtures",
    "finecode_common/tests/test_env_layout_workspaces.py": "(c) tmp tree reader fixtures",
    "tests/unit/test_adopt_managed_layout.py": "(c) tmp layout roots via adopt script",
    "tests/unit/test_fc_env_launcher.py": "(c) tmp sources, address printing only",
    "tests/unit/test_managed_clients_post_create.py": "(c) tmp sources, file writes only",
    # P2.1/P2.2 tests: in-process with the interpreter mapping controlled
    # in-test (patched lookup, or fake sys.prefix under the tree's envs).
    "tests/e2e/cli/test_other_workspace_cli_refusal.py": "(b) lookup patched in-test",
    "tests/integration/test_lsp_attach_other_workspace.py": "(b) fake sys.prefix in-test",
    "tests/integration/test_lsp_deferred_logger.py": "(b) fake sys.prefix in-test",
    "tests/integration/test_lsp_other_workspace_folders.py": "(b) fake sys.prefix in-test",
    "tests/integration/test_other_workspace_add_dir.py": "(b) fake sys.prefix in-test",
    "tests/integration/test_wm_start_marker_refusal.py": "(b) fake sys.prefix in-test",
    # Later plan steps: tmp trees under their own layout root, no WM serving.
    "tests/integration/test_runner_workspace_wrapper.py": "(c) tmp tree, spawn faked in-test",
    "tests/integration/test_second_workspace_lifecycle.py": "(c) tmp trees, explicit fake prefixes, git only",
    "tests/unit/test_managed_compose_mounts.py": "(c) tmp fixture dirs, direct generator call",
}


def _tracked_users() -> set[str]:
    completed = subprocess.run(
        ["git", "grep", "-l", *(_e for pattern in _PATTERNS for _e in ("-e", pattern))],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode in (0, 1), completed.stderr
    return set(completed.stdout.split())


def _untracked_test_users() -> set[str]:
    completed = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    users: set[str] = set()
    for line in completed.stdout.split():
        path = REPO_ROOT / line
        if path.suffix != ".py":
            continue
        if not line.startswith(("tests/", "extensions/", "finecode_common/tests/")):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if any(pattern in text for pattern in _PATTERNS):
            users.add(line)
    return users


def _is_test_scope(path: str) -> bool:
    return "/tests/" in path or path.startswith("tests/")


def test_every_managed_tree_user_is_classified() -> None:
    """Every file building or serving a managed tree names its (a)/(b)/(c) class."""
    users = {
        path
        for path in _tracked_users() | _untracked_test_users()
        if _is_test_scope(path)
    }
    users.discard("tests/unit/test_managed_tree_classification.py")
    unclassified = sorted(path for path in users if path not in CLASSIFIED)
    assert not unclassified, (
        "managed-tree users without a classification: " + ", ".join(unclassified)
    )
