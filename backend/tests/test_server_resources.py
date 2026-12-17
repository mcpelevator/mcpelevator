"""Per-server memory and process counts (issue #551): reading /proc into one table,
tying each process to its server's bridge, and the figures in ``GET /api/servers``,
``GET /api/servers/{id}`` and the control MCP's ``list_servers`` / ``server_health``."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, delete

from conftest import LOOPBACK, mint_token

from app.db import get_engine
from app.db.models import Server, Token, User
from app.main import app
from app.registry import service
from app.registry import settings as runtime_settings
from app.supervisor import resources
from app.supervisor.supervisor import Supervisor
from app.supervisor.unit import ServerUnit
from app.util import hash_token

linux_only = pytest.mark.skipif(resources.snapshot() is None, reason="needs a readable /proc")

PAGE = resources._page_size()


def _stat(pid: int, ppid: int, sid: int, rss_pages: int, comm: str = "proc") -> str:
    # Fields 3..24 of /proc/<pid>/stat; the ones in between are zeros.
    rest = ["S", str(ppid), str(sid), str(sid)] + ["0"] * 17 + [str(rss_pages)] + ["0"] * 20
    return f"{pid} ({comm}) " + " ".join(rest) + "\n"


def _fake_proc(tmp_path: Path, rows: list[tuple[int, int, int, int]], **comms: str) -> Path:
    for pid, ppid, sid, rss in rows:
        (tmp_path / str(pid)).mkdir()
        comm = comms.get(f"p{pid}", "proc")
        (tmp_path / str(pid) / "stat").write_text(_stat(pid, ppid, sid, rss, comm))
    (tmp_path / "self").mkdir()  # non-numeric entries are skipped
    (tmp_path / "meminfo").write_text("")
    return tmp_path


# ---- the table ---------------------------------------------------------------------------


def test_a_bridge_owns_its_tree_and_its_session(tmp_path):
    proc = _fake_proc(
        tmp_path,
        [
            (1, 0, 1, 10),  # init
            (100, 1, 100, 50),  # control plane
            (200, 100, 200, 30),  # bridge A (session leader)
            (201, 200, 200, 20),  # A's npx child
            (202, 201, 202, 5),  # a grandchild that called setsid: found by parent
            (203, 1, 200, 7),  # an orphan reparented to init: found by session
            (300, 100, 300, 40),  # bridge B
            (301, 300, 300, 9),
        ],
    )
    table = resources.snapshot(proc)
    assert table is not None
    assert table.usage(200) == resources.Usage(rss_bytes=(30 + 20 + 5 + 7) * PAGE, processes=4)
    assert table.usage(300) == resources.Usage(rss_bytes=(40 + 9) * PAGE, processes=2)
    # A bridge that exited between the unit's check and the read, or no bridge at all.
    assert table.usage(999) is None
    assert table.usage(None) is None


def test_an_orphan_in_a_descendants_own_session_is_counted(tmp_path):
    """A child that calls setsid leads its own session; a worker it started that is then
    reparented to init keeps that session, and is found through the child."""
    proc = _fake_proc(
        tmp_path,
        [
            (1, 0, 1, 10),
            (100, 1, 100, 30),  # bridge
            (200, 100, 200, 20),  # child that called setsid
            (201, 1, 200, 5),  # its worker, orphaned to init
            (300, 1, 300, 8),  # an unrelated session
        ],
    )
    table = resources.snapshot(proc)
    assert table is not None
    assert table.usage(100) == resources.Usage(rss_bytes=(30 + 20 + 5) * PAGE, processes=3)


def test_a_command_name_with_spaces_and_parentheses_parses(tmp_path):
    proc = _fake_proc(tmp_path, [(10, 1, 10, 3), (11, 10, 10, 4)], p11="node (worker) x)")
    table = resources.snapshot(proc)
    assert table is not None
    assert table.usage(10) == resources.Usage(rss_bytes=7 * PAGE, processes=2)


def test_unreadable_or_garbled_entries_are_left_out(tmp_path):
    proc = _fake_proc(tmp_path, [(10, 1, 10, 3), (11, 10, 10, 4)])
    (proc / "12").mkdir()  # exited mid-read: no stat file
    (proc / "13").mkdir()
    (proc / "13" / "stat").write_text("13 (truncated")  # no closing parenthesis
    (proc / "14").mkdir()
    (proc / "14" / "stat").write_text("14 (short) S 10\n")  # too few fields
    table = resources.snapshot(proc)
    assert table is not None
    assert table.usage(10) == resources.Usage(rss_bytes=7 * PAGE, processes=2)


def test_no_proc_means_no_figures(tmp_path):
    assert resources.snapshot(tmp_path / "missing") is None
    assert resources.snapshot(tmp_path) is None  # readable but empty (no processes)


@linux_only
def test_real_processes_are_counted_with_orphans():
    # sh, a sleep it waits on, and a sleep whose subshell exited (reparented, same session).
    proc = subprocess.Popen(
        ["/bin/sh", "-c", "(sleep 60 &); sleep 60 & wait"], start_new_session=True
    )
    try:
        usage = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            usage = resources.snapshot().usage(proc.pid)
            if usage is not None and usage.processes == 3:
                break
            time.sleep(0.05)
        assert usage is not None and usage.processes == 3, usage
        assert usage.rss_bytes > 0
    finally:
        os.killpg(proc.pid, 9)
        proc.wait()


# ---- a real bridge -----------------------------------------------------------------------

FIXTURE = Path(__file__).with_name("stdio_server_fixture.py")


@linux_only
async def test_a_running_bridge_counts_itself_and_its_stdio_child(tmp_path, monkeypatch):
    from app.supervisor import unit as unit_module

    settings = SimpleNamespace(
        bridge_host="127.0.0.1", backend_root=Path(__file__).parents[1], data_dir=tmp_path,
        start_timeout_s=30.0, restart_budget=1, restart_stable_s=0.1,
    )
    monkeypatch.setattr(unit_module, "get_settings", lambda: settings)
    work = tmp_path / "work"
    work.mkdir()
    (work / "setup-complete").touch()  # the fixture refuses to start without it
    server = Server(
        id="mem-unit", slug="mem-unit", name="Mem unit", runner="command",
        command=sys.executable, args=[str(FIXTURE)], env={}, cwd=str(work),
        config_hash="hash",
    )
    unit = ServerUnit(server)
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    await unit.start(port)
    try:
        async with asyncio.timeout(30):
            while unit.state not in ("running", "failed"):
                await asyncio.sleep(0.05)
        assert unit.state == "running", "\n".join(unit.logs.snapshot())
        usage = resources.snapshot().usage(unit.pid)
        assert usage is not None
        assert usage.processes >= 2  # the bridge and the python stdio child
        assert usage.rss_bytes > 10 * 1024 * 1024  # two Python interpreters
    finally:
        await unit.stop()


# ---- the API and the control MCP ---------------------------------------------------------


async def _parked(self):
    await asyncio.Event().wait()


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(Supervisor, "run_forever", _parked)
    with TestClient(app) as c:
        with Session(get_engine()) as s:
            service.ensure_builtin(s)  # the control MCP's tools are served through it
        yield c
    with Session(get_engine()) as s:
        runtime_settings.write(s, {"control_plane_auth": "auto", "groups": {}})
        s.execute(delete(Token))
        s.execute(delete(User))
        s.execute(delete(Server))
        s.commit()


@pytest.fixture
def busy_server(client):
    """An enabled server whose unit is "running" with a real process group under it:
    sh and two sleeps, so three processes."""
    created = client.post(
        "/api/servers",
        json={"name": "Busy", "runner": "command", "command": "/bin/true"},
        headers=LOOPBACK,
    ).json()
    group = subprocess.Popen(["/bin/sh", "-c", "sleep 60 & sleep 60; wait"], start_new_session=True)
    with Session(get_engine()) as session:
        server = service.set_enabled(session, created["id"], True)
        unit = ServerUnit(server)
        unit.state = "running"
        unit.port = 49995
        unit.proc = SimpleNamespace(pid=group.pid, returncode=None)
        client.app.state.supervisor.units[server.id] = unit
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        usage = resources.snapshot().usage(group.pid)
        if usage is not None and usage.processes == 3:
            break
        time.sleep(0.05)
    try:
        yield created
    finally:
        client.app.state.supervisor.units.pop(created["id"], None)
        os.killpg(group.pid, 9)
        group.wait()


@linux_only
def test_listing_and_detail_report_memory_and_processes(client, busy_server):
    listed = client.get("/api/servers", headers=LOOPBACK).json()
    row = next(item for item in listed if item["id"] == busy_server["id"])
    assert row["processes"] == 3
    assert row["rss_bytes"] > 0

    detail = client.get(f"/api/servers/{busy_server['id']}", headers=LOOPBACK).json()
    assert detail["processes"] == 3
    assert detail["rss_bytes"] > 0


def test_a_server_with_no_live_bridge_reports_none(client):
    created = client.post(
        "/api/servers",
        json={"name": "Idle", "runner": "command", "command": "/bin/true"},
        headers=LOOPBACK,
    ).json()
    listed = client.get("/api/servers", headers=LOOPBACK).json()
    row = next(item for item in listed if item["id"] == created["id"])
    assert (row["rss_bytes"], row["processes"]) == (None, None)
    detail = client.get(f"/api/servers/{created['id']}", headers=LOOPBACK).json()
    assert (detail["rss_bytes"], detail["processes"]) == (None, None)


def test_a_stale_runtime_pid_is_never_measured(client):
    """A runtime row's pid outlives the process (a restart of the control plane), so a
    reused pid would be some other program's memory: only a live unit's bridge counts."""
    from app.db import repo

    created = client.post(
        "/api/servers",
        json={"name": "Stale", "runner": "command", "command": "/bin/true"},
        headers=LOOPBACK,
    ).json()
    with Session(get_engine()) as session:
        repo.upsert_runtime(
            session, created["id"], state="stopped", pid=os.getpid(), port=49994,
            last_error=None, tools=[],
        )
    # Some other unit is live, so /proc is read and this pid is in it.
    busy = ServerUnit(Server(id="other", slug="other", name="o", runner="command", command="x"))
    busy.proc = SimpleNamespace(pid=os.getpid(), returncode=None)
    client.app.state.supervisor.units["other"] = busy
    try:
        listed = client.get("/api/servers", headers=LOOPBACK).json()
    finally:
        client.app.state.supervisor.units.pop("other")
    row = next(item for item in listed if item["id"] == created["id"])
    assert row["pid"] == os.getpid()  # the row still shows it, as before
    assert (row["rss_bytes"], row["processes"]) == (None, None)


def test_no_proc_leaves_the_figures_out(client, busy_server, monkeypatch):
    monkeypatch.setattr(resources, "PROC", Path("/nonexistent-proc"))
    listed = client.get("/api/servers", headers=LOOPBACK).json()
    row = next(item for item in listed if item["id"] == busy_server["id"])
    assert row["state"] == "running"
    assert (row["rss_bytes"], row["processes"]) == (None, None)


@linux_only
def test_control_mcp_list_servers_and_server_health_report_them(client, busy_server):
    from test_control_mcp import _call

    _, brief = _call(client, "list_servers", {"brief": True})
    row = next(item for item in brief["items"] if item["id"] == busy_server["id"])
    assert row["processes"] == 3 and row["rss_bytes"] > 0

    is_error, health = _call(client, "server_health", {"slug": busy_server["slug"]})
    assert not is_error, health
    assert health["running"] is True
    assert health["processes"] == 3 and health["rss_bytes"] > 0


def test_the_public_health_route_stays_coarse(client, busy_server):
    """``/api/health/{slug}`` is a balancer probe and never carries inventory detail;
    the figures are added by the control MCP's tool, not the route."""
    body = client.get(f"/api/health/{busy_server['slug']}", headers=LOOPBACK).json()
    assert set(body) == {"slug", "running", "status"}


