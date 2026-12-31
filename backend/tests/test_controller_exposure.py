"""A review that removes provider sign-in from a public path needs an explicit acknowledgement."""

import json

import pytest
from app.plugins.controller_contract import Outcome
from pydantic import ValidationError
from test_controller_contract import FORM, PACKAGE

CONTROL = "/api/settings/plugins/org.example/inventory/controller"
REVIEW = "e" * 64


def install(tmp_path, monkeypatch, form):
    from app.config import get_settings
    from app.main import create_app
    from conftest import LOOPBACK, create_server
    from fastapi.testclient import TestClient

    monkeypatch.setattr("app.db._engine", None)
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    root = tmp_path / "plugins" / "org.example"
    root.mkdir(parents=True)
    (root / "inventory.json").write_text(json.dumps({
        **PACKAGE, "contributes": [form], "worker": {"runtime": "python", "source": "pass"},
    }))
    client = TestClient(create_app(), headers=LOOPBACK)
    client.__enter__()
    api = "/api/settings/plugins"
    item, = client.get(api).raise_for_status().json()
    client.put(api + "/org.example/inventory/approval",
               json={k: item[k] for k in ("digest", "grants")}).raise_for_status()
    return client, create_server(client, name="images")


def setup(tmp_path, monkeypatch, form):
    client, server = install(tmp_path, monkeypatch, form)
    client.put(CONTROL, json={"hostname": "inventory.example", "config": {},
                              "targets": {server["id"]: "token"}}).raise_for_status()
    return client, server


@pytest.fixture
def exposure(tmp_path, monkeypatch):
    from app.plugins import controllers

    client, server = setup(tmp_path, monkeypatch, {**FORM, "exposureReviewVersion": 1})
    approvals = []

    async def worker(_, params, **__):
        approvals.append(params["approval"])
        if params["approval"] == REVIEW:
            return Outcome(status="ready", message="Exempted", state=params["state"])
        return Outcome(status="review", message="Exempt the native path from sign-in", review=REVIEW,
                       exposure=[f"/s/{server['slug']}/mcp"], state=params["state"])

    monkeypatch.setattr(controllers, "dispatch", worker)
    yield client, server, approvals
    client.__exit__(None, None, None)


def test_exposure_review_requires_acknowledgement(exposure):
    client, server, approvals = exposure
    panel = client.post(CONTROL + "/sync", json={}).raise_for_status().json()
    assert panel["status"] == "review" and panel["exposure"] == [f"/s/{server['slug']}/mcp"]

    refused = client.post(CONTROL + "/approve", json={"approval": REVIEW})
    assert refused.status_code == 409 and "sign-in" in refused.json()["detail"]
    assert REVIEW not in approvals

    done = client.post(CONTROL + "/approve", json={"approval": REVIEW, "acknowledge": True})
    assert done.raise_for_status().json()["status"] == "ready"
    assert approvals[-1] == REVIEW and done.json()["exposure"] == []


@pytest.mark.parametrize("declared, path", [(False, None), (True, "/s/someone-else/mcp")])
def test_undeclared_or_unselected_exposure_fails_closed(tmp_path, monkeypatch, declared, path):
    from app.plugins import controllers

    form = {**FORM, "exposureReviewVersion": 1} if declared else FORM
    client, server = setup(tmp_path, monkeypatch, form)

    async def worker(_, params, **__):
        return Outcome(status="review", message="Exempt", review=REVIEW,
                       exposure=[path or f"/s/{server['slug']}/mcp"], state=params["state"])

    monkeypatch.setattr(controllers, "dispatch", worker)
    with client:
        panel = client.post(CONTROL + "/sync", json={}).raise_for_status().json()
    assert panel["status"] == "retry" and not panel.get("review") and not panel["exposure"]


def test_exposure_is_only_part_of_a_review():
    with pytest.raises(ValidationError):
        Outcome(status="ready", message="Ready", exposure=["/s/images/mcp"])
    with pytest.raises(ValidationError):
        Outcome(status="review", message="Unreviewable", exposure=["/s/images/mcp"])


@pytest.mark.parametrize("own_address", ["public URL", "request host"])
def test_the_gateways_own_address_cannot_be_reserved(tmp_path, monkeypatch, own_address):
    from app.plugins import controller_routes

    client, server = install(tmp_path, monkeypatch, FORM)
    try:
        if own_address == "public URL":
            monkeypatch.setattr(controller_routes, "public_base_url", lambda session: "https://mcp.example.com/base")
            assert client.get(CONTROL).json()["gatewayHost"] == "mcp.example.com"
        else:
            # The real Host guard only lets a configured or allowed name this far.
            real = controller_routes.host_only
            monkeypatch.setattr(controller_routes, "host_only",
                                lambda value: "mcp.example.com" if value == "127.0.0.1" else real(value))

        def reserve(hostname):
            return client.put(CONTROL, json={
                "hostname": hostname, "config": {}, "targets": {server["id"]: "token"}})

        refused = reserve("mcp.example.com")
        assert refused.status_code == 409 and "dashboard" in refused.json()["detail"]
        assert reserve("mcp-gw.example.com").status_code == 200
    finally:
        client.__exit__(None, None, None)


