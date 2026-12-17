"""Issue #548: an idle timeout takes a group member out of its groups.

A group mounts only RUNNING members and /g traffic never wakes an idle one (ADR-0002),
so these check that the operator is told: the create/update response warns, the server
detail names the groups (admins only), and GET /api/groups reports which members are
idle now and which have an idle timeout at all.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlmodel import Session

from conftest import LOOPBACK, mint_token

from app.db import get_engine, init_db, repo
from app.db.models import Server, Token, User
from app.groups import registry
from app.main import app
from app.registry import service
from app.registry import settings as runtime_settings

init_db()

REMOTE = {"runner": "remote", "command": "http://127.0.0.1:9/mcp"}


@pytest.fixture(autouse=True)
def _clean():
    yield
    with Session(get_engine()) as session:
        runtime_settings.write(
            session,
            {"groups": {}, "idle_timeout_s": 0, "control_plane_auth": "auto"},
        )
        session.execute(delete(Token))
        session.execute(delete(User))
        session.execute(delete(Server))
        session.commit()


def _server(session: Session, name: str, **fields) -> Server:
    return service.create_server(session, name=name, **{**REMOTE, **fields})


def _groups(groups: dict, **changes) -> None:
    with Session(get_engine()) as session:
        runtime_settings.write(session, {"groups": groups, **changes})


# --- registry helpers ---------------------------------------------------------- #


def test_groups_of_resolves_named_and_wildcard_groups():
    with Session(get_engine()) as session:
        a = _server(session, "Member A")
        b = _server(session, "Member B")
    _groups({"all": "*", "pair": [a.id, b.id], "solo": [b.id]})
    with Session(get_engine()) as session:
        assert registry.groups_of(session, a.id) == ["all", "pair"]
        assert registry.groups_of(session, b.id) == ["all", "pair", "solo"]
        assert registry.groups_of(session, "ghost") == []


def test_groups_of_leaves_the_builtin_server_out_of_wildcards():
    with Session(get_engine()) as session:
        builtin = service.get_builtin(session)
        if builtin is None:
            pytest.skip("no built-in control server in this database")
        _groups({"all": "*", "admin": [builtin.id]})
        assert registry.groups_of(session, builtin.id) == ["admin"]


def test_warning_needs_both_an_idle_timeout_and_a_group():
    with Session(get_engine()) as session:
        lone = _server(session, "Lone", idle_timeout_s=60)
        pinned = _server(session, "Pinned", idle_timeout_s=0)
        timed = _server(session, "Timed", idle_timeout_s=60)
        inherits = _server(session, "Inherits")
    _groups({"team": [pinned.id, timed.id, inherits.id]})
    with Session(get_engine()) as session:
        assert registry.idle_drop_warning(session, lone) is None  # in no group
        assert registry.idle_drop_warning(session, pinned) is None  # never idles
        assert registry.idle_drop_warning(session, inherits) is None  # global default is 0
        warning = registry.idle_drop_warning(session, timed)
        assert warning is not None
        assert "60s (its own idle timeout)" in warning
        assert "/g/team/mcp" in warning and f"/s/{timed.slug}/mcp" in warning

        # The global default reaches members that inherit it.
        runtime_settings.write(session, {"idle_timeout_s": 120})
        warning = registry.idle_drop_warning(session, inherits)
        assert warning is not None and "120s (the global idle default)" in warning
        assert registry.idle_drop_warning(session, pinned) is None


# --- API ----------------------------------------------------------------------- #


def test_update_warns_when_an_idle_timeout_takes_a_member_out_of_its_groups():
    with TestClient(app) as client:
        client.app.state.supervisor.on_converged = None
        r = client.post("/api/servers", json={"name": "abook", **REMOTE}, headers=LOOPBACK)
        assert r.status_code == 201, r.text
        assert r.json()["warnings"] == []
        sid = r.json()["id"]
        assert client.put(
            "/api/groups/abook", json={"members": [sid]}, headers=LOOPBACK
        ).status_code == 200

        r = client.patch(f"/api/servers/{sid}", json={"idle_timeout_s": 300}, headers=LOOPBACK)
        assert r.status_code == 200, r.text
        [warning] = r.json()["warnings"]
        assert "/g/abook/mcp" in warning and "idle_timeout_s to 0" in warning

        # The server's own 0 keeps it in the group: no warning.
        r = client.patch(f"/api/servers/{sid}", json={"idle_timeout_s": 0}, headers=LOOPBACK)
        assert r.json()["warnings"] == []

        # The detail names its groups, so the edit form can warn as the value is typed.
        detail = client.get(f"/api/servers/{sid}", headers=LOOPBACK).json()
        assert detail["groups"] == ["abook"]


def test_create_warns_for_a_new_member_of_a_wildcard_group():
    _groups({"all": "*"})
    with TestClient(app) as client:
        client.app.state.supervisor.on_converged = None
        r = client.post(
            "/api/servers",
            json={"name": "sleepy", **REMOTE, "idle_timeout_s": 45},
            headers=LOOPBACK,
        )
        assert r.status_code == 201, r.text
        [warning] = r.json()["warnings"]
        assert "/g/all/mcp" in warning


def test_list_groups_reports_idle_and_idle_timeout_members():
    with Session(get_engine()) as session:
        idle = _server(session, "Gone Idle", enabled=True, idle_timeout_s=30)
        timed = _server(session, "Will Idle", enabled=True, idle_timeout_s=30)
        always = _server(session, "Always On", enabled=True, idle_timeout_s=0)
        off = _server(session, "Disabled", enabled=False, idle_timeout_s=30)
    _groups({"team": [idle.id, timed.id, always.id, off.id]})
    with TestClient(app) as client:
        sup = client.app.state.supervisor
        sup.on_converged = None
        sup._idle.add(idle.id)
        try:
            [group] = client.get("/api/groups", headers=LOOPBACK).json()
            assert group["idle_members"] == [idle.id]
            # A disabled member is in no bundle whatever its timeout, so it isn't listed.
            assert group["idle_timeout_members"] == [idle.id, timed.id]

            # The global default counts for a member that inherits it.
            with Session(get_engine()) as session:
                row = repo.get_server(session, always.id)
                row.idle_timeout_s = None
                repo.save_server(session, row)
                runtime_settings.write(session, {"idle_timeout_s": 600})
            [group] = client.get("/api/groups", headers=LOOPBACK).json()
            assert group["idle_timeout_members"] == [idle.id, timed.id, always.id]

            # PUT answers with the same fields.
            r = client.put("/api/groups/team", json={"members": [idle.id]}, headers=LOOPBACK)
            assert r.json()["idle_members"] == [idle.id]
        finally:
            sup._idle.discard(idle.id)


def test_members_get_no_group_names():
    """Groups are admin-owned: a member's own server never reveals which groups an admin
    put it in, in its detail or in a write's warnings."""
    with TestClient(app) as client:
        client.app.state.supervisor.on_converged = None
        admin = {**LOOPBACK, "authorization": f"Bearer {mint_token('control')}"}
        with Session(get_engine()) as session:
            runtime_settings.write(session, {"control_plane_auth": "always"})
        user = client.post(
            "/api/users", json={"name": "Mel", "role": "member"}, headers=admin
        ).json()
        cred = client.post(f"/api/users/{user['id']}/credentials", headers=admin).json()["token"]
        member = {**LOOPBACK, "authorization": f"Bearer {cred}"}

        mine = client.post("/api/servers", json={"name": "mine", **REMOTE}, headers=member).json()
        assert client.put(
            "/api/groups/secret", json={"members": [mine["id"]]}, headers=admin
        ).status_code == 200
        r = client.patch(
            f"/api/servers/{mine['id']}", json={"idle_timeout_s": 60}, headers=member
        )
        assert r.status_code == 200, r.text
        assert r.json()["warnings"] == []
        assert client.get(f"/api/servers/{mine['id']}", headers=member).json()["groups"] == []
        # The admin sees both.
        r = client.patch(
            f"/api/servers/{mine['id']}", json={"idle_timeout_s": 60}, headers=admin
        )
        assert len(r.json()["warnings"]) == 1
        assert client.get(f"/api/servers/{mine['id']}", headers=admin).json()["groups"] == ["secret"]
