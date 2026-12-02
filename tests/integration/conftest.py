"""In-process integration test infra.

Drives the real WM dispatch loop (``wm_server._handle_client``) over a real
TCP loopback connection — no subprocess, no ``tests/e2e/``.
"""

from __future__ import annotations

import asyncio
import collections.abc
import contextlib
import dataclasses
import os
import shutil
import subprocess
import sys
import uuid
from importlib import metadata
from pathlib import Path

import pytest
from loguru import logger

from finecode.wm_server import context, wm_server
from finecode.wm_server._jsonrpc import _read_message, _write_message
from tests.venv_copies import (
    copy_venv,
    exit_on_shortfall,
    measure_free_space,
    per_test_venv_copies,
    remove_venv_copy,
    source_env,
)


class InProcClient:
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        ws_context: context.WorkspaceContext,
        port: int | None = None,
    ) -> None:
        self._reader, self._writer = reader, writer
        # The WM's port, so a test can open a second connection to it.
        self.port = port
        # The server-side state this connection dispatches against, so tests can
        # seed workspace state and read it back after a request.
        self.ws_context = ws_context
        self._pending: dict = {}
        self._notifs: asyncio.Queue = asyncio.Queue()
        self.received_order: list[
            tuple[str, object]
        ] = []  # ("resp", id) / ("notif", method)
        self._task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        try:
            while True:
                msg = await _read_message(self._reader)
                if msg is None:
                    break
                if "id" in msg and ("result" in msg or "error" in msg):
                    self.received_order.append(("resp", msg["id"]))
                    fut = self._pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        fut.set_result(msg)
                elif msg.get("method"):
                    self.received_order.append(("notif", msg["method"]))
                    await self._notifs.put(msg)
        except (
            asyncio.IncompleteReadError,
            ConnectionResetError,
            asyncio.CancelledError,
        ):
            pass

    async def request(
        self, method: str, params: dict | None = None, *, timeout: float = 5.0
    ) -> object:
        req_id = str(uuid.uuid4())
        fut = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        _write_message(
            self._writer,
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
        )
        await self._writer.drain()
        msg = await asyncio.wait_for(fut, timeout=timeout)
        if "error" in msg:
            raise RuntimeError(msg["error"])
        return msg.get("result")

    async def next_notification(
        self, method: str | None = None, timeout: float = 1.0
    ) -> dict:
        async def _get() -> dict:
            while True:
                msg = await self._notifs.get()
                if method is None or msg.get("method") == method:
                    return msg.get("params")

        return await asyncio.wait_for(_get(), timeout=timeout)

    async def close(self) -> None:
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._writer.close()
        try:
            await self._writer.wait_closed()
        except Exception:  # noqa: BLE001, S110
            pass


@pytest.fixture
async def wm_client():
    ctx = context.WorkspaceContext([])
    wm_server.reset_log_delivery(interval_ms=20, buffer_limit=5)  # fast + easy overflow
    sink_id = wm_server.install_client_log_sink()
    flush_task = wm_server._start_log_flush_loop()
    srv = await asyncio.start_server(
        lambda r, w: asyncio.ensure_future(wm_server._handle_client(r, w, ctx)),
        "127.0.0.1",
        0,
    )
    port = srv.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    client = InProcClient(reader, writer, ctx, port=port)
    try:
        yield client
    finally:
        await client.close()
        flush_task.cancel()
        try:
            await flush_task
        except asyncio.CancelledError:
            pass
        srv.close()
        await srv.wait_closed()
        try:
            logger.remove(sink_id)
        except ValueError:
            pass
        wm_server.reset_log_delivery()


@pytest.fixture
def emit_log_method(monkeypatch: pytest.MonkeyPatch):
    """Register a throwaway logging method through the *real* dispatch table.

    The handler runs on the loop thread, so its ``logger.log`` records are
    delivered synchronously (ADR-0049 §1) and are buffered before the
    per-request force-flush fires — this is what makes the ordering test
    deterministic.
    """

    async def _emit(params: dict | None, ws_context: object) -> dict:
        for level, msg in (params or {}).get("lines", []):
            logger.log(level, msg)
        return {}

    methods = dict(wm_server._METHODS)
    methods["test/emitLog"] = _emit
    monkeypatch.setattr(wm_server, "_METHODS", methods)


@dataclasses.dataclass
class ClickFreeEnv:
    """Paths only for the Click-free leaf proof; installer and dependency
    reports stay in the test that consumes them."""

    python_path: Path
    project_dir: Path
    wheel_dir: Path


_CLICK_FREE_PACKAGES = (
    "finecode_extension_runner",
    "finecode_extension_api",
    "finecode_jsonrpc",
    "finecode_common",
)

_CLICK_FREE_FIXTURES = ("click_free_probe.py", "leaf_noisy_probe.py")


def _clean_env() -> dict[str, str]:
    """Subprocess environment without host venv leakage for leaf checks."""
    return {
        key: value
        for key, value in os.environ.items()
        if key not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")
    }


def _repo_root() -> Path:
    return Path(__file__).parents[2]


