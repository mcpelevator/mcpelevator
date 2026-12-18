"""A review that removes provider sign-in from a public path needs an explicit acknowledgement."""

import json

import pytest
from app.plugins.controller_contract import Outcome
from pydantic import ValidationError
from test_controller_contract import FORM, PACKAGE

CONTROL = "/api/settings/plugins/org.example/inventory/controller"
REVIEW = "e" * 64


def setup(tmp_path, monkeypatch, form):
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
    server = create_server(client, name="images")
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
