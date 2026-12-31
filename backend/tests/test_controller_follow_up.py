"""An opted-in controller gets one call after its routes open, and it can't close them."""

import asyncio

import pytest
from app.db import get_engine, repo
from app.plugins import controllers
from app.plugins.controller_contract import Outcome
from conftest import create_server
from pydantic import ValidationError
from sqlmodel import Session
from test_controller_contract import FORM
from test_controller_exposure import CONTROL, setup

IDENTITY = "org.example/inventory"


def ready(server, state, follow_up=True):
    return Outcome(status="ready", message="Published", state=state, followUp=follow_up,
                   endpoints=[{"target": server["id"], "path": f"/s/{server['slug']}/mcp", "auth": "bearer"}])


def row():
    with Session(get_engine()) as session:
        return controllers.read(session, IDENTITY)


@pytest.fixture
def follower(tmp_path, monkeypatch):
    client, server = setup(tmp_path, monkeypatch, {**FORM, "followUpVersion": 1})
    yield client, server
    client.__exit__(None, None, None)


def test_follow_up_runs_with_routes_open_and_only_saves_state(follower, monkeypatch):
    client, server = follower
    calls = []

    async def worker(_, params, **options):
        calls.append(params["action"])
        if params["action"] != "published":
            return ready(server, params["state"])
        saved = row()
        assert saved["status"] == "ready" and list(saved["routes"]) == [f"/s/{server['slug']}/mcp"]
        assert options["deadline"] <= 30
        return Outcome(status="blocked", message="Ignored", state={"synced": 1})

    monkeypatch.setattr(controllers, "dispatch", worker)
    panel = client.post(CONTROL + "/sync", json={}).raise_for_status().json()
    assert calls[:2] == ["sync", "published"]
    assert panel["status"] == "ready" and panel["message"] == "Published"
    assert controllers.open_state(row()) == {"synced": 1}
    # A drift check can ask again. An explicit preview never does.
    calls.clear()
    client.post(CONTROL + "/sync", json={}).raise_for_status()
    client.post(CONTROL + "/preview", json={}).raise_for_status()
    assert calls == ["preview", "published", "preview"]


@pytest.mark.parametrize("failure", [ValueError("secret-detail"), asyncio.TimeoutError()])
def test_failed_follow_up_leaves_the_published_result_alone(follower, monkeypatch, caplog, failure):
    client, server = follower

    async def worker(_, params, **__):
        if params["action"] == "published":
            raise failure
        return ready(server, {"checkpoint": 1} if params["action"] == "sync" else params["state"])

    monkeypatch.setattr(controllers, "dispatch", worker)
    panel = client.post(CONTROL + "/sync", json={}).raise_for_status().json()
    saved = row()
    assert panel["status"] == "ready" and saved["routes"] and saved["attempts"] == 0
    assert controllers.open_state(saved) == {"checkpoint": 1}
    assert "secret-detail" not in caplog.text


def test_follow_up_never_receives_the_consumed_continuation(tmp_path, monkeypatch):
    client, server = setup(tmp_path, monkeypatch, {**FORM, "followUpVersion": 1, "continuationVersion": 1})
    seen = []

    async def worker(_, params, *, before_write=None, **__):
        if before_write:
            before_write()
        seen.append((params["action"], params["continuation"]))
        if not params["state"]:
            return Outcome(status="progress", message="Prepared", state={"create": 1}, continuation="d" * 64)
        return ready(server, params["state"], params["action"] == "sync")

    monkeypatch.setattr(controllers, "dispatch", worker)
    with client:
        for _ in range(2):
            client.post(CONTROL + "/sync", json={}).raise_for_status()
    # The background scheduler can win either pass, so check the calls and not who made them.
    assert seen[:3] == [("sync", ""), ("sync", "d" * 64), ("published", "")]


def test_undeclared_follow_up_fails_closed(tmp_path, monkeypatch):
    client, server = setup(tmp_path, monkeypatch, FORM)
    seen = []

    async def worker(_, params, **__):
        seen.append(params)
        return ready(server, params["state"])

    monkeypatch.setattr(controllers, "dispatch", worker)
    with client:
        panel = client.post(CONTROL + "/sync", json={}).raise_for_status().json()
    assert panel["status"] == "retry" and not row()["routes"]
    assert {p["action"] for p in seen} == {"sync"}
    assert all("tools" not in target for p in seen for target in p["registry"].values())


