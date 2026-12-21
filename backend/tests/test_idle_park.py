"""Idle mode "park" in the supervisor (issue #554).

The units here are stand-ins, but each wraps a real child process holding memory, so
the sweep parks, wakes and discards real processes through the real engine.
"""

from __future__ import annotations

import asyncio
import os
import signal
import stat
import subprocess
import sys
from datetime import timedelta

import pytest
from sqlmodel import Session

from app.config import get_settings
from app.db import get_engine, init_db, repo
from app.db.models import utcnow
from app.registry import service
from app.registry import settings as runtime_settings
from app.supervisor import park
from app.supervisor.supervisor import Supervisor

init_db()

_HOLDER = (
    "import os, sys, time; x = bytearray(os.urandom(1 << 20)) * 40;"
    " print('ready', flush=True); time.sleep(3600)"
)


class _Unit:
    """A running bridge stand-in whose pid is a real process."""

    def __init__(self, server) -> None:
        self.proc = subprocess.Popen([sys.executable, "-c", _HOLDER], stdout=subprocess.PIPE)
        assert self.proc.stdout.readline().strip() == b"ready"
        self.slug = server.slug
        self.runner = server.runner
        self.config_hash = server.config_hash
        self.state = "running"
        self.port = 49321
        self.last_error = None
        self.tools = [{"name": "cached", "description": "", "input_schema": {}}]
        self.restart_count = 0
        self.last_health = None
        self.startup_status = None
        self.health_failing = False

    @property
    def pid(self):
        return self.proc.pid if self.proc.poll() is None else None

    async def hold(self) -> None:
        self.state = "idle"

    def resume(self) -> None:
        self.state = "running"

    async def stop(self) -> None:
        if self.proc.returncode is None:
            self.proc.kill()
        self.proc.wait(timeout=10)
        self.proc.stdout.close()
        self.state = "stopped"


def _rss_anon_kb(pid: int) -> int:
    with open(f"/proc/{pid}/status") as f:
        return next(int(line.split()[1]) for line in f if line.startswith("RssAnon:"))


def _dump(sid: str):
    return get_settings().data_dir / "parked" / f"{sid}.mem"


@pytest.fixture
def idle_server():
    with Session(get_engine()) as session:
        server = service.create_server(
            session, name="Parker", runner="npx", command="npx", enabled=True,
            idle_timeout_s=30, idle_mode="park",
        )
    yield server
    with Session(get_engine()) as session:
        if repo.get_server(session, server.id) is not None:
            repo.delete_server(session, server.id)


@pytest.fixture
def sup(idle_server, monkeypatch):
    s = Supervisor()
    s.park_unavailable = None  # as if park.probe() passed at boot
    unit = _Unit(idle_server)
    s.units[idle_server.id] = unit
    s._last_activity[idle_server.id] = utcnow() - timedelta(seconds=31)
    s.started = []

    async def fake_start(server, *, activation_started_at=None):
        s.started.append(server.id)
        return None

    monkeypatch.setattr(s, "_try_start", fake_start)
    yield s
    for sid in list(s.units):
        parked = s._parked.pop(sid, None)
        if parked is not None:
            park.discard(parked)
        try:
            s.units[sid].proc.kill()
            s.units[sid].proc.wait(timeout=10)
        except (ProcessLookupError, AttributeError):
            pass
    s.units.clear()


async def test_idle_sweep_parks_when_mode_is_park(sup, idle_server):
    sid = idle_server.id
    unit = sup.units[sid]
    await sup.reconcile_once()

    assert sup.units[sid] is unit and unit.state == "idle"
    assert sup.is_idle(sid) and sid in sup._parked
    assert unit.proc.poll() is None
    assert _rss_anon_kb(unit.pid) < 5_000
    dump = _dump(sid)
    assert stat.S_IMODE(dump.stat().st_mode) == 0o600
    assert stat.S_IMODE(dump.parent.stat().st_mode) == 0o700
    assert sup.park_status(sid)["parked"] is True
    assert sup.park_status(sid)["parked_bytes"] > 30 * (1 << 20)
    with Session(get_engine()) as session:
        assert repo.get_runtime(session, sid).state == "idle"
    assert sup.started == []


async def test_idle_sweep_stops_when_mode_is_stop(sup, idle_server):
    sid = idle_server.id
    with Session(get_engine()) as session:
        service.update_server(session, sid, {"idle_mode": "stop"})
    unit = sup.units[sid]
    await sup.reconcile_once()
    assert sid not in sup.units and sid not in sup._parked and sup.is_idle(sid)
    assert unit.proc.returncode is not None


