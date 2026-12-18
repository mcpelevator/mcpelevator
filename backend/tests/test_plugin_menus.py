"""Controller packages can add host-rendered menu entries; nothing else can."""

import json

import pytest
from app.plugins.blueprints import Package
from pydantic import ValidationError
from test_controller_contract import FORM, PACKAGE

WORKER = {"runtime": "python", "source": "pass"}
NAV = {"point": "ui.menu@1", "id": "nav", "menu": "navigation", "label": "Inventory", "open": "status"}
SYNC = {"point": "ui.menu@1", "id": "sync", "menu": "palette", "label": "Resynchronize inventory", "run": "sync"}


def package(*contributes):
    return {**PACKAGE, "worker": WORKER, "contributes": list(contributes)}


def test_controller_package_accepts_menu_entries():
    assert len(Package.model_validate(package(FORM, NAV, SYNC)).contributes) == 3


def test_menu_ids_stay_out_of_namespace_wide_contribution_ids():
    from app.plugins.blueprints import Installed
    pkg = Package.model_validate(package(FORM, {**NAV, "id": FORM["id"]}, SYNC))
    ids = Installed(package=pkg, digest="0" * 64).contribution_ids
    assert ids == [f"{pkg.id}/{FORM['id']}"]


@pytest.mark.parametrize("contributes", [
    [NAV],  # no controller
    [NAV, FORM],  # controller must come first
    [FORM, NAV, NAV],  # duplicate id
    [FORM, {**NAV, "run": "sync"}],  # two actions
    [FORM, {**NAV, "open": None}],  # no action
    [FORM, {**NAV, "open": None, "href": "http://dash.example.test"}],  # not https
    [FORM, {**NAV, "open": None, "href": "javascript:alert(1)"}],
    [FORM, {**NAV, "open": None, "run": "sync"}],  # run outside the palette
    [FORM, {**NAV, "menu": "server.actions", "open": None, "run": "preview"}],
    [FORM, {**NAV, "menu": "sidebar"}],
])
def test_invalid_menu_entries_fail_closed(contributes):
    with pytest.raises(ValidationError):
        Package.model_validate(package(*contributes))


def test_menus_list_only_enabled_controllers_with_status(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.main import create_app
    from app.plugins import controllers
    from conftest import LOOPBACK
    from fastapi.testclient import TestClient

    monkeypatch.setattr("app.db._engine", None)
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    root = tmp_path / "plugins" / "org.example"
    root.mkdir(parents=True)
    link = {**NAV, "id": "docs", "menu": "server.actions", "label": "Provider docs", "open": None,
            "href": "https://docs.example.test/mcp"}
    (root / "inventory.json").write_text(json.dumps(package(FORM, NAV, SYNC, link)))
    with TestClient(create_app(), headers=LOOPBACK) as client:
        api = "/api/settings/plugins"
        assert client.get(api + "/menus").raise_for_status().json() == []
        item, = client.get(api).raise_for_status().json()
        client.put(api + "/org.example/inventory/approval",
                   json={k: item[k] for k in ("digest", "grants")}).raise_for_status()
        monkeypatch.setattr(controllers, "read", lambda *_: {"status": "review"})
        menus = client.get(api + "/menus").raise_for_status().json()
    assert [(m["menu"], m["id"]) for m in menus] == [
        ("navigation", "nav"), ("palette", "sync"), ("server.actions", "docs")]
    assert menus[0] == {"plugin": "org.example/inventory", "title": "Inventory manager", "status": "review",
                        "id": "nav", "menu": "navigation", "label": "Inventory", "order": 0, "open": "status"}
    assert menus[2]["href"] == "https://docs.example.test/mcp"
