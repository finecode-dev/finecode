"""Marked separate-partial previews on stderr (plan 927, Phase 8.1).

A marked partial appends its text to the open line without erasing it; the
label prints only when it changes. Every other stderr writer ends an open
line first.
"""

from __future__ import annotations

import asyncio
import pathlib
import typing

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from finecode.cli_app.commands import run_cmd
from finecode.cli_app.stderr_line import StderrLine
from finecode.cli_app.terminal_questions import TerminalQuestions
from finecode.wm_client import ActionListing, ApiServerError


class _FakeApiClient:
    """Scriptable stand-in for ``ApiClient`` covering everything ``run_actions``
    touches, extended with scripted log records interleaved with partials."""

    def __init__(
        self,
        actions: list[dict],
        workdir_path: pathlib.Path,
        unresolved_projects: list[dict] | None = None,
    ) -> None:
        self._actions = actions
        self._workdir_path = workdir_path
        self._unresolved_projects = unresolved_projects or []
        self.notification_handlers: dict[
            str,
            typing.Callable[[dict[str, typing.Any]], typing.Awaitable[None]],
        ] = {}
        self.events_to_send: list[tuple[str, dict[str, typing.Any]]] = []
        self.run_batch_result: dict[str, typing.Any] = {
            "results": {},
            "returnCode": 0,
        }
        self.run_batch_error: ApiServerError | None = None
        self.closed = False

    def configure_reconnect(
        self,
        policy: object,
        on_reattach: typing.Callable[[], typing.Awaitable[object]] | None = None,
        **kwargs: object,
    ) -> None:
        self._on_reattach = on_reattach

    def on_notification(
        self,
        method: str,
        handler: typing.Callable[[dict[str, typing.Any]], typing.Awaitable[None]],
    ) -> None:
        self.notification_handlers[method] = handler

    def on_request(self, method: str, handler: object, **kwargs: object) -> None: ...

    async def subscribe_logs(self, min_level: str) -> None: ...

    async def set_config_overrides(
        self, handler_overrides: object, service_overrides: object
    ) -> None: ...

    async def connect(self, host: str, port: int, **kwargs: object) -> None:
        if getattr(self, "_on_reattach", None) is not None:
            await self._on_reattach(first_connect=True)

    async def add_dir(
        self, dir_path: pathlib.Path, start_runners: bool = False
    ) -> dict:
        return {"projects": []}

    async def list_projects(self) -> list[dict]:
        return [{"name": "a", "path": str(self._workdir_path)}]

    async def list_actions(
        self,
        *,
        project: str | None = None,
        names: list[str] | None = None,
        projects: list[str] | None = None,
    ) -> ActionListing:
        return ActionListing(
            actions=self._actions,
            unresolved_projects=self._unresolved_projects,
        )

    async def start_runners(
        self, projects: list[str] | None = None, **kwargs: object
    ) -> None:
        raise AssertionError("the CLI must never ask the WM to start runners")

    async def get_payload_schemas(
        self,
        project: str,
        action_sources: list[str],
        *,
        start_runners: bool = False,
        run_options: dict | None = None,
    ) -> dict:
        return {}

    async def run_batch(
        self,
        action_sources: list[str],
        projects: list[str] | None = None,
        **kwargs: object,
    ) -> dict:
        partial_handler = self.notification_handlers.get("actions/partialResult")
        log_handler = self.notification_handlers.get("server/logRecords")
        for kind, payload in self.events_to_send:
            if kind == "partial" and partial_handler is not None:
                await partial_handler({"value": payload})
            elif kind == "log" and log_handler is not None:
                await log_handler(payload)
            await asyncio.sleep(0)
        if self.run_batch_error is not None:
            raise self.run_batch_error
        return self.run_batch_result

    async def close(self) -> None:
        self.closed = True


async def _run(
    actions: list[dict],
    *,
    names: list[str],
    monkeypatch: pytest.MonkeyPatch,
    client: _FakeApiClient,
    workdir_path: pathlib.Path,
    verbose: bool = False,
) -> None:
    async def _fake_wait_ready(*a: object, **k: object) -> int:
        return 1234

    monkeypatch.setattr(
        run_cmd.wm_lifecycle,
        "start_own_server",
        lambda *a, **k: pathlib.Path("/tmp/fake.finecode_port"),
    )
    monkeypatch.setattr(
        run_cmd.wm_lifecycle,
        "wait_until_ready_from_file",
        _fake_wait_ready,
    )
    monkeypatch.setattr(run_cmd.ApiClient, "__new__", lambda cls: client)
    await run_cmd.run_actions(
        workdir_path=workdir_path,
        projects_names=None,
        actions=names,
        action_payload={},
        raw_action_payload={},
        concurrently=False,
        handler_config_overrides=None,
        service_config_overrides=None,
        save_results=False,
        map_payload_fields=None,
        own_server=True,
        log_level="INFO",
        verbose=verbose,
    )


