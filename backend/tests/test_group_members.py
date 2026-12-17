"""Issue #552: a group says what each member is and whether it serves it.

GET /api/groups (and the control server's list_groups) used to return bare server ids,
so a client had to join against the server list, and a disabled member looked the same
as a running one. These check the per-member status, the note a disable answers with,
and the groups delete_server reports leaving.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, delete

from conftest import LOOPBACK, mint_token

from app.db import get_engine, repo
from app.db.models import Server, Token, User
from app.groups import registry
from app.main import app
from app.registry import service
from app.registry import settings as runtime_settings
from app.supervisor.supervisor import Supervisor

REMOTE = {"runner": "remote", "command": "http://127.0.0.1:9/mcp"}
MCP_HEADERS = {**LOOPBACK, "accept": "application/json, text/event-stream"}


async def _parked(self):
    await asyncio.Event().wait()


@pytest.fixture
def client(monkeypatch):
    # Park the reconciler: nothing here needs a member to really start.
    monkeypatch.setattr(Supervisor, "run_forever", _parked)
    with TestClient(app) as c:
        with Session(get_engine()) as s:
            service.ensure_builtin(s)
        yield c
    with Session(get_engine()) as s:
        runtime_settings.write(s, {"control_plane_auth": "auto", "groups": {}})
        s.execute(delete(Token))
        s.execute(delete(User))
        s.execute(delete(Server))
        s.commit()


def _server(name: str, **fields) -> Server:
    with Session(get_engine()) as session:
        return service.create_server(session, name=name, **{**REMOTE, **fields})


def _groups(groups: dict) -> None:
    with Session(get_engine()) as session:
        runtime_settings.write(session, {"groups": groups})


def _call(client, tool: str, args: dict | None = None):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": args or {}}}
    r = client.post("/api/mcp", json=body, headers=MCP_HEADERS)
    assert r.status_code == 200, r.text
    msg = next(json.loads(line[5:]) for line in r.text.splitlines() if line.startswith("data:"))
    result = msg["result"]
    text = result["content"][0]["text"]
    try:
        return result["isError"], json.loads(text)
    except ValueError:  # an error result is plain text ("404: server not found")
        return result["isError"], text


# --- member status ------------------------------------------------------------- #


def test_list_groups_names_each_member_and_flags_a_disabled_one(client):
    on = _server("Pr Review On", enabled=True)
    off = _server("Ai Vision", enabled=False)
    _groups({"team": [on.id, off.id]})

    [group] = client.get("/api/groups", headers=LOOPBACK).json()
    assert group["members"] == [on.id, off.id]  # the PUT shape is unchanged
    by_id = {m["id"]: m for m in group["member_status"]}
    assert [m["id"] for m in group["member_status"]] == [on.id, off.id]
    assert by_id[off.id] == {
        "id": off.id, "slug": off.slug, "name": "Ai Vision",
        "enabled": False, "state": "stopped", "mounted": False,
    }
    assert by_id[on.id]["slug"] == on.slug and by_id[on.id]["enabled"] is True
    # Never started here, so not in the bundle.
    assert by_id[on.id]["mounted"] is False


def test_mounted_follows_what_the_bundle_serves(client, monkeypatch):
    a = _server("Served", enabled=True)
    b = _server("Not Served", enabled=True)
    _groups({"pair": [a.id, b.id]})
    hub = client.app.state.groups
    monkeypatch.setattr(
        hub, "mounted_members", lambda name: {a.slug: a.id} if name == "pair" else {}
    )

    [group] = client.get("/api/groups", headers=LOOPBACK).json()
    assert [(m["slug"], m["mounted"]) for m in group["member_status"]] == [
        (a.slug, True), (b.slug, False),
    ]


def test_wildcard_group_lists_every_server_but_the_builtin(client):
    a = _server("Alpha", enabled=True)
    b = _server("Bravo", enabled=False)
    _groups({"all": "*"})

    [group] = client.get("/api/groups", headers=LOOPBACK).json()
    assert group["members"] == "*"
    assert {m["id"] for m in group["member_status"]} == {a.id, b.id}


def test_put_group_answers_with_member_status(client):
    a = _server("Alpha")
    r = client.put("/api/groups/solo", json={"members": [a.id]}, headers=LOOPBACK)
    assert r.status_code == 200, r.text
    [member] = r.json()["member_status"]
    assert (member["id"], member["name"], member["enabled"]) == (a.id, "Alpha", False)


def test_list_groups_tool_carries_member_status(client):
    off = _server("Ai Vision", enabled=False)
    _groups({"all": [off.id]})
    is_error, out = _call(client, "list_groups")
    assert not is_error
    [group] = out["items"]
    [member] = group["member_status"]
    assert (member["slug"], member["enabled"], member["mounted"]) == (off.slug, False, False)


# --- disable and delete -------------------------------------------------------- #


def test_disabled_member_warning_names_the_groups(client):
    a = _server("Alpha")
    lone = _server("Lone")
    _groups({"all": "*", "pair": [a.id]})
    with Session(get_engine()) as session:
        warning = registry.disabled_member_warning(session, repo.get_server(session, a.id))
        assert warning is not None
        assert "2 groups (all, pair)" in warning
        assert "/g/all/mcp, /g/pair/mcp" in warning
        assert registry.disabled_member_warning(session, repo.get_server(session, lone.id)) \
            == "lone is disabled but stays a member of 1 group (all). Its tools are out of " \
               "/g/all/mcp until it is enabled again."
    _groups({"pair": [a.id]})
    with Session(get_engine()) as session:
        assert registry.disabled_member_warning(session, repo.get_server(session, lone.id)) is None


def test_disable_answers_with_the_groups_it_leaves(client):
    a = _server("Alpha", enabled=True)
    lone = _server("Lone", enabled=True)
    _groups({"pair": [a.id]})

    r = client.post(f"/api/servers/{a.id}/disable", headers=LOOPBACK)
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] is False
    [warning] = r.json()["warnings"]
    assert "/g/pair/mcp" in warning and "until it is enabled again" in warning

    r = client.post(f"/api/servers/{lone.id}/disable", headers=LOOPBACK)
    assert r.json()["warnings"] == []

    # The tool passes the same note through.
    with Session(get_engine()) as session:
        row = repo.get_server(session, a.id)
        row.enabled = True
        repo.save_server(session, row)
    is_error, out = _call(client, "disable_server", {"server_id": a.id})
    assert not is_error and len(out["warnings"]) == 1


def test_delete_server_tool_reports_the_groups_it_left(client):
    a = _server("Alpha")
    b = _server("Bravo")
    _groups({"all": "*", "pair": [a.id, b.id]})

    is_error, out = _call(client, "delete_server", {"server_id": a.id})
    assert not is_error
    assert out == {"ok": True, "left_groups": ["all", "pair"]}
    groups = {g["name"]: g for g in client.get("/api/groups", headers=LOOPBACK).json()}
    assert groups["pair"]["members"] == [b.id]
    assert [m["id"] for m in groups["pair"]["member_status"]] == [b.id]

    lone = _server("Lone")
    _groups({"pair": [b.id]})
    is_error, out = _call(client, "delete_server", {"server_id": lone.id})
    assert not is_error and out == {"ok": True, "left_groups": []}

    is_error, out = _call(client, "delete_server", {"server_id": "nope"})
    assert is_error and "404" in json.dumps(out)


def test_members_get_no_group_names_on_disable(client):
    """Groups are admin-owned: disabling your own server never reveals which groups an
    admin put it in."""
    admin = {**LOOPBACK, "authorization": f"Bearer {mint_token('control')}"}
    with Session(get_engine()) as session:
        runtime_settings.write(session, {"control_plane_auth": "always"})
    user = client.post("/api/users", json={"name": "Mel", "role": "member"}, headers=admin).json()
    cred = client.post(f"/api/users/{user['id']}/credentials", headers=admin).json()["token"]
    member = {**LOOPBACK, "authorization": f"Bearer {cred}"}

    mine = client.post("/api/servers", json={"name": "mine", **REMOTE}, headers=member).json()
    assert client.put(
        "/api/groups/secret", json={"members": [mine["id"]]}, headers=admin
    ).status_code == 200
    r = client.post(f"/api/servers/{mine['id']}/disable", headers=member)
    assert r.status_code == 200, r.text
    assert r.json()["warnings"] == []
    r = client.post(f"/api/servers/{mine['id']}/disable", headers=admin)
    assert len(r.json()["warnings"]) == 1
