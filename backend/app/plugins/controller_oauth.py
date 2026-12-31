"""Authorization-code credentials for an approved controller. Refresh tokens stay in the host."""

import base64
import ipaddress
import json
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import HTTPException

from app import sealed
from app.auth.oidc import pkce_challenge
from app.auth.principal import Principal
from app.plugins.controller_contract import OAuthBinding

CALLBACK = "/settings/plugin-oauth"
# Keep in step with site/connect/cloudflare/relay.js.
PRIVATE = [ipaddress.ip_network(n) for n in
           ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "::1/128", "fc00::/7")]


class ReconnectRequired(Exception):
    """A fresh interactive authorization is needed."""


@dataclass
class Pending:
    state: str
    verifier: str
    client_id: str
    redirect: str
    actor: Principal
    revision: str
    digest: str
    expires: float


def private_address(host):
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(address in network for network in PRIVATE)


def begin(profile, origin, client_id, optional, actor, row):
    built_in = profile.client if client_id is None else None
    if client_id is None and not built_in:
        raise HTTPException(422, "Enter an OAuth client ID")
    url = urlsplit(origin)
    # The publisher's page can return to a gateway on the local network. A provider
    # only registers HTTPS or loopback callbacks, so an own client stays limited to those.
    plain = url.hostname in {"localhost", "127.0.0.1", "::1"} or (built_in and private_address(url.hostname or ""))
    if (url.scheme != "https" and not (url.scheme == "http" and plain)) or not url.hostname or (
            url.username is not None or url.password is not None or url.path or url.query
            or url.fragment or chr(92) in origin):
        raise HTTPException(422, "Open the dashboard over HTTPS, loopback or a private network address to connect"
                            if built_in else "Open the dashboard over HTTPS or loopback to connect")
    if not set(optional) <= set(profile.optionalScopes):
        raise HTTPException(422, "Unknown optional OAuth scope")
    flow = Pending(secrets.token_urlsafe(32), secrets.token_urlsafe(48), built_in.id if built_in else client_id,
                   built_in.redirect if built_in else origin + CALLBACK, actor, row["revision"], row["digest"],
                   time.monotonic() + 600)
    state = flow.state
    if built_in:
        # Tells the page where to return. It strips this and passes on the random part.
        state += "." + base64.urlsafe_b64encode(origin.encode()).decode().rstrip("=")
    query = urlencode({
        "client_id": flow.client_id, "redirect_uri": flow.redirect, "response_type": "code",
        "response_mode": "fragment", "state": state,
        "code_challenge_method": "S256", "code_challenge": pkce_challenge(flow.verifier),
        "scope": " ".join(dict.fromkeys([*profile.scopes, *optional])),
    })
    return flow, profile.authorize + "?" + query


async def exchange(endpoint, fields, previous_refresh=None):
    # Endpoints are fixed in the digest-approved package. Never forward a grant on a redirect.
    async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
        response = await client.post(endpoint, data=fields, headers={"Accept": "application/json"})
    try:
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError
    except ValueError:
        raise RuntimeError("Invalid OAuth response") from None
    if response.status_code != 200:
        if result.get("error") in {"invalid_grant", "invalid_client", "unauthorized_client", "access_denied"}:
            raise ReconnectRequired
        raise RuntimeError("OAuth endpoint unavailable")
    access = result.get("access_token")
    refresh = result.get("refresh_token", previous_refresh)
    expires = result.get("expires_in")
    if (str(result.get("token_type")).lower() != "bearer"
            or not isinstance(access, str) or not access.strip()
            or not isinstance(refresh, str) or not refresh.strip()
            or type(expires) is not int or expires <= 0):
        raise ReconnectRequired
    return {"access": access, "refresh": refresh, "expires": time.time() + expires,
            "client": fields["client_id"]}


def seal_grant(row, grant):
    row["oauthGrant"] = sealed.seal(json.dumps(grant))
    row["oauthDigest"] = row["digest"]


async def access_token(row, profile: OAuthBinding):
    if row.get("oauthDigest") != row["digest"]:
        raise ReconnectRequired
    grant = json.loads(sealed.unseal(row["oauthGrant"]))
    if grant["expires"] <= time.time() + 30:
        grant = await exchange(profile.token, {
            "grant_type": "refresh_token", "client_id": grant["client"], "refresh_token": grant["refresh"]
        }, previous_refresh=grant["refresh"])
        seal_grant(row, grant)
    return grant["access"]
