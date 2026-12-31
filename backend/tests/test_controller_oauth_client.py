"""A package can ship its publisher's OAuth client, so connecting needs no registration."""

import base64
from urllib.parse import parse_qs, urlsplit

import pytest
from app.plugins import controller_oauth
from app.plugins.controller_contract import OAuthBinding
from fastapi import HTTPException
from pydantic import ValidationError

RELAY = "https://publisher.example/connect/"
PROFILE = {"version": 1, "binding": "token", "label": "Connect inventory", "issuer": "https://id.example",
           "authorize": "https://id.example/authorize", "token": "https://id.example/token",
           "scopes": ["inventory.read"], "optionalScopes": ["inventory.write"],
           "client": {"id": "publisher-client", "redirect": RELAY}}
ROW = {"revision": "r", "digest": "d"}


def begin(origin, client_id=None, profile=PROFILE):
    flow, url = controller_oauth.begin(OAuthBinding(**profile), origin, client_id, [], None, ROW)
    return flow, {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


@pytest.mark.parametrize("origin", ["https://admin.example", "http://127.0.0.1:8080", "http://192.168.1.5:9090",
                                    "http://[fd00::5]:9090"])
def test_built_in_client_returns_through_the_publishers_page(origin):
    flow, query = begin(origin)
    assert query["client_id"] == flow.client_id == "publisher-client"
    assert query["redirect_uri"] == flow.redirect == RELAY
    nonce, _, target = query["state"].partition(".")
    assert nonce == flow.state
    assert base64.urlsafe_b64decode(target + "=" * (-len(target) % 4)).decode() == origin
    # The page never sees what redeems the code.
    assert flow.verifier not in str(query)


def test_own_client_keeps_the_direct_callback():
    flow, query = begin("https://admin.example", "own-client")
    assert query["client_id"] == "own-client" and query["state"] == flow.state
    assert query["redirect_uri"] == "https://admin.example/settings/plugin-oauth"


@pytest.mark.parametrize("origin, client_id", [
    ("http://admin.example", None), ("http://8.8.8.8", None), ("https://user@admin.example", None),
    ("https://admin.example/path", None), ("http://192.168.1.5:9090", "own-client"),
])
def test_unsafe_origins_are_refused(origin, client_id):
    with pytest.raises(HTTPException):
        begin(origin, client_id)


def test_client_id_is_required_without_a_built_in_client():
    with pytest.raises(HTTPException):
        begin("https://admin.example", profile={k: v for k, v in PROFILE.items() if k != "client"})


@pytest.mark.parametrize("client", [
    {"id": "publisher-client", "redirect": "http://publisher.example/connect/"},
    {"id": "publisher-client", "redirect": RELAY + "?next=1"},
    {"id": "bad client", "redirect": RELAY},
])
def test_built_in_client_is_fixed(client):
    with pytest.raises(ValidationError):
        OAuthBinding(**{**PROFILE, "client": client})