def _action(name: str, source: str) -> dict:
    return {
        "name": name,
        "source": source,
        "scope": "project",
        "project": "",
        "handlers": [],
    }


SEP = "pkg.SepAction"
LINT = "pkg.LintAction"


def _marked(
    project: str, source: str, text: str | None = None, styled: dict | None = None
) -> dict[str, typing.Any]:
    result_by_format: dict[str, typing.Any] = {}
    if text is not None:
        result_by_format["string"] = text
    if styled is not None:
        result_by_format["styled_text_json"] = styled
    return {
        "project": project,
        "results": {
            source: {
                "resultByFormat": result_by_format,
                "returnCode": 0,
                "separatePartialType": True,
            }
        },
        "returnCode": 0,
    }


def _unmarked(project: str, source: str, text: str) -> dict[str, typing.Any]:
    return {
        "project": project,
        "results": {source: {"resultByFormat": {"string": text}, "returnCode": 0}},
        "returnCode": 0,
    }


def _label(display: str, project: str) -> str:
    return f"-- preview: {display} ({project}) --\n"


async def test_marked_text_appended_label_once(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Marked texts concatenate after one label; no forced newline per chunk."""
    client = _FakeApiClient([_action("sep", SEP)], tmp_path)
    project = str(tmp_path)
    client.events_to_send = [
        ("partial", _marked(project, SEP, text=text))
        for text in ("one", "two", "three")
    ]
    monkeypatch.setattr(run_cmd.sys.stderr, "isatty", lambda: True)
    await _run(
        [_action("sep", SEP)],
        names=["sep"],
        monkeypatch=monkeypatch,
        client=client,
        workdir_path=tmp_path,
    )
    err = capsys.readouterr().err
    label = _label("sep", project)
    assert err == label + "onetwothree\n" + "\r\033[K"
    assert err.count(label) == 1


async def test_marked_styled_text_appended(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Styled marked partials append through the response text rendering."""
    client = _FakeApiClient([_action("sep", SEP)], tmp_path)
    project = str(tmp_path)
    client.events_to_send = [
        (
            "partial",
            _marked(
                project,
                SEP,
                styled={"parts": [{"text": "s1"}, " and ", {"text": "s2"}]},
            ),
        )
    ]
    monkeypatch.setattr(run_cmd.sys.stderr, "isatty", lambda: True)
    await _run(
        [_action("sep", SEP)],
        names=["sep"],
        monkeypatch=monkeypatch,
        client=client,
        workdir_path=tmp_path,
    )
    err = capsys.readouterr().err
    assert err == _label("sep", project) + "s1\x1b[0m and s2\x1b[0m\n" + "\r\033[K"


async def test_one_test_per_writer(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every stderr writer starts on a fresh line; earlier text stays intact."""
    # Resource-usage lines drop while a marked line is open, resume after it.
    line = StderrLine()
    emit = run_cmd._stderr_line_resource_emit(line)
    line.write_marked("L\n", "abc")
    emit("should-drop")
    assert capsys.readouterr().err == "L\nabc"
    line.end_line()
    emit("resumed")
    assert capsys.readouterr().err == "\nresumed\n"

    # A verbose record ends an open line before its own write.
    client = _FakeApiClient([_action("sep", SEP)], tmp_path)
    project = str(tmp_path)
    client.events_to_send = [
        ("partial", _marked(project, SEP, text="ab")),
        (
            "log",
            {
                "records": [
                    {"level": "INFO", "source": "s", "group": "g", "message": "m"}
                ]
            },
        ),
        ("partial", _marked(project, SEP, text="cd")),
    ]
    monkeypatch.setattr(run_cmd.sys.stderr, "isatty", lambda: True)
    await _run(
        [_action("sep", SEP)],
        names=["sep"],
        monkeypatch=monkeypatch,
        client=client,
        workdir_path=tmp_path,
        verbose=True,
    )
    err = capsys.readouterr().err
    label = _label("sep", project)
    # The label prints once: after the verbose record the same slot's text
    # continues without repeating it.
    assert err == label + "ab\n" + "[INFO] s g: m\n" + "cd\n" + "\r\033[K"

    # A question prompt ends an open line before its first write.
    with create_pipe_input() as pipe:
        idle = asyncio.Event()
        idle.set()
        questions = TerminalQuestions(
            prompt_idle=idle,
            prompt_input=pipe,
            prompt_output=DummyOutput(),
            discard_pending_input=lambda: None,
            on_interrupt=lambda: None,
            stderr_line=line,
        )
        line.write_marked("Q\n", "abc")
        asking = asyncio.create_task(
            questions.ask(1, {"kind": "choice", "message": "Go?", "options": ["yes"]})
        )
        try:
            for _ in range(400):
                if not idle.is_set():
                    break
                await asyncio.sleep(0.005)
            assert not line.is_open
            pipe.send_text("1\n")
            reply = await asyncio.wait_for(asking, timeout=10.0)
            assert reply == {"outcome": "answered", "value": "yes"}
        finally:
            if not asking.done():
                _ = asking.cancel()
    # Label change, unmarked preview after an open line, and the batch end.
    client2 = _FakeApiClient([_action("sep", SEP), _action("lint", LINT)], tmp_path)
    client2.events_to_send = [
        ("partial", _marked(project, SEP, text="m1")),
        ("partial", _marked(project, LINT, text="n1")),
        ("partial", _unmarked(project, LINT, text="u1")),
    ]
    capsys.readouterr()
    await _run(
        [_action("sep", SEP), _action("lint", LINT)],
        names=["sep", "lint"],
        monkeypatch=monkeypatch,
        client=client2,
        workdir_path=tmp_path,
    )
    err2 = capsys.readouterr().err
    sep_label = _label("sep", project)
    lint_label = _label("lint", project)
    assert err2 == (
        sep_label
        + "m1"
        + "\n"
        + lint_label
        + "n1"
        + "\n"
        + "\r\033[K"
        + lint_label
        + "u1\n"
        + "\r\033[K"
    )


async def test_long_stream_without_newline_pauses_then_resumes(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A long open line keeps earlier text; writers resume after it ends."""
    client = _FakeApiClient([_action("sep", SEP)], tmp_path)
    project = str(tmp_path)
    client.events_to_send = [
        ("partial", _marked(project, SEP, text=f"c{i}")) for i in range(20)
    ] + [
        (
            "log",
            {"records": [{"level": "W", "source": "s", "group": "g", "message": "v"}]},
        )
    ]
    monkeypatch.setattr(run_cmd.sys.stderr, "isatty", lambda: True)
    await _run(
        [_action("sep", SEP)],
        names=["sep"],
        monkeypatch=monkeypatch,
        client=client,
        workdir_path=tmp_path,
        verbose=True,
    )
    err = capsys.readouterr().err
    label = _label("sep", project)
    assert err == (
        label + "".join(f"c{i}" for i in range(20)) + "\n[W] s g: v\n" + "\r\033[K"
    )


async def test_two_slots_interleave(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each slot change prints its label; per-slot arrival order is kept."""
    client = _FakeApiClient([_action("sep", SEP)], tmp_path)
    client.events_to_send = [
        ("partial", _marked("/proj/a", SEP, text="a1")),
        ("partial", _marked("/proj/b", SEP, text="b1")),
        ("partial", _marked("/proj/a", SEP, text="a2")),
    ]
    monkeypatch.setattr(run_cmd.sys.stderr, "isatty", lambda: True)
    await _run(
        [_action("sep", SEP)],
        names=["sep"],
        monkeypatch=monkeypatch,
        client=client,
        workdir_path=tmp_path,
    )
    err = capsys.readouterr().err
    label_a = _label("sep", "/proj/a")
    label_b = _label("sep", "/proj/b")
    assert err == label_a + "a1\n" + label_b + "b1\n" + label_a + "a2\n" + "\r\033[K"


async def test_concurrent_handlers_one_slot_nothing_lost(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Same-label chunks from concurrent producers arrive in order."""
    client = _FakeApiClient([_action("sep", SEP)], tmp_path)
    project = str(tmp_path)
    client.events_to_send = [
        ("partial", _marked(project, SEP, text=text))
        for text in ("c1", "c2", "c3", "c4")
    ]
    monkeypatch.setattr(run_cmd.sys.stderr, "isatty", lambda: True)
    await _run(
        [_action("sep", SEP)],
        names=["sep"],
        monkeypatch=monkeypatch,
        client=client,
        workdir_path=tmp_path,
    )
    err = capsys.readouterr().err
    assert err == _label("sep", project) + "c1c2c3c4\n" + "\r\033[K"


async def test_not_a_tty_no_previews(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A piped stderr gets no previews; stdout still carries the final."""
    client = _FakeApiClient([_action("sep", SEP)], tmp_path)
    project = str(tmp_path)
    client.events_to_send = [("partial", _marked(project, SEP, text="x"))]
    client.run_batch_result = {
        "results": {
            project: {
                SEP: {
                    "resultByFormat": {"string": "FINAL"},
                    "returnCode": 0,
                }
            }
        },
        "returnCode": 0,
    }
    monkeypatch.setattr(run_cmd.sys.stderr, "isatty", lambda: False)
    await _run(
        [_action("sep", SEP)],
        names=["sep"],
        monkeypatch=monkeypatch,
        client=client,
        workdir_path=tmp_path,
    )
    out = capsys.readouterr()
    assert "-- preview" not in out.err
    assert "FINAL" in out.out


async def test_batch_without_marked_bytes_identical(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unmarked batch prints each preview whole under its own label."""
    client = _FakeApiClient([_action("lint", LINT)], tmp_path)
    project = str(tmp_path)
    client.events_to_send = [
        ("partial", _unmarked(project, LINT, text=text))
        for text in ("hello world", "hello world!!!")
    ]
    monkeypatch.setattr(run_cmd.sys.stderr, "isatty", lambda: True)
    await _run(
        [_action("lint", LINT)],
        names=["lint"],
        monkeypatch=monkeypatch,
        client=client,
        workdir_path=tmp_path,
    )
    err = capsys.readouterr().err
    label = _label("lint", project)
    assert (
        err
        == "\r\033[K"
        + label
        + "hello world\n"
        + "\r\033[K"
        + label
        + "hello world!!!\n"
        + "\r\033[K"
    )


async def test_mixed_batch(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unmarked preview after a marked line starts after one newline."""
    client = _FakeApiClient([_action("sep", SEP), _action("lint", LINT)], tmp_path)
    project = str(tmp_path)
    client.events_to_send = [
        ("partial", _marked(project, SEP, text="m1")),
        ("partial", _unmarked(project, LINT, text="u1")),
    ]
    client.run_batch_result = {
        "results": {
            project: {
                SEP: {
                    "resultByFormat": {"string": "SEP-FINAL"},
                    "returnCode": 0,
                },
                LINT: {
                    "resultByFormat": {"string": "LINT-FINAL"},
                    "returnCode": 0,
                },
            }
        },
        "returnCode": 0,
    }
    monkeypatch.setattr(run_cmd.sys.stderr, "isatty", lambda: True)
    await _run(
        [_action("sep", SEP), _action("lint", LINT)],
        names=["sep", "lint"],
        monkeypatch=monkeypatch,
        client=client,
        workdir_path=tmp_path,
    )
    out = capsys.readouterr()
    sep_label = _label("sep", project)
    lint_label = _label("lint", project)
    assert out.err == (
        sep_label + "m1\n" + "\r\033[K" + lint_label + "u1\n" + "\r\033[K"
    )
    assert "SEP-FINAL" in out.out
    assert "LINT-FINAL" in out.out


async def test_stdout_block_from_response_final(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Stdout carries one block from the response slot, never preview text."""
    client = _FakeApiClient([_action("sep", SEP)], tmp_path)
    project = str(tmp_path)
    client.events_to_send = [
        ("partial", _marked(project, SEP, text=text)) for text in ("p1", "p2")
    ]
    client.run_batch_result = {
        "results": {
            project: {
                SEP: {
                    "resultByFormat": {"string": "FINAL"},
                    "returnCode": 0,
                }
            }
        },
        "returnCode": 0,
    }
    monkeypatch.setattr(run_cmd.sys.stderr, "isatty", lambda: True)
    await _run(
        [_action("sep", SEP)],
        names=["sep"],
        monkeypatch=monkeypatch,
        client=client,
        workdir_path=tmp_path,
    )
    out = capsys.readouterr()
    assert out.out.count("FINAL") == 1
    assert "p1p2" not in out.out


RUN_AGENT = "fine_agent.run_agent_task_action.RunAgentTaskAction"


async def test_run_agent_task_deltas_append_without_repeats(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Agent answer text grows in place; the final block comes from stdout."""
    client = _FakeApiClient([_action("agent", RUN_AGENT)], tmp_path)
    project = str(tmp_path)
    client.events_to_send = [
        ("partial", _marked(project, RUN_AGENT, text=text))
        for text in ("Hel", "lo\n", "next")
    ]
    client.run_batch_result = {
        "results": {
            project: {
                RUN_AGENT: {
                    "resultByFormat": {"string": "Hello\nnext"},
                    "returnCode": 0,
                }
            }
        },
        "returnCode": 0,
    }
    monkeypatch.setattr(run_cmd.sys.stderr, "isatty", lambda: True)
    await _run(
        [_action("agent", RUN_AGENT)],
        names=["agent"],
        monkeypatch=monkeypatch,
        client=client,
        workdir_path=tmp_path,
    )
    out = capsys.readouterr()
    label = _label("agent", project)
    assert out.err == label + "Hello\nnext\n" + "\r\033[K"
    assert out.err.count(label) == 1
    assert "Hello" in out.out