def test_follow_up_is_only_part_of_a_ready_result():
    with pytest.raises(ValidationError):
        Outcome(status="progress", message="Working", followUp=True)


def test_tool_fingerprints_follow_the_last_known_tools(follower):
    client, server = follower
    client.put("/api/groups/lab", json={"members": [server["id"]]}).raise_for_status()

    def prints(tools, state="running", enabled=True):
        with Session(get_engine()) as session:
            repo.upsert_runtime(session, server["id"], state=state, tools=tools)
            repo.get_server(session, server["id"]).enabled = enabled
            session.commit()
            view = controllers.registry_view(session)
            before = controllers.signature(view)
            described = controllers.with_tools(session, view)
            # The registry signature closes routes when it changes, so tools stay out of it.
            assert controllers.signature(controllers.registry_view(session)) == before
        return [described[k]["tools"] for k in sorted(described, key=lambda k: k.startswith("group:"))
                if k == server["id"] or k.startswith("group:lab:")]

    first = prints([{"name": "a"}])
    assert all(first) and prints([{"name": "a"}], "idle") == first
    changed = prints([{"name": "b"}])
    assert all(changed) and not set(first) & set(changed)
    # Unknown while a server starts, so nothing syncs a half-empty list.
    assert prints([], "starting") == ["", ""] == prints([], "stopped")
    # A server that reports no tools is known to have none.
    empty = prints([])
    assert all(empty) and not set(empty) & set(first + changed)
    # A disabled or failed member is simply absent from its group.
    assert prints([{"name": "a"}], enabled=False)[0] == "" == prints([], "failed")[0]
    assert prints([], "failed")[1]


def test_group_fingerprint_drops_an_idle_member_the_group_stops_listing(follower):
    client, server = follower
    client.put("/api/groups/lab", json={"members": [server["id"]]}).raise_for_status()

    def group(state, policies):
        with Session(get_engine()) as session:
            row = repo.get_server(session, server["id"])
            row.enabled, row.tool_policies = True, policies
            repo.upsert_runtime(session, server["id"], state=state, tools=[{"name": "a"}])
            session.commit()
            described = controllers.with_tools(session, controllers.registry_view(session))
        return next(v["tools"] for k, v in described.items() if k.startswith("group:lab:"))

    assert group("idle", None) == group("running", None)
    # The live bridge checks tool policies per request, so the group can't list these while idle.
    policies = [{"id": "org.example/policy"}]
    assert group("idle", policies) not in ("", group("running", policies))


def test_group_fingerprint_follows_member_state_with_cached_tools(follower):
    client, server = follower
    client.put("/api/groups/lab", json={"members": [server["id"]]}).raise_for_status()

    def group(state, tools=({"name": "a"},)):
        with Session(get_engine()) as session:
            repo.get_server(session, server["id"]).enabled = True
            repo.upsert_runtime(session, server["id"], state=state, tools=list(tools))
            session.commit()
            described = controllers.with_tools(session, controllers.registry_view(session))
        return next(v["tools"] for k, v in described.items() if k.startswith("group:lab:"))

    listed = group("running")
    assert listed and group("idle") == listed
    # The hub mounts neither, and a failed activation keeps its tool cache.
    gone = group("failed")
    assert gone and gone != listed and group("unhealthy") == gone == group("failed", ())
    # Still settling, so the group's list isn't known.
    assert group("starting") == group("stopped") == ""


def test_group_fingerprint_covers_only_the_members_it_serves(follower):
    client, server = follower
    other = create_server(client, name="other", auth="none")
    client.patch("/api/servers/" + server["id"], json={"auth_provider": "none"}).raise_for_status()
    client.put("/api/groups/lab", json={"members": [server["id"], other["id"]]}).raise_for_status()
    client.patch("/api/settings", json={"default_auth_provider": "none"}).raise_for_status()

    def group():
        with Session(get_engine()) as session:
            for sid in (server["id"], other["id"]):
                repo.get_server(session, sid).enabled = True
                repo.upsert_runtime(session, sid, state="running", tools=[{"name": "a"}])
            session.commit()
            described = controllers.with_tools(session, controllers.registry_view(session))
        return next(v["tools"] for k, v in described.items() if k.startswith("group:lab:"))

    both = group()
    client.patch("/api/servers/" + other["id"], json={"auth_provider": "bearer"}).raise_for_status()
    assert group() not in ("", both)
    client.patch("/api/servers/" + other["id"], json={"auth_provider": "none"}).raise_for_status()
    assert group() == both
