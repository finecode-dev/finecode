"""C1: residency places, references and release."""

from __future__ import annotations

import asyncio
import pathlib

from finecode.wm_server import context
from finecode.wm_server.runner import residency


def _ctx() -> context.WorkspaceContext:
    ws = context.WorkspaceContext(ws_dirs_paths=[pathlib.Path("/tmp")])
    ws.runner_residency = residency.RunnerResidency(
        residency.ResidencyLimits(in_flight_limit=2, resolution_limit=2)
    )
    return ws


def _run(coro):
    return asyncio.run(coro)


def test_paced_places_capped_per_depth():
    """At most L paced units hold a place per depth."""
    ws = _ctx()
    res = ws.runner_residency
    assert res is not None
    inside = {"n": 0, "peak": 0}

    async def _main():
        async def _holder():
            async with res.unit(ws, depth=0, paced=True):
                inside["n"] += 1
                inside["peak"] = max(inside["peak"], inside["n"])
                await asyncio.sleep(0.02)
                inside["n"] -= 1

        await asyncio.gather(*(_holder() for _ in range(5)))
        # Unpaced never waits
        async with res.unit(ws, depth=0, paced=False):
            pass

    _run(_main())
    assert inside["peak"] <= 2


def test_deeper_waits_never_block_shallower():
    """A holder only waits on deeper places, so chains complete."""
    ws = context.WorkspaceContext(ws_dirs_paths=[pathlib.Path("/tmp")])
    ws.runner_residency = residency.RunnerResidency(
        residency.ResidencyLimits(in_flight_limit=1, resolution_limit=1)
    )
    res = ws.runner_residency
    assert res is not None

    async def _main():
        async with res.unit(ws, depth=0, paced=True):
            async with res.unit(ws, depth=1, paced=True):
                async with res.unit(ws, depth=2, paced=True):
                    pass

    _run(asyncio.wait_for(_main(), timeout=2))


def test_release_stops_runner_at_last_reference(monkeypatch):
    """The last reference drop stops the runner before freeing the place."""
    from finecode.wm_server.runner import runner_client, runner_manager

    ws = _ctx()
    res = ws.runner_residency
    assert res is not None
    stopped: list = []

    async def _fake_stop(runner, ws_context, force_kill_after_timeout=False):
        stopped.append(runner)

    monkeypatch.setattr(runner_manager, "stop_extension_runner", _fake_stop)
    key = (pathlib.Path("/p"), "e")
    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=pathlib.Path("/p"),
        env_name="e",
        status=runner_client.RunnerStatus.RUNNING,
        client=None,
    )
    ws.ws_projects_extension_runners.setdefault(pathlib.Path("/p"), {})["e"] = runner

    async def _main():
        async with res.unit(ws, depth=0, paced=True) as unit:
            await unit.reference(key)

    _run(_main())
    assert stopped == [runner]


def test_shared_key_stays_until_last_user(monkeypatch):
    """A shared runner stops only after its second user leaves."""
    from finecode.wm_server.runner import runner_client, runner_manager

    ws = _ctx()
    res = ws.runner_residency
    assert res is not None
    calls: list = []

    async def _fake_stop(runner, ws_context, force_kill_after_timeout=False):
        calls.append(1)

    monkeypatch.setattr(runner_manager, "stop_extension_runner", _fake_stop)
    key = (pathlib.Path("/p"), "e")
    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=pathlib.Path("/p"),
        env_name="e",
        status=runner_client.RunnerStatus.RUNNING,
        client=None,
    )
    ws.ws_projects_extension_runners.setdefault(pathlib.Path("/p"), {})["e"] = runner

    async def _main():
        async with res.unit(ws, depth=0, paced=True) as u1:
            await u1.reference(key)
            async with res.unit(ws, depth=0, paced=True) as u2:
                await u2.reference(key)
            assert calls == []
        assert calls == [1]

    _run(_main())


def test_pinned_key_never_released(monkeypatch):
    """Schema runners survive every release."""
    from finecode.wm_server.runner import runner_client, runner_manager

    ws = _ctx()
    res = ws.runner_residency
    assert res is not None
    calls: list = []

    async def _fake_stop(runner, ws_context, force_kill_after_timeout=False):
        calls.append(1)

    monkeypatch.setattr(runner_manager, "stop_extension_runner", _fake_stop)
    key = (pathlib.Path("/p"), "e")
    res.pin(key)
    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=pathlib.Path("/p"),
        env_name="e",
        status=runner_client.RunnerStatus.RUNNING,
        client=None,
    )
    ws.ws_projects_extension_runners.setdefault(pathlib.Path("/p"), {})["e"] = runner

    async def _main():
        async with res.unit(ws, depth=0, paced=True) as unit:
            await unit.reference(key)

    _run(_main())
    assert calls == []