@linux_only
@pytest.mark.parametrize("route", ["list", "detail"])
def test_a_credential_revoked_during_the_scan_is_refused(client, busy_server, monkeypatch, route):
    """The /proc read is awaited, so the caller's authority is re-read after it: a token
    revoked meanwhile gets the standard 401, not the inventory."""
    from app.db import repo

    raw = mint_token("control")
    auth = {**LOOPBACK, "authorization": f"Bearer {raw}"}
    with Session(get_engine()) as s:
        runtime_settings.write(s, {"control_plane_auth": "always"})
    real = resources.snapshot

    def revoke_then_read(proc=None):
        with Session(get_engine()) as s:
            token = repo.get_token_by_hash(s, hash_token(raw))
            s.delete(token)
            s.commit()
        return real(proc)

    monkeypatch.setattr(resources, "snapshot", revoke_then_read)
    path = "/api/servers" if route == "list" else f"/api/servers/{busy_server['id']}"
    assert client.get(path, headers=auth).status_code == 401


@linux_only
def test_a_parked_server_reports_parked_and_its_dump(client, busy_server, tmp_path):
    """Issue #554: idle mode park keeps the processes, frozen, so the figures stay and
    ``parked`` / ``parked_bytes`` / ``last_wake_at`` say what happened to them."""
    from app.supervisor import park
    from test_control_mcp import _call

    sup = client.app.state.supervisor
    sid = busy_server["id"]
    unit = sup.units[sid]
    sup._parked[sid] = park.park([unit.pid], tmp_path / "busy.mem")
    unit.state = "idle"
    sup._idle.add(sid)
    try:
        listed = client.get("/api/servers", headers=LOOPBACK).json()
        row = next(item for item in listed if item["id"] == sid)
        assert row["state"] == "idle" and row["parked"] is True
        assert row["parked_bytes"] > 0 and row["processes"] == 3
        assert row["last_wake_at"] is None

        _, brief = _call(client, "list_servers", {"brief": True})
        assert next(i for i in brief["items"] if i["id"] == sid)["parked"] is True
        is_error, health = _call(client, "server_health", {"slug": busy_server["slug"]})
        assert not is_error, health
        assert health["status"] == "idle" and health["parked"] is True
        assert health["parked_bytes"] == row["parked_bytes"]
    finally:
        assert park.wake(sup._parked.pop(sid))
        sup._idle.discard(sid)