async def test_the_global_setting_decides_when_the_server_inherits(sup, idle_server):
    sid = idle_server.id
    with Session(get_engine()) as session:
        service.update_server(session, sid, {"idle_mode": None})
        runtime_settings.write(session, {"idle_mode": "park"})
    try:
        await sup.reconcile_once()
        assert sid in sup._parked
    finally:
        with Session(get_engine()) as session:
            runtime_settings.write(session, {"idle_mode": "stop"})


async def test_idle_sweep_stops_when_the_probe_failed(sup, idle_server):
    sid = idle_server.id
    sup.park_unavailable = "Yama ptrace_scope is 3"
    await sup.reconcile_once()
    assert sid not in sup.units and sid not in sup._parked and sup.is_idle(sid)


async def test_a_park_that_fails_falls_back_to_stop(sup, idle_server, monkeypatch):
    sid = idle_server.id

    def broken(roots, path):
        raise park.ParkError("injected")

    monkeypatch.setattr(park, "park", broken)
    await sup.reconcile_once()
    assert sid not in sup.units and sid not in sup._parked and sup.is_idle(sid)


async def test_no_park_with_a_request_in_flight(sup, idle_server):
    sid = idle_server.id
    sup.request_started(sid)
    await sup.reconcile_once()
    assert sid not in sup._parked and sup.units[sid].state == "running"


async def test_no_park_with_a_session_open(sup, idle_server):
    # A handshake-era session lives in the bridge between requests: parking must
    # wait for it exactly as stopping does (#553).
    sid = idle_server.id
    sup.session_opened(sid, "session-1")
    await sup.reconcile_once()
    assert sid not in sup._parked and sup.units[sid].state == "running"
    sup.session_closed(sid, "session-1")
    await sup.reconcile_once()
    assert sid in sup._parked


async def test_wake_from_park_resumes_the_same_process(sup, idle_server):
    sid = idle_server.id
    unit = sup.units[sid]
    pid = unit.pid
    await sup.reconcile_once()
    assert sid in sup._parked

    assert sup.wake(sid) is True
    await sup.reconcile_once()

    assert sup.units[sid] is unit and unit.state == "running" and unit.pid == pid
    assert not sup.is_idle(sid) and sid not in sup._parked
    assert sup.started == []
    assert _rss_anon_kb(pid) > 30_000
    assert not _dump(sid).exists()
    status = sup.park_status(sid)
    assert status["parked"] is False and status["last_wake_at"] is not None


async def test_a_request_to_a_parked_server_wakes_it(sup, idle_server):
    """Group traffic accounts the request without calling wake(); it must still wake."""
    sid = idle_server.id
    await sup.reconcile_once()
    sup.request_started(sid)
    await sup.reconcile_once()
    assert sid not in sup._parked and sup.units[sid].state == "running"


async def test_a_failed_wake_cold_starts(sup, idle_server):
    sid = idle_server.id
    unit = sup.units[sid]
    await sup.reconcile_once()
    os.kill(unit.pid, signal.SIGKILL)

    sup.wake(sid)
    await sup.reconcile_once()

    assert sup.started == [sid]
    assert sid not in sup._parked and unit.proc.returncode == -signal.SIGKILL
    assert not _dump(sid).exists()


async def test_a_config_change_discards_the_parked_tree(sup, idle_server):
    sid = idle_server.id
    unit = sup.units[sid]
    await sup.reconcile_once()
    with Session(get_engine()) as session:
        service.update_server(session, sid, {"args": ["--changed"]})

    await sup.reconcile_once()

    assert sid not in sup.units and sid not in sup._parked
    assert unit.proc.returncode == -signal.SIGKILL
    assert not _dump(sid).exists()
    assert sup.is_idle(sid) and sup.started == []  # still idle; the next wake cold starts


async def test_restart_discards_the_parked_tree(sup, idle_server):
    sid = idle_server.id
    unit = sup.units[sid]
    await sup.reconcile_once()
    await sup.restart(sid)
    assert sid not in sup._parked and unit.proc.returncode == -signal.SIGKILL
    assert not _dump(sid).exists()