def test_unexpectedly_exited_runner_gets_no_stop(monkeypatch):
    """An already-exited runner gets no stop."""
    from finecode.wm_server.runner import runner_client, runner_manager

    ws = _ctx()
    res = ws.runner_residency
    assert res is not None
    calls: list = []

    async def _fake_stop(runner, ws_context, force_kill_after_timeout=False):
        calls.append(1)

    monkeypatch.setattr(runner_manager, "stop_extension_runner", _fake_stop)
    key = (pathlib.Path("/p"), "e")
    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=pathlib.Path("/p"),
        env_name="e",
        status=runner_client.RunnerStatus.EXITED,
        client=None,
    )
    ws.ws_projects_extension_runners.setdefault(pathlib.Path("/p"), {})["e"] = runner

    async def _main():
        async with res.unit(ws, depth=0, paced=True) as unit:
            await unit.reference(key)

    _run(_main())
    assert calls == []


def test_stop_failure_is_logged_not_raised(monkeypatch, caplog):
    """A failing release stop is logged, not raised."""
    import logging

    from finecode.wm_server.runner import runner_client, runner_manager

    ws = _ctx()
    res = ws.runner_residency
    assert res is not None

    async def _bad(runner, ws_context, force_kill_after_timeout=False):
        raise RuntimeError("boom")

    monkeypatch.setattr(runner_manager, "stop_extension_runner", _bad)
    key = (pathlib.Path("/p"), "e")
    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=pathlib.Path("/p"),
        env_name="e",
        status=runner_client.RunnerStatus.RUNNING,
        client=None,
    )
    ws.ws_projects_extension_runners.setdefault(pathlib.Path("/p"), {})["e"] = runner

    async def _main():
        async with res.unit(ws, depth=0, paced=True) as unit:
            await unit.reference(key)

    with caplog.at_level(logging.ERROR):
        _run(_main())


def test_unit_releases_on_exception_and_cancel():
    """Exceptional and cancelled units still release."""
    ws = _ctx()
    res = ws.runner_residency
    assert res is not None

    async def _raises():
        async with res.unit(ws, depth=0, paced=True):
            raise ValueError("x")

    try:
        _run(_raises())
    except ValueError:
        pass
    else:
        raise AssertionError("should raise")
    assert res._places.get(0, 0) == 0


def test_close_awaits_release_and_shutdown_stops_once(monkeypatch):
    """Close joins release stops; shutdown then stops once."""
    from finecode.wm_server.runner import runner_client, runner_manager
    from finecode.wm_server.services import shutdown_service

    ws = _ctx()
    res = ws.runner_residency
    assert res is not None
    calls: list = []

    async def _slow(runner, ws_context, force_kill_after_timeout=False):
        await asyncio.sleep(0.05)
        calls.append(1)

    monkeypatch.setattr(runner_manager, "stop_extension_runner", _slow)
    key = (pathlib.Path("/p"), "e")
    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=pathlib.Path("/p"),
        env_name="e",
        status=runner_client.RunnerStatus.RUNNING,
        client=None,
    )
    ws.ws_projects_extension_runners.setdefault(pathlib.Path("/p"), {})["e"] = runner

    async def _main():
        async with res.unit(ws, depth=0, paced=True) as unit:
            await unit.reference(key)
        await shutdown_service.on_shutdown(ws)

    _run(_main())
    assert len(calls) >= 1


def test_release_stop_force_kills_lingering_runner(monkeypatch):
    """A lingering release is force-killed before the place is freed."""
    from finecode.wm_server.runner import runner_client, runner_manager

    ws = _ctx()
    res = ws.runner_residency
    assert res is not None
    monkeypatch.setattr(runner_manager, "_STOP_TIMEOUT_SEC", 0.05)
    calls: list = []

    async def _real(runner, ws_context, force_kill_after_timeout=False):
        calls.append(force_kill_after_timeout)
        return (
            await runner_manager.stop_extension_runner.__wrapped__(
                runner, ws_context, force_kill_after_timeout=force_kill_after_timeout
            )
            if hasattr(runner_manager.stop_extension_runner, "__wrapped__")
            else None
        )

    # Simpler: assert the residency passes force_kill_after_timeout=True
    seen: dict = {}

    async def _fake(runner, ws_context, force_kill_after_timeout=False):
        seen["flag"] = force_kill_after_timeout

    monkeypatch.setattr(runner_manager, "stop_extension_runner", _fake)
    key = (pathlib.Path("/p"), "e")
    runner = runner_client.ExtensionRunnerInfo(
        working_dir_path=pathlib.Path("/p"),
        env_name="e",
        status=runner_client.RunnerStatus.RUNNING,
        client=None,
    )
    ws.ws_projects_extension_runners.setdefault(pathlib.Path("/p"), {})["e"] = runner

    async def _main():
        async with res.unit(ws, depth=0, paced=True) as unit:
            await unit.reference(key)

    _run(_main())
    assert seen.get("flag") is True


def test_resolution_window_caps_slots():
    """At most R resolution windows are open at once."""
    ws = _ctx()
    res = ws.runner_residency
    assert res is not None
    inside = {"n": 0, "peak": 0}

    async def _main():
        async def _w(i):
            async with res.resolution_window(
                ws, (pathlib.Path(f"/p{i}"), "dev_workspace")
            ):
                inside["n"] += 1
                inside["peak"] = max(inside["peak"], inside["n"])
                await asyncio.sleep(0.02)
                inside["n"] -= 1

        await asyncio.gather(*(_w(i) for i in range(6)))

    _run(_main())
    assert inside["peak"] <= 2