TEARDOWN = {**FORM, "teardownVersion": 1}
ROW = "controller.installation:org.example/inventory"


def saved_row():
    from app.db import get_engine, repo
    from sqlmodel import Session

    with Session(get_engine()) as session:
        return repo.setting_get(session, ROW, {})


def test_disconnect_reviews_then_cleans_up_and_lets_the_package_be_uninstalled(tmp_path, monkeypatch):
    from app.plugins import controllers

    client, server = setup(tmp_path, monkeypatch, TEARDOWN)
    calls = []

    async def worker(_, params, **__):
        calls.append((params["action"], params["approval"]))
        if params["action"] != "teardown":
            return Outcome(status="ready", message="Published", state={"made": 1}, endpoints=[
                {"path": f"/s/{server['slug']}/mcp", "target": server["id"], "auth": "bearer"}])
        if params["approval"] == REVIEW or params["state"].get("agreed"):
            left = params["state"].get("agreed", 2) - 1
            return Outcome(status="progress" if left else "ready", message="Removing", state={"agreed": left})
        return Outcome(status="review", message="Delete 2 things", review=REVIEW, state=params["state"])

    monkeypatch.setattr(controllers, "dispatch", worker)
    mounted = "/api/settings/plugins/org.example/inventory/mounted"
    package = tmp_path / "plugins" / "org.example" / "inventory.json"
    with client:
        client.post(CONTROL + "/sync", json={}).raise_for_status()
        assert saved_row()["routes"]
        digest = client.get("/api/settings/plugins").json()[0]["digest"]
        assert client.get("/api/settings/plugins").json()[0]["saved"]
        refused = client.delete(mounted, params={"digest": digest})
        assert refused.status_code == 409 and package.exists()

        panel = client.post(CONTROL + "/teardown", json={}).raise_for_status().json()
        assert panel["teardown"] and panel["status"] == "review" and not saved_row()["routes"]
        # A resync can't publish again while it's being disconnected.
        client.post(CONTROL + "/sync", json={}).raise_for_status()
        assert calls[-1][0] == "teardown"
        assert client.post(CONTROL + "/resume", json={}).json()["status"] == "ready"
        assert saved_row()["routes"]

        client.post(CONTROL + "/teardown", json={}).raise_for_status()
        client.post(CONTROL + "/approve", json={"approval": REVIEW}).raise_for_status()
        if saved_row():  # The background loop may already have run the last pass.
            client.post(CONTROL + "/sync", json={})
        assert saved_row() == {} and "revision" not in client.get(CONTROL).json()

        assert client.delete(mounted, params={"digest": "0" * 64}).status_code == 404
        client.delete(mounted, params={"digest": digest}).raise_for_status()
        assert not package.exists() and client.get("/api/settings/plugins").json() == []


def test_disconnect_without_cleanup_and_older_plugins(tmp_path, monkeypatch):
    client, _ = setup(tmp_path, monkeypatch, FORM)
    with client:
        refused = client.post(CONTROL + "/teardown", json={})
        assert refused.status_code == 409 and "without cleanup" in refused.json()["detail"]
        client.delete(CONTROL).raise_for_status()
        assert saved_row() == {}
        # The hostname stays closed to everything else.
        assert client.app.state.controllers.hosts == {"inventory.example": "org.example/inventory"}


def test_a_failed_file_removal_keeps_the_package_approved(tmp_path, monkeypatch):
    from pathlib import Path

    client, _ = install(tmp_path, monkeypatch, FORM)

    def read_only(self, *args, **kwargs):
        raise OSError(30, "Read-only file system")

    with client:
        row, = client.get("/api/settings/plugins").json()
        with monkeypatch.context() as patch:
            # Someone demoted while the request waited can't delete the file.
            patch.setattr("app.plugins.managed.admin_now", lambda *_: False)
            demoted = client.delete("/api/settings/plugins/org.example/inventory/mounted",
                                    params={"digest": row["digest"]})
            assert demoted.status_code == 403
            assert (tmp_path / "plugins" / "org.example" / "inventory.json").exists()
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", read_only)
            refused = client.delete("/api/settings/plugins/org.example/inventory/mounted",
                                    params={"digest": row["digest"]})
        assert refused.status_code == 409 and "plugin folder" in refused.json()["detail"]
        assert client.get("/api/settings/plugins").json()[0]["enabled"]
