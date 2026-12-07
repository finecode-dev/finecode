"""The shared VS Code Machine settings writer (P3.4).

Two workspaces share one Machine settings file; each setup records only its
own map entry and never steals the single string from a live interpreter, so
parallel setups converge instead of clobbering each other.
"""

from __future__ import annotations

import concurrent.futures
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "vscode_machine_settings.py"

_MAP_KEY = "finecode.devWorkspacePythonPaths"
_STRING_KEY = "finecode.devWorkspacePythonPath"


def _run_script(
    *args: str, settings: Path, timeout: int = 120
) -> subprocess.CompletedProcess[str]:
    if not _SCRIPT.exists():
        raise FileNotFoundError(str(_SCRIPT))
    return subprocess.run(
        [sys.executable, str(_SCRIPT), "--settings", str(settings), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def _read_settings(settings: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(settings.read_text(encoding="utf-8"))
    return data


def _make_interpreter(root: Path, name: str = "python") -> Path:
    interpreter = root / name
    interpreter.parent.mkdir(parents=True, exist_ok=True)
    _ = interpreter.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    _ = interpreter.chmod(0o755)
    return interpreter


def test_set_entry_creates_file_with_entry_and_string(tmp_path: Path) -> None:
    """A first setup creates the file with its map entry and the string."""
    settings = tmp_path / "Machine" / "settings.json"
    source = tmp_path / "ws1" / "source"
    source.mkdir(parents=True)
    interpreter = _make_interpreter(tmp_path / "ws1" / "bin")

    completed = _run_script(
        "set-entry",
        "--source-root",
        str(source),
        "--interpreter",
        str(interpreter),
        settings=settings,
    )

    assert completed.returncode == 0, completed.stderr
    data = _read_settings(settings)
    assert data[_MAP_KEY] == {str(source): str(interpreter)}
    assert data[_STRING_KEY] == str(interpreter)


def test_two_parallel_setups_keep_both_entries_valid_json(tmp_path: Path) -> None:
    """Parallel setups never lose an entry to a read-modify-write race."""
    settings = tmp_path / "Machine" / "settings.json"
    pairs = []
    for name in ("ws1", "ws2"):
        source = tmp_path / name / "source"
        source.mkdir(parents=True)
        interpreter = _make_interpreter(tmp_path / name / "bin")
        pairs.append((source, interpreter))

    def _one(pair: tuple[Path, Path]) -> subprocess.CompletedProcess[str]:
        source, interpreter = pair
        return _run_script(
            "set-entry",
            "--source-root",
            str(source),
            "--interpreter",
            str(interpreter),
            settings=settings,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_one, pairs))
    assert [r.returncode for r in results] == [0, 0], [r.stderr for r in results]
    data = _read_settings(settings)
    assert data[_MAP_KEY] == {str(s): str(i) for s, i in pairs}


def test_non_empty_string_is_never_overwritten(tmp_path: Path) -> None:
    """A second setup keeps a string naming a live interpreter (D39.G10)."""
    settings = tmp_path / "Machine" / "settings.json"
    src1 = tmp_path / "ws1" / "source"
    src1.mkdir(parents=True)
    interp1 = _make_interpreter(tmp_path / "ws1" / "bin")
    src2 = tmp_path / "ws2" / "source"
    src2.mkdir(parents=True)
    interp2 = _make_interpreter(tmp_path / "ws2" / "bin")

    first = _run_script(
        "set-entry",
        "--source-root",
        str(src1),
        "--interpreter",
        str(interp1),
        settings=settings,
    )
    assert first.returncode == 0, first.stderr
    second = _run_script(
        "set-entry",
        "--source-root",
        str(src2),
        "--interpreter",
        str(interp2),
        settings=settings,
    )

    assert second.returncode == 0, second.stderr
    data = _read_settings(settings)
    assert data[_MAP_KEY] == {str(src1): str(interp1), str(src2): str(interp2)}
    assert data[_STRING_KEY] == str(interp1)


def test_empty_settings_then_two_setups_in_turn_string_is_first_workspaces(
    tmp_path: Path,
) -> None:
    """Sequential setups on an empty file leave the string on the first (G11)."""
    settings = tmp_path / "Machine" / "settings.json"
    src1 = tmp_path / "ws1" / "source"
    src1.mkdir(parents=True)
    interp1 = _make_interpreter(tmp_path / "ws1" / "bin")
    src2 = tmp_path / "ws2" / "source"
    src2.mkdir(parents=True)
    interp2 = _make_interpreter(tmp_path / "ws2" / "bin")

    for source, interpreter in ((src1, interp1), (src2, interp2)):
        completed = _run_script(
            "set-entry",
            "--source-root",
            str(source),
            "--interpreter",
            str(interpreter),
            settings=settings,
        )
        assert completed.returncode == 0, completed.stderr

    data = _read_settings(settings)
    assert data[_STRING_KEY] == str(interp1)
    assert data[_MAP_KEY] == {str(src1): str(interp1), str(src2): str(interp2)}


def test_string_naming_missing_interpreter_counts_as_empty(tmp_path: Path) -> None:
    """A string naming a deleted interpreter is replaced, not preserved."""
    settings = tmp_path / "Machine" / "settings.json"
    settings.parent.mkdir(parents=True)
    gone = tmp_path / "gone" / "bin" / "python"
    _ = settings.write_text(
        json.dumps({_STRING_KEY: str(gone), _MAP_KEY: {}}) + "\n", encoding="utf-8"
    )
    source = tmp_path / "ws1" / "source"
    source.mkdir(parents=True)
    interpreter = _make_interpreter(tmp_path / "ws1" / "bin")

    completed = _run_script(
        "set-entry",
        "--source-root",
        str(source),
        "--interpreter",
        str(interpreter),
        settings=settings,
    )

    assert completed.returncode == 0, completed.stderr
    data = _read_settings(settings)
    assert data[_STRING_KEY] == str(interpreter)
    assert data[_MAP_KEY] == {str(source): str(interpreter)}


def test_non_plain_json_exits_nonzero_with_named_message_and_writes_nothing(
    tmp_path: Path,
) -> None:
    """A JSONC settings file is refused with a named error and left alone."""
    settings = tmp_path / "Machine" / "settings.json"
    settings.parent.mkdir(parents=True)
    before = '{\n  // vscode comment\n  "other.key": true\n}\n'
    _ = settings.write_text(before, encoding="utf-8")
    source = tmp_path / "ws1" / "source"
    source.mkdir(parents=True)
    interpreter = _make_interpreter(tmp_path / "ws1" / "bin")

    completed = _run_script(
        "set-entry",
        "--source-root",
        str(source),
        "--interpreter",
        str(interpreter),
        settings=settings,
    )

    assert completed.returncode == 2
    assert "not-plain-json" in completed.stderr
    assert settings.read_text(encoding="utf-8") == before


def test_remove_entry_repoints_string_at_surviving_workspace_or_deletes_it(
    tmp_path: Path,
) -> None:
    """Removing the workspace the string names hands the string over (G8)."""
    settings = tmp_path / "Machine" / "settings.json"
    src1 = tmp_path / "ws1" / "source"
    src1.mkdir(parents=True)
    interp1 = _make_interpreter(tmp_path / "ws1" / "bin")
    src2 = tmp_path / "ws2" / "source"
    src2.mkdir(parents=True)
    interp2 = _make_interpreter(tmp_path / "ws2" / "bin")
    for source, interpreter in ((src1, interp1), (src2, interp2)):
        completed = _run_script(
            "set-entry",
            "--source-root",
            str(source),
            "--interpreter",
            str(interpreter),
            settings=settings,
        )
        assert completed.returncode == 0, completed.stderr

    removed = _run_script("remove-entry", "--source-root", str(src1), settings=settings)

    assert removed.returncode == 0, removed.stderr
    data = _read_settings(settings)
    assert data[_MAP_KEY] == {str(src2): str(interp2)}
    assert data[_STRING_KEY] == str(interp2)

    removed_last = _run_script(
        "remove-entry", "--source-root", str(src2), settings=settings
    )

    assert removed_last.returncode == 0, removed_last.stderr
    data = _read_settings(settings)
    assert str(src1) not in data.get(_MAP_KEY, {})
    assert str(src2) not in data.get(_MAP_KEY, {})
    assert _STRING_KEY not in data


def test_remove_entry_and_set_entry_in_parallel_keep_valid_json_and_other_entries(
    tmp_path: Path,
) -> None:
    """A concurrent remove and set never corrupt the file or drop a third entry."""
    settings = tmp_path / "Machine" / "settings.json"
    src1 = tmp_path / "ws1" / "source"
    src1.mkdir(parents=True)
    interp1 = _make_interpreter(tmp_path / "ws1" / "bin")
    src2 = tmp_path / "ws2" / "source"
    src2.mkdir(parents=True)
    interp2 = _make_interpreter(tmp_path / "ws2" / "bin")
    src3 = tmp_path / "ws3" / "source"
    src3.mkdir(parents=True)
    interp3 = _make_interpreter(tmp_path / "ws3" / "bin")
    for source, interpreter in ((src1, interp1), (src2, interp2)):
        completed = _run_script(
            "set-entry",
            "--source-root",
            str(source),
            "--interpreter",
            str(interpreter),
            settings=settings,
        )
        assert completed.returncode == 0, completed.stderr

    def _remove() -> subprocess.CompletedProcess[str]:
        return _run_script(
            "remove-entry", "--source-root", str(src1), settings=settings
        )

    def _add() -> subprocess.CompletedProcess[str]:
        return _run_script(
            "set-entry",
            "--source-root",
            str(src3),
            "--interpreter",
            str(interp3),
            settings=settings,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        future_remove = pool.submit(_remove)
        future_add = pool.submit(_add)
        got_remove = future_remove.result()
        got_add = future_add.result()
    assert got_remove.returncode == 0, got_remove.stderr
    assert got_add.returncode == 0, got_add.stderr

    data = _read_settings(settings)
    assert data[_MAP_KEY][str(src3)] == str(interp3)
    assert str(src1) not in data[_MAP_KEY]
    assert data[_STRING_KEY] in (str(interp2), str(interp3))