async def test_delete_removes_the_dump(sup, idle_server):
    sid = idle_server.id
    unit = sup.units[sid]
    await sup.reconcile_once()
    assert _dump(sid).exists()
    with Session(get_engine()) as session:
        repo.delete_server(session, sid)

    await sup.reconcile_once()

    assert sid not in sup.units and sid not in sup._parked
    assert unit.proc.returncode == -signal.SIGKILL
    assert not _dump(sid).exists()


async def test_boot_sweeps_stale_dumps():
    stale = get_settings().data_dir / "parked" / "gone.mem"
    stale.parent.mkdir(mode=0o700, exist_ok=True)
    stale.write_bytes(b"secret")
    s = Supervisor()
    await s.boot_reset()
    assert not stale.exists()


async def test_boot_never_probes(monkeypatch):
    # A host where nothing parks shouldn't spawn and trace a probe child on every boot
    # (nor log about it).
    calls = []
    monkeypatch.setattr(park, "probe", lambda *a, **k: calls.append(a))
    await Supervisor().boot_reset()
    assert calls == []


async def test_the_first_park_probes_once(sup, idle_server, monkeypatch):
    calls = []
    real = park.probe

    def spy(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(park, "probe", spy)
    sup.park_unavailable = "not probed"
    await sup.reconcile_once()
    assert len(calls) == 1 and sup.park_unavailable is None
    assert idle_server.id in sup._parked
    await sup.reconcile_once()
    assert len(calls) == 1


def test_the_probe_parks_a_child_running_as_the_child_user(monkeypatch):
    """Under MCPE_CHILD_UID the stdio children run as another user. The supervisor (root,
    their ancestor) must still trace them, so the boot probe tries exactly that."""
    from app.runners import child_user

    monkeypatch.setattr(child_user, "ids", lambda: (65534, 65534))
    argvs = []
    real = park.probe

    def spy(directory, argv=None, env=None, **kwargs):
        argvs.append(argv)
        return real(directory, argv, env, **kwargs)

    monkeypatch.setattr(park, "probe", spy)
    s = Supervisor()
    s._probe_parking()
    assert argvs[0][0] == child_user.SETPRIV and "--reuid=65534" in argvs[0]
    # Only root can drop to another user (MCPE_CHILD_UID needs root in production
    # too); elsewhere the probe's child can't start and parking stays off.
    if os.geteuid() == 0:
        assert s.park_unavailable is None
    else:
        assert s.park_unavailable is not None


def test_a_refused_trace_names_the_missing_capability(monkeypatch, tmp_path):
    """Inside Docker, root can't trace a child running as another user (MCPE_CHILD_UID)
    without CAP_SYS_PTRACE. The probe says how to fix that instead of a raw errno."""
    import asyncio.unix_events

    monkeypatch.setattr(park.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(asyncio.unix_events, "can_use_pidfd", lambda: True, raising=False)

    def refused(roots, path):
        try:
            raise PermissionError(1, "Operation not permitted")
        except PermissionError as exc:
            raise park.ParkError(f"park failed: {exc}") from exc

    monkeypatch.setattr(park, "park", refused)
    reason = park.probe(tmp_path)
    assert "--cap-add=SYS_PTRACE" in reason and "MCPE_CHILD_UID" in reason


def test_the_probe_refuses_a_loop_that_reaps_children_itself(monkeypatch, tmp_path):
    """uvloop (uvicorn's default whenever it's installed) reaps its subprocesses with
    waitpid on every SIGCHLD. A ptrace stop is reported to any waitpid in the tracer's
    process, so it takes the bridge's stop: the park times out ("did not stop in
    time") and the loop records the still-running bridge as exited, so the stop that
    follows never signals it and every idle sweep leaks a server."""
    import asyncio.unix_events

    import uvloop

    monkeypatch.setattr(park.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(asyncio.unix_events, "can_use_pidfd", lambda: True, raising=False)
    loop = uvloop.new_event_loop()
    try:
        reason = park.probe(tmp_path, loop=loop)
    finally:
        loop.close()
    assert reason is not None and "--loop asyncio" in reason


async def test_the_supervisor_probes_with_its_own_loop(sup, idle_server, monkeypatch):
    loops = []

    def spy(*args, **kwargs):
        loops.append(kwargs.get("loop"))
        return "nope"

    monkeypatch.setattr(park, "probe", spy)
    sup.park_unavailable = "not probed"
    await sup.reconcile_once()
    assert loops == [asyncio.get_running_loop()]