def _venv_python(env_dir: Path) -> Path:
    """Interpreter inside a venv without naming the platform's script dir."""
    for relative in ("bin/python", "Scripts/python.exe"):
        candidate = env_dir / relative
        if candidate.exists():
            return candidate
    raise AssertionError(f"no python in {env_dir}")


def _purelib(python: Path) -> Path:
    """Absolute purelib dir of another interpreter, so .pth placement never guesses."""
    completed = subprocess.run(
        [
            str(python),
            "-c",
            "import sysconfig; print(sysconfig.get_paths()['purelib'])",
        ],
        capture_output=True,
        text=True,
        env=_clean_env(),
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return Path(completed.stdout.strip())


@pytest.fixture(scope="session", autouse=True)
def _require_free_space_for_venv_copies(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    exit_on_shortfall(measure_free_space(tmp_path_factory.getbasetemp(), source_env()))


@pytest.fixture(autouse=True)
def _release_venv_copies() -> collections.abc.Iterator[None]:
    with per_test_venv_copies():
        yield


@pytest.fixture(scope="session")
def click_free_env(
    tmp_path_factory: pytest.TempPathFactory,
) -> collections.abc.Iterator[ClickFreeEnv]:
    """Fresh Click-free leaf env plus a space-containing project that uses it.

    Wheels are built from disposable copies of the four workspace packages
    (generated build/version files land in the staging copies, never in the
    checkout; the checkout runner's resolved SCM version seeds the staged
    runner build) and resolved into a fresh venv with nothing else added,
    so nothing from the WM/dev host can leak into the leaf. The
    ``dev_workspace`` copy keeps the existing development dependencies and
    never becomes the leaf env.
    """
    project_dir = tmp_path_factory.mktemp("click free project")
    wheel_dir = tmp_path_factory.mktemp("click_free_wheels")
    stage = tmp_path_factory.mktemp("click_free_stage")
    fixture_modules = tmp_path_factory.mktemp("click_free_fixture_modules")
    for name in _CLICK_FREE_FIXTURES:
        _ = shutil.copy(
            _repo_root() / "tests" / "integration" / "fixtures" / name,
            fixture_modules / name,
        )
    leaf_env_name = "clickfree"
    venvs_dir = project_dir / ".venvs"
    venvs_dir.mkdir(exist_ok=True)
    leaf_dir = venvs_dir / leaf_env_name
    created = subprocess.run(
        [sys.executable, "-m", "venv", str(leaf_dir)],
        capture_output=True,
        text=True,
        env=_clean_env(),
        timeout=300,
        check=False,
    )
    assert created.returncode == 0, created.stderr
    leaf_python = _venv_python(leaf_dir)
    runner_version = metadata.version("finecode_extension_runner")
    for package in _CLICK_FREE_PACKAGES:
        staged = stage / package
        _ = shutil.copytree(
            _repo_root() / package,
            staged,
            ignore=lambda _d, names: [
                name
                for name in names
                if name in ("build", "dist", "__pycache__")
                or name.endswith((".egg-info", ".pyc"))
            ],
        )
        build_env = dict(_clean_env())
        if package == "finecode_extension_runner":
            build_env["SETUPTOOLS_SCM_PRETEND_VERSION"] = runner_version
        built = subprocess.run(
            [
                str(leaf_python),
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "-w",
                str(wheel_dir),
                str(staged),
            ],
            capture_output=True,
            text=True,
            env=build_env,
            timeout=900,
            check=False,
        )
        assert built.returncode == 0, (
            f"wheel build failed for {package}:\n{built.stdout}\n{built.stderr}"
        )
    wheels = sorted(wheel_dir.glob("*.whl"))
    assert len(wheels) >= len(_CLICK_FREE_PACKAGES), [w.name for w in wheels]
    _ = wheel_dir.joinpath("identities.txt").write_text(
        "\n".join(w.name for w in wheels) + "\n", encoding="utf-8"
    )
    installed = subprocess.run(
        [str(leaf_python), "-m", "pip", "install", *(str(w) for w in wheels)],
        capture_output=True,
        text=True,
        env=_clean_env(),
        timeout=1200,
        check=False,
    )
    assert installed.returncode == 0, installed.stderr[-4000:]

    dev_dir = venvs_dir / "dev_workspace"
    _ = copy_venv(source_env(), dev_dir)
    for env_python in (leaf_python, _venv_python(dev_dir)):
        purelib = _purelib(env_python)
        purelib.mkdir(parents=True, exist_ok=True)
        _ = (purelib / "click_free_probe.pth").write_text(
            str(fixture_modules) + "\n", encoding="utf-8"
        )

    _ = project_dir.joinpath("pyproject.toml").write_text(
        f"""[project]
name = "click-free-probe"
version = "0.0.0"

[dependency-groups]
dev_workspace = ["finecode"]
{leaf_env_name} = ["finecode_extension_runner"]

[tool.finecode.action.click_free_probe]
source = "click_free_probe.ClickFreeProbeAction"
handlers = [{{ name = "probe", source = "click_free_probe.ClickFreeProbeHandler", env = "{leaf_env_name}" }}]
""",
        encoding="utf-8",
    )
    try:
        yield ClickFreeEnv(
            python_path=leaf_python, project_dir=project_dir, wheel_dir=wheel_dir
        )
    finally:
        remove_venv_copy(dev_dir)
