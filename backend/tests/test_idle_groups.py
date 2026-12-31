"""Issue #548, resolved: an idle timeout no longer takes a member out of its groups.

A group lists an idle member's tools from its cache, and a call to one wakes that
member alone (ADR-0002), so a write needs no warning and GET /api/groups reports an
idle member as served. The server detail still names its groups (admins only).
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
from app.groups.hub import GroupHub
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


def _server(session: Session, name: str, **fields) -> str:
    """Create a server and return its id (the row detaches when the session closes)."""
    return service.create_server(session, name=name, **{**REMOTE, **fields}).id


def _groups(groups: dict, **changes) -> None:
    with Session(get_engine()) as session:
        runtime_settings.write(session, {"groups": groups, **changes})


# --- registry helpers ---------------------------------------------------------- #


def test_groups_of_resolves_named_and_wildcard_groups():
    with Session(get_engine()) as session:
        a = _server(session, "Member A")
        b = _server(session, "Member B")
    _groups({"all": "*", "pair": [a, b], "solo": [b]})
    with Session(get_engine()) as session:
        assert registry.groups_of(session, a) == ["all", "pair"]
        assert registry.groups_of(session, b) == ["all", "pair", "solo"]
        assert registry.groups_of(session, "ghost") == []


def test_groups_of_leaves_the_builtin_server_out_of_wildcards():
    with Session(get_engine()) as session:
        service.ensure_builtin(session)
        builtin = service.get_builtin(session).id
    _groups({"all": "*", "admin": [builtin]})
    with Session(get_engine()) as session:
        assert registry.groups_of(session, builtin) == ["admin"]


# --- API ----------------------------------------------------------------------- #


def test_an_idle_timeout_on_a_group_member_needs_no_warning():
    _groups({"all": "*"})
    with TestClient(app) as client:
        client.app.state.supervisor.on_converged = None
        r = client.post(
            "/api/servers",
            json={"name": "sleepy", **REMOTE, "idle_timeout_s": 45},
            headers=LOOPBACK,
        )
        assert r.status_code == 201, r.text
        assert r.json()["warnings"] == []
        sid = r.json()["id"]
        r = client.patch(f"/api/servers/{sid}", json={"idle_timeout_s": 300}, headers=LOOPBACK)
        assert r.status_code == 200, r.text
        assert r.json()["warnings"] == []
        # The detail still names its groups.
        detail = client.get(f"/api/servers/{sid}", headers=LOOPBACK).json()
        assert detail["groups"] == ["all"]


def test_list_groups_reports_an_idle_member_as_served(monkeypatch):
    # Stubbed before the app starts: clearing on_converged later can't stop a sync the
    # boot pass is already in, and that sync would wipe the entry planted below.
    async def no_sync(self, supervisor):
        pass

    monkeypatch.setattr(GroupHub, "sync", no_sync)
    with Session(get_engine()) as session:
        idle = _server(session, "Gone Idle", enabled=True, idle_timeout_s=30)
        off = _server(session, "Disabled", enabled=False)
    _groups({"team": [idle, off]})
    with TestClient(app) as client:
        hub = client.app.state.groups
        hub._sleeping["team"] = {"gone-idle": idle}
        try:
            [group] = client.get("/api/groups", headers=LOOPBACK).json()
            mounted = {m["id"]: m["mounted"] for m in group["member_status"]}
            assert mounted == {idle: True, off: False}
            assert "idle_members" not in group and "idle_timeout_members" not in group
        finally:
            hub._sleeping.pop("team", None)


def test_members_get_no_group_names():
    """Groups are admin-owned: a member's own server never reveals which groups an admin
    put it in."""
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
        assert client.get(f"/api/servers/{mine['id']}", headers=admin).json()["groups"] == ["secret"]
