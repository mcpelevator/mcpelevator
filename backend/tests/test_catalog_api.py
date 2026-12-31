"""Catalog API tests — browse/detail endpoints with a stubbed upstream directory.

The real client functions (and thus the full mapping + normalization path) run; only
``_get_json`` — the single outbound HTTP call — is stubbed, keyed by URL.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from conftest import LOOPBACK

from app.catalog import base, official, registry
from app.config import get_settings
from app.main import app


# A registry list page (wrapped entries) and a detail document.
_OFFICIAL_LIST = {
    "servers": [
        {
            "server": {
                "name": "io.example/memory",
                "title": "Memory",
                "description": "remember things",
                "version": "1.0.0",
                "packages": [
                    {"registryType": "npm", "identifier": "@me/memory", "version": "1.0.0",
                     "transport": {"type": "stdio"}}
                ],
            },
            "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}},
        }
    ],
    "metadata": {"nextCursor": "io.example/memory:1.0.0", "count": 1},
}
_OFFICIAL_DETAIL = {
    "server": {
        "name": "io.example/memory",
        "title": "Memory",
        "version": "1.0.0",
        "packages": [
            {"registryType": "npm", "identifier": "@me/memory", "version": "1.0.0",
             "transport": {"type": "stdio"}}
        ],
    },
    "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}},
}
_GLAMA_LIST = {
    "pageInfo": {"endCursor": "cur2", "hasNextPage": True, "hasPreviousPage": False},
    "servers": [{"id": "abc", "namespace": "acme", "slug": "cool", "name": "cool",
                 "description": "d",
                 "repository": {"url": "https://github.com/x/cool"},
                 "url": "https://glama.ai/mcp/servers/abc",
                 "environmentVariablesJsonSchema": {"properties": {}, "required": []}}],
}
_GLAMA_DETAIL = {"id": "abc", "namespace": "acme", "slug": "cool", "name": "cool",
                 "description": "d", "repository": {"url": "https://github.com/x/cool"},
                 "url": "https://glama.ai/mcp/servers/abc",
                 "environmentVariablesJsonSchema": {"properties": {}, "required": []}}


@pytest.fixture(autouse=True)
def _clear_cache(monkeypatch):
    """
    Clear cached catalog source data (and the local mirror) before and after each
    test, and give Glama an API key so its calls go through.
    """
    monkeypatch.setattr(get_settings(), "glama_api_key", "test-key")

    def clear():
        for src in registry.SOURCES.values():
            cache = getattr(src, "_cache", None)
            if cache is not None:
                cache._store.clear()
        for suffix in ("", "-wal", "-shm"):
            (get_settings().data_dir / f"catalog-mirror.db{suffix}").unlink(missing_ok=True)

    clear()
    yield
    clear()


def _stub(monkeypatch, routes: dict):
    """
    Stub upstream catalog responses by matching URL substrings.

    Parameters:
    	routes (dict): A mapping of URL substrings to JSON payloads.

    Returns:
    	list: Captured (url, params) tuples for every outbound call, so tests can
    	assert the forwarded search/cursor/limit values.
    """
    calls: list[tuple[str, dict]] = []

    async def fake_get_json(http, url, params, headers=None):
        calls.append((url, params))
        for needle, payload in routes.items():
            if needle in url:
                return payload
        raise AssertionError(f"unexpected upstream URL: {url}")

    # Sources call base.get_json via the module attribute, so patching it here is enough.
    monkeypatch.setattr(base, "get_json", fake_get_json)
    return calls


def test_official_list_item_surfaces_remote_type_and_installable():
    from app.catalog import official

    item = official._list_item(
        {
            "server": {
                "name": "io.x/remote",
                "title": "Remote",
                "remotes": [{"type": "streamable-http", "url": "https://up/mcp"}],
            },
            "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}},
        }
    )
    # The proxy can run a remote upstream, so it's installable and carries a "remote" type
    # for the browse facet.
    assert item["installable"] is True
    assert "remote" in item["registry_types"]


def test_official_list_item_unsupported_remote_is_not_installable():
    from app.catalog import official

    item = official._list_item(
        {
            "server": {
                "name": "io.x/ws",
                "remotes": [{"type": "websocket", "url": "wss://up/ws"}],
            },
            "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}},
        }
    )
    # The remote runner can't proxy websocket — don't surface it as installable/remote.
    assert item["installable"] is False
    assert "remote" not in item["registry_types"]


def test_official_list_item_non_string_remote_type_does_not_crash():
    from app.catalog import official

    # A malformed registry record (non-string `type`) must be treated as unsupported,
    # not raise and break the whole catalog page.
    item = official._list_item(
        {
            "server": {"name": "io.x/bad", "remotes": [{"type": 5, "url": "https://up/mcp"}]},
            "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}},
        }
    )
    assert item["installable"] is False
    assert "remote" not in item["registry_types"]


def test_official_list_item_deleted_remote_is_not_installable():
    from app.catalog import official

    item = official._list_item(
        {
            "server": {
                "name": "io.x/bad",
                "remotes": [{"type": "sse", "url": "https://up/sse"}],
            },
            "_meta": {"io.modelcontextprotocol.registry/official": {"status": "deleted"}},
        }
    )
    assert item["installable"] is False


def test_sources_lists_official_and_glama():
    with TestClient(app) as c:
        r = c.get("/api/catalog/sources", headers=LOOPBACK)
        assert r.status_code == 200, r.text
        by_id = {s["id"]: s for s in r.json()}
        assert by_id["official"]["install_support"] == "auto"
        assert by_id["glama"]["install_support"] == "manual"


def test_official_list_passthrough_and_cursor(monkeypatch):
    calls = _stub(monkeypatch, {"registry.modelcontextprotocol.io/v0.1/servers": _OFFICIAL_LIST})
    with TestClient(app) as c:
        r = c.get(
            "/api/catalog/servers",
            params={"search": "memory", "cursor": "io.example/a:1.0.0", "limit": 25},
            headers=LOOPBACK,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["source"] == "official"
        assert body["next_cursor"] == "io.example/memory:1.0.0"
        assert body["servers"][0]["installable"] is True
        assert body["servers"][0]["registry_types"] == ["npm"]
        # The query/cursor/limit must be forwarded to the upstream (pagination contract).
        _, params = calls[0]
        assert params["search"] == "memory"
        assert params["cursor"] == "io.example/a:1.0.0"
        assert params["limit"] == 25


_OFFICIAL_LIST_MULTIVERSION = {
    "servers": [
        {"server": {"name": "io.x/srv", "title": "Srv", "version": "1.0.0", "packages": []},
         "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active", "isLatest": False}}},
        {"server": {"name": "io.x/srv", "title": "Srv", "version": "1.0.1", "packages": []},
         "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active", "isLatest": True}}},
    ],
    "metadata": {"nextCursor": None},
}


def test_official_list_dedupes_to_latest_version(monkeypatch):
    calls = _stub(monkeypatch, {"registry.modelcontextprotocol.io/v0.1/servers": _OFFICIAL_LIST_MULTIVERSION})
    with TestClient(app) as c:
        body = c.get("/api/catalog/servers", headers=LOOPBACK).json()
        # Upstream is asked for latest-only; dedupe still collapses any residual dups.
        assert calls[0][1].get("version") == "latest"
        assert len(body["servers"]) == 1
        assert body["servers"][0]["version"] == "1.0.1"


def test_official_detail_resolves_drafts(monkeypatch):
    _stub(monkeypatch, {"/versions/": _OFFICIAL_DETAIL})
    with TestClient(app) as c:
        r = c.get("/api/catalog/server", params={"id": "io.example/memory"}, headers=LOOPBACK)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["manual_install"] is False
        draft = body["drafts"][0]
        assert draft["runner"] == "npx"
        assert draft["args"] == ["-y", "@me/memory@1.0.0"]


@pytest.mark.parametrize("remote_only", [False, True])
@pytest.mark.parametrize("latest_deprecated", [False, True])
def test_official_install_review_warns_for_exact_deprecated_version(monkeypatch, remote_only, latest_deprecated):
    name = "io.example/status-fixture"
    versions = {}
    for version in ("1.10.0", "1.2.0", "2.0.0"):
        deprecated = version == ("2.0.0" if latest_deprecated else "1.10.0")
        entry = _reg(name, version=version, status="deprecated" if deprecated else "active")
        entry["_meta"]["io.modelcontextprotocol.registry/official"]["isLatest"] = version == "2.0.0"
        if remote_only:
            entry["server"]["remotes"] = [{"type": "streamable-http", "url": f"https://example.invalid/{version}"}]
        else:
            entry["server"]["packages"] = [{"registryType": "npm", "identifier": "inert-fixture",
                                             "version": version, "transport": {"type": "stdio"}}]
        versions[version] = entry

    calls = _stub(monkeypatch, {**{f"/versions/{v}": e for v, e in versions.items()},
                                "/versions/latest": versions["2.0.0"],
                                "/versions": {"servers": list(versions.values())}})
    with TestClient(app) as c:
        history = c.get("/api/catalog/server/versions", params={"id": name}, headers=LOOPBACK)
        assert history.json()["versions"] == ["2.0.0", "1.10.0", "1.2.0"]
        for requested in ("latest", "1.10.0", "1.2.0", "2.0.0"):
            expected = "2.0.0" if requested == "latest" else requested
            res = c.get("/api/catalog/server", params={"id": name, "version": requested}, headers=LOOPBACK)
            assert res.status_code == 200, res.text
            assert calls[-1][0].endswith(f"/versions/{requested}")
            detail = res.json()
            status = versions[expected]["_meta"]["io.modelcontextprotocol.registry/official"]["status"]
            assert detail["server"]["version"] == expected
            assert detail["server"]["status"] == status
            if status == "deprecated":
                assert any("deprecated" in note.lower() and expected in note for note in detail["notes"])
            else:
                assert not any("deprecated" in note.lower() for note in detail["notes"])
            # Deprecated is advisory, unlike deleted. Do not fall back to an older
            # version or discard a supported launch spec for the chosen version.
            if remote_only:
                assert detail["remotes"][0]["url"] == f"https://example.invalid/{expected}"
            else:
                assert detail["drafts"][0]["installable"]
                assert detail["drafts"][0]["args"] == ["-y", f"inert-fixture@{expected}"]


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (" Superseded by 2.0.0. ", "Registry status message: Superseded by 2.0.0."),
        ("Deprecated by registry moderation.", "Registry status message: Deprecated by registry moderation."),
        (None, "Review the version history"),
        ("  ", "Review the version history"),
        ({"text": "malformed"}, "Review the version history"),
    ],
)
def test_official_deprecated_note_carries_the_registry_reason(message, expected):
    entry = _reg("io.example/moved", version="1.0.0", status="deprecated")
    entry["_meta"]["io.modelcontextprotocol.registry/official"]["statusMessage"] = message
    (note,) = official.to_detail(entry)["notes"]
    assert note.startswith("Version 1.0.0 is deprecated in the registry. ")
    assert expected in note
    assert "The publisher says:" not in note


_OCI_DETAIL = {
    "server": {
        "name": "io.example/gh",
        "title": "GH",
        "version": "1.0.0",
        "packages": [
            {"registryType": "oci", "identifier": "ghcr.io/x/y", "version": "1.0.0",
             "transport": {"type": "stdio"}}
        ],
    },
    "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}},
}


def test_official_detail_oci_gated_off_by_default(monkeypatch):
    # OCI maps to the docker runner, but the runner is opt-in + root-equivalent: with the
    # setting off (default), the draft is surfaced non-installable with a Settings pointer.
    _stub(monkeypatch, {"/versions/": _OCI_DETAIL})
    with TestClient(app) as c:
        body = c.get("/api/catalog/server", params={"id": "io.example/gh"}, headers=LOOPBACK).json()
        draft = body["drafts"][0]
        assert draft["runner"] == "docker"
        assert draft["command"] == "ghcr.io/x/y:1.0.0"
        assert draft["installable"] is False
        assert "Settings" in (draft["reason"] or "")


def test_official_detail_oci_installable_when_docker_enabled(monkeypatch):
    _stub(monkeypatch, {"/versions/": _OCI_DETAIL})
    with TestClient(app) as c:
        assert c.patch("/api/settings", json={"docker_runner": True}, headers=LOOPBACK).status_code == 200
        try:
            body = c.get("/api/catalog/server", params={"id": "io.example/gh"}, headers=LOOPBACK).json()
            draft = body["drafts"][0]
            assert draft["runner"] == "docker"
            assert draft["installable"] is True
        finally:
            c.patch("/api/settings", json={"docker_runner": False}, headers=LOOPBACK)


_OFFICIAL_VERSIONS = {
    "servers": [
        {"server": {"name": "io.x/srv", "version": "1.0.1"},
         "_meta": {"io.modelcontextprotocol.registry/official": {"isLatest": True}}},
        {"server": {"name": "io.x/srv", "version": "1.0.0"},
         "_meta": {"io.modelcontextprotocol.registry/official": {"isLatest": False}}},
    ]
}


def test_official_versions_endpoint_latest_first(monkeypatch):
    _stub(monkeypatch, {"/versions": _OFFICIAL_VERSIONS})
    with TestClient(app) as c:
        r = c.get("/api/catalog/server/versions", params={"id": "io.x/srv"}, headers=LOOPBACK)
        assert r.status_code == 200, r.text
        assert r.json()["versions"] == ["1.0.1", "1.0.0"]


def test_official_versions_malformed_payload_is_503(monkeypatch):
    _stub(monkeypatch, {"/versions": {"unexpected": "shape"}})
    with TestClient(app) as c:
        r = c.get("/api/catalog/server/versions", params={"id": "io.x/srv"}, headers=LOOPBACK)
        assert r.status_code == 503, r.text


def test_glama_versions_endpoint_is_empty():
    # Glama has no version concept; the endpoint returns [] without hitting upstream.
    with TestClient(app) as c:
        r = c.get("/api/catalog/server/versions", params={"source": "glama", "id": "a/b"}, headers=LOOPBACK)
        assert r.status_code == 200, r.text
        assert r.json()["versions"] == []


def test_official_malformed_transport_and_repository_do_not_crash(monkeypatch):
    malformed = {
        "servers": [
            {
                "server": {
                    "name": "io.example/bad",
                    "version": "1.0.0",
                    "repository": "not-an-object",
                    "packages": [
                        {
                            "registryType": "npm",
                            "identifier": "@me/bad",
                            "version": "1.0.0",
                            "transport": "not-an-object",
                        }
                    ],
                },
                "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}},
            }
        ],
        "metadata": "not-an-object",
    }
    _stub(monkeypatch, {"registry.modelcontextprotocol.io/v0.1/servers": malformed})

    with TestClient(app) as c:
        r = c.get("/api/catalog/servers", headers=LOOPBACK)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["next_cursor"] is None
        assert body["servers"][0]["repository_url"] is None
        assert body["servers"][0]["installable"] is True


def test_official_detail_malformed_transport_and_repository_do_not_crash(monkeypatch):
    malformed = {
        "server": {
            "name": "io.example/bad",
            "version": "1.0.0",
            "repository": "not-an-object",
            "packages": [
                {
                    "registryType": "npm",
                    "identifier": "@me/bad",
                    "version": "1.0.0",
                    "transport": "not-an-object",
                }
            ],
        },
        "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}},
    }
    _stub(monkeypatch, {"/versions/": malformed})

    with TestClient(app) as c:
        r = c.get("/api/catalog/server", params={"id": "io.example/bad"}, headers=LOOPBACK)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["server"]["repository_url"] is None
        assert body["drafts"][0]["installable"] is True
        assert body["drafts"][0]["runner"] == "npx"

def test_glama_list_passthrough(monkeypatch):
    calls = _stub(monkeypatch, {"glama.ai/api/mcp/v1/servers": _GLAMA_LIST})
    with TestClient(app) as c:
        r = c.get(
            "/api/catalog/servers",
            params={"source": "glama", "search": "git", "cursor": "cur1"},
            headers=LOOPBACK,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["next_cursor"] == "cur2"
        assert body["servers"][0]["source"] == "glama"
        assert body["servers"][0]["installable"] is False
        # The lookup id is the stable namespace/slug, not the deprecated opaque id.
        assert body["servers"][0]["id"] == "acme/cool"
        # Glama uses its own param names; the source must translate to query/after.
        _, params = calls[0]
        assert params["query"] == "git"
        assert params["after"] == "cur1"


def test_glama_list_surfaces_quality_scores_when_available(monkeypatch):
    example = _GLAMA_LIST["servers"][0]
    servers = [
        {**example, "qualityScore": 4.25},
        {**example, "slug": "low-score", "qualityScore": 0},
        {**example, "slug": "unscored", "isBoosted": True},
    ]
    _stub(monkeypatch, {"/v1/servers": {**_GLAMA_LIST, "servers": servers}})

    with TestClient(app) as c:
        response = c.get("/api/catalog/servers?source=glama", headers=LOOPBACK)
    assert response.status_code == 200, response.text
    assert [row.get("quality_score") for row in response.json()["servers"]] == [4.25, 0, None]


def test_glama_detail_uses_namespace_slug_route(monkeypatch):
    calls = _stub(monkeypatch, {"glama.ai/api/mcp/v1/servers/": _GLAMA_DETAIL})
    with TestClient(app) as c:
        r = c.get(
            "/api/catalog/server",
            params={"source": "glama", "id": "acme/cool"},
            headers=LOOPBACK,
        )
        assert r.status_code == 200, r.text
        assert r.json()["manual_install"] is True
        # The slash stays a path separator on the documented detail route.
        url, _ = calls[0]
        assert url.endswith("/v1/servers/acme/cool")


def test_unknown_source_is_400():
    with TestClient(app) as c:
        r = c.get("/api/catalog/servers", params={"source": "nope"}, headers=LOOPBACK)
        assert r.status_code == 400, r.text


def test_upstream_error_is_503(monkeypatch):
    async def boom(http, url, params):
        raise base.CatalogUpstreamError("connection refused")

    monkeypatch.setattr(base, "get_json", boom)
    with TestClient(app) as c:
        r = c.get("/api/catalog/servers", headers=LOOPBACK)
        assert r.status_code == 503, r.text


def test_detail_404_passthrough(monkeypatch):
    import httpx

    async def not_found(http, url, params):
        request = httpx.Request("GET", url)
        response = httpx.Response(404, request=request)
        raise httpx.HTTPStatusError("404", request=request, response=response)

    monkeypatch.setattr(base, "get_json", not_found)
    with TestClient(app) as c:
        r = c.get("/api/catalog/server", params={"id": "io.example/missing"}, headers=LOOPBACK)
        assert r.status_code == 404, r.text


def test_upstream_timeout_detail_names_the_exception():
    # An httpx timeout stringifies empty; the detail must still say what failed.
    import asyncio

    import httpx

    class _Client:
        async def get(self, url, **kw):
            raise httpx.ConnectTimeout("")

    with pytest.raises(base.CatalogUpstreamError, match="^ConnectTimeout$"):
        asyncio.run(base.get_json(_Client(), "https://x", {}))


# --- stale-on-error, the local mirror, and the Glama key ---------------------------


@pytest.fixture
def mirror_on(monkeypatch):
    """Mirror reads on, for tests that drive ``mirror.sync`` directly (conftest keeps the
    setting off so no TestClient lifespan starts a background sync)."""
    monkeypatch.setattr(get_settings(), "catalog_mirror", True)


def _reg(name, version="1.0.0", status="active", description=""):
    return {
        "server": {"name": name, "title": name, "version": version, "description": description,
                   "packages": []},
        "_meta": {"io.modelcontextprotocol.registry/official": {"status": status, "isLatest": True}},
    }


def test_list_serves_stale_copy_when_upstream_goes_down(monkeypatch):
    _stub(monkeypatch, {"/v0.1/servers": _OFFICIAL_LIST})
    with TestClient(app) as c:
        first = c.get("/api/catalog/servers", headers=LOOPBACK).json()
        src = registry.SOURCES["official"]
        for key, (_, value) in list(src._cache._store.items()):
            src._cache._store[key] = (0.0, value)  # expire every entry

        async def down(http, url, params, headers=None):
            raise base.CatalogUpstreamError("PoolTimeout")

        monkeypatch.setattr(base, "get_json", down)
        r = c.get("/api/catalog/servers", headers=LOOPBACK)
        assert r.status_code == 200, r.text
        assert r.json() == first


async def test_mirror_serves_list_search_paging_and_detail(monkeypatch, mirror_on):
    import httpx

    from app.catalog import mirror

    pages = {
        None: {"servers": [_reg("io.a/alpha", description="weather data"), _reg("io.b/beta")],
               "metadata": {"nextCursor": "c1"}},
        "c1": {"servers": [_reg("io.c/gamma"), _reg("io.d/gone", status="deleted")],
               "metadata": {}},
    }

    async def fake(http, url, params, headers=None):
        return pages[params.get("cursor")]

    monkeypatch.setattr(base, "get_json", fake)
    src = registry.SOURCES["official"]
    async with httpx.AsyncClient() as http:
        assert await src.list_servers(http, search=None, cursor=None, limit=2) is not None
        assert await mirror.sync(src, http) == 4

        async def down(http, url, params, headers=None):
            raise base.CatalogUpstreamError("down")

        monkeypatch.setattr(base, "get_json", down)  # from here on, only the mirror answers
        page1 = await src.list_servers(http, search=None, cursor=None, limit=2)
        assert [s["id"] for s in page1["servers"]] == ["io.a/alpha", "io.b/beta"]
        page2 = await src.list_servers(http, search=None, cursor=page1["next_cursor"], limit=2)
        assert [s["id"] for s in page2["servers"]] == ["io.c/gamma"]  # deleted is never listed
        assert page2["next_cursor"] is None
        hits = await src.list_servers(http, search="WEATHER", cursor=None, limit=10)
        assert [s["id"] for s in hits["servers"]] == ["io.a/alpha"]
        detail = await src.get_detail(http, id="io.c/gamma", version="latest")
        assert detail["server"]["name"] == "io.c/gamma"
        assert await src.list_versions(http, id="io.c/gamma") == ["1.0.0"]


async def test_mirror_incremental_sync_updates_status_and_full_sync_drops_missing(monkeypatch, mirror_on):
    import httpx

    from app.catalog import mirror

    seen: list[dict] = []
    payload = {"servers": [_reg("io.a/alpha"), _reg("io.b/beta")], "metadata": {}}

    async def fake(http, url, params, headers=None):
        seen.append(params)
        return payload

    monkeypatch.setattr(base, "get_json", fake)
    official = registry.SOURCES["official"]
    async with httpx.AsyncClient() as http:
        await mirror.sync(official, http)
        assert seen[-1].get("updated_since") is None  # first pass is full
        payload = {"servers": [_reg("io.b/beta", status="deleted")], "metadata": {}}
        await mirror.sync(official, http)
        assert seen[-1]["updated_since"]  # later passes only ask for changes
        page = await official.list_servers(http, search=None, cursor=None, limit=10)
        assert [s["id"] for s in page["servers"]] == ["io.a/alpha"]
        # The deleted one is still held, so its detail can say why install is blocked.
        assert (await mirror.get("official", "io.b/beta")) is not None

        glama = registry.SOURCES["glama"]
        payload = {"servers": [_GLAMA_DETAIL, {**_GLAMA_DETAIL, "slug": "other"}],
                   "pageInfo": {"hasNextPage": False, "endCursor": None}}
        await mirror.sync(glama, http)
        payload = {"servers": [_GLAMA_DETAIL], "pageInfo": {"hasNextPage": False, "endCursor": None}}
        await mirror.sync(glama, http)  # Glama can't filter by date: a full pass each time
        assert await mirror.get("glama", "acme/other") is None
        assert await mirror.get("glama", "acme/cool") is not None


def test_glama_is_hidden_without_a_key(monkeypatch):
    calls = _stub(monkeypatch, {})
    monkeypatch.setattr(get_settings(), "glama_api_key", "")
    with TestClient(app) as c:
        ids = [s["id"] for s in c.get("/api/catalog/sources", headers=LOOPBACK).json()]
        r = c.get("/api/catalog/servers", params={"source": "glama"}, headers=LOOPBACK)
    assert ids == ["official", "mcptc"]
    assert r.status_code == 400  # same as any unknown source
    assert calls == []
    assert registry.SOURCES["glama"] not in registry.enabled_sources()  # and never synced


def test_sources_carry_attribution():
    with TestClient(app) as c:
        sources = {s["id"]: s for s in c.get("/api/catalog/sources", headers=LOOPBACK).json()}
    assert sources["glama"]["attribution_url"] == "https://glama.ai"
    assert sources["official"]["attribution_url"] is None


def test_glama_sends_the_api_key(monkeypatch):
    sent = []

    async def fake(http, url, params, headers=None):
        sent.append(headers)
        return _GLAMA_LIST

    monkeypatch.setattr(base, "get_json", fake)
    with TestClient(app) as c:
        c.get("/api/catalog/servers", params={"source": "glama"}, headers=LOOPBACK)
    assert sent == [{"Authorization": "Bearer test-key"}]


async def test_turning_the_mirror_off_stops_serving_the_old_copy(monkeypatch, mirror_on):
    import httpx

    from app.catalog import mirror

    calls = _stub(monkeypatch, {"/v0.1/servers": {"servers": [_reg("io.a/alpha")], "metadata": {}}})
    src = registry.SOURCES["official"]
    async with httpx.AsyncClient() as http:
        await mirror.sync(src, http)
        monkeypatch.setattr(get_settings(), "catalog_mirror", False)
        calls.clear()
        await src.list_servers(http, search=None, cursor=None, limit=10)
        assert await mirror.get("official", "io.a/alpha") is None
    assert calls  # went live instead of reading the leftover copy


def _mcptc_entry(*, deleted=False):
    return {
        "server": {
            **_OFFICIAL_DETAIL["server"],
            "name": "tc.mcp/memory",
            "remotes": [{"type": "streamable-http", "url": "https://example.com/mcp"}],
        },
        "_meta": {"tc.mcp/listing": {"slug": "memory", "status": "deleted" if deleted else "active"}},
    }



def test_mcptc_install_review_warns_for_deprecated_version(monkeypatch):
    entry = _mcptc_entry()
    entry["_meta"]["tc.mcp/listing"]["status"] = "deprecated"
    _stub(monkeypatch, {"mcp.tc/v0.1/servers/tc.mcp%2Fmemory/versions/1.0.0": entry})
    with TestClient(app) as client:
        result = client.get("/api/catalog/server", headers=LOOPBACK,
                            params={"source": "mcptc", "id": "tc.mcp/memory", "version": "1.0.0"})
    assert result.status_code == 200, result.text
    detail = result.json()
    assert detail["server"]["status"] == "deprecated"
    assert detail["server"]["version"] == "1.0.0"
    assert any("deprecated" in note.lower() and "1.0.0" in note for note in detail["notes"])
    assert detail["drafts"][0]["installable"]
    assert detail["drafts"][0]["args"] == ["-y", "@me/memory@1.0.0"]
    assert detail["remotes"][0]["url"] == "https://example.com/mcp"


def test_mcptc_filters_versions_and_tombstones(monkeypatch):
    active = _mcptc_entry()
    deleted = _mcptc_entry(deleted=True)
    sent = []

    async def fake(http, url, params, headers=None):
        assert url.startswith("https://mcp.tc/v0.1/servers")
        assert not headers
        sent.append((url, params))
        if "/versions/" in url:
            return deleted if url.endswith("/latest") else active
        if url.endswith("/versions"):
            return {"servers": [active]}
        if params["include_deleted"]:
            return {"servers": [deleted], "metadata": {"nextCursor": "opaque+/="}}
        return {"servers": [active], "metadata": {}}

    monkeypatch.setattr(base, "get_json", fake)
    with TestClient(app) as client:
        sources = client.get("/api/catalog/sources", headers=LOOPBACK).json()
        assert [s["id"] for s in sources if s["registry_filters"]] == ["mcptc"]
        query = {
            "source": "mcptc", "search": "memory tools", "cursor": "prior+/=",
            "limit": 7, "version": "1.0.0", "updated_since": "2026-10-01T00:00:00Z",
            "include_deleted": True,
        }
        result = client.get("/api/catalog/servers", headers=LOOPBACK, params=query)
        assert result.status_code == 200, result.text
        assert result.json()["next_cursor"] == "opaque+/="
        assert result.json()["servers"][0]["status"] == "deleted"
        assert result.json()["servers"][0]["installable"] is False
        assert sent[0][1] == {k: v for k, v in query.items() if k != "source"}

        # Same search and cursor, but different flags: must not reuse the first cache entry.
        result = client.get("/api/catalog/servers", headers=LOOPBACK,
                            params={**query, "include_deleted": False})
        assert result.json()["servers"][0]["status"] == "active"
        assert result.json()["servers"][0]["source"] == "mcptc"

        detail = {"source": "mcptc", "id": "tc.mcp/memory"}
        versions = client.get("/api/catalog/server/versions", headers=LOOPBACK, params=detail)
        assert versions.json() == {"versions": ["1.0.0"]}
        resolved = client.get("/api/catalog/server", headers=LOOPBACK,
                              params={**detail, "version": "1.0.0"}).json()
        assert sent[-1] == ("https://mcp.tc/v0.1/servers/tc.mcp%2Fmemory/versions/1.0.0",
                            {"include_deleted": True})
        assert resolved["source"] == "mcptc"
        assert resolved["remotes"][0]["url"] == "https://example.com/mcp"
        assert "@me/memory@1.0.0" in resolved["drafts"][0]["args"]

        removed = client.get("/api/catalog/server", headers=LOOPBACK, params=detail).json()
        assert removed["server"]["status"] == "deleted"
        assert not removed["remotes"] and not removed["drafts"][0]["installable"]
        assert not removed["drafts"][0]["command"]


@pytest.mark.parametrize("params, status", [
    ({"source": "mcptc", "updated_since": "2026-02-30T00:00:00Z"}, 422),
    ({"source": "mcptc", "updated_since": "2026-12-01T03:21:45"}, 422),
    ({"source": "mcptc", "limit": 101}, 422),
    ({"source": "mcptc", "search": "x" * 501}, 422),
    ({"source": "mcptc", "cursor": "x" * 2001}, 422),
    ({"source": "official", "include_deleted": True}, 400),
])
def test_catalog_filter_validation(monkeypatch, params, status):
    calls = _stub(monkeypatch, {})
    with TestClient(app) as client:
        assert client.get("/api/catalog/servers", params=params, headers=LOOPBACK).status_code == status
    assert not calls


@pytest.mark.parametrize("package_version", [None, "latest", "1.0.0"])
def test_mcptc_distinguishes_catalog_version_from_package_version(monkeypatch, package_version):
    entry = _mcptc_entry()
    entry["server"]["version"] = "2.2.3"
    package = dict(entry["server"]["packages"][0])
    if package_version is None:
        package.pop("version")
    else:
        package["version"] = package_version
    entry["server"]["packages"] = [package]
    _stub(monkeypatch, {"mcp.tc/v0.1/servers/tc.mcp%2Fmemory/versions/2.2.3": entry})

    with TestClient(app) as client:
        result = client.get("/api/catalog/server", headers=LOOPBACK,
                            params={"source": "mcptc", "id": "tc.mcp/memory", "version": "2.2.3"})
    assert result.status_code == 200, result.text
    detail = result.json()
    assert detail["server"]["version"] == "2.2.3"
    draft = detail["drafts"][0]
    assert draft["installable"]
    if package_version in (None, "latest"):
        assert draft["args"] == ["-y", "@me/memory"]
        assert any("catalog version does not pin" in note for note in detail["notes"])
    else:
        assert draft["args"] == ["-y", "@me/memory@1.0.0"]
        assert detail["notes"] == []


async def test_official_withdrawn_latest_requires_fresh_review(monkeypatch, mirror_on):
    """The registry can promote an old timestamp outside the incremental window."""
    import httpx
    from app.catalog import mirror

    src = registry.SOURCES["official"]
    name = "io.example/withdrawal"
    current = _reg(name, version="2.0.0")
    current["server"]["packages"] = [{"registryType": "npm", "identifier": "inert-fixture", "version": "2.0.0"}]
    current["server"]["remotes"] = [{"type": "streamable-http", "url": "https://example.invalid/mcp"}]
    previous = _reg(name, version="1.0.0")
    current["server"]["packages"][0]["transport"] = {"type": "stdio"}
    withdrawn = {**current, "_meta": {"io.modelcontextprotocol.registry/official": {
        "status": "deleted", "isLatest": False}}}
    removed = False

    async def fake(http, url, params, headers=None):
        if "/versions/" in url:
            if url.endswith("/latest"):
                return previous if removed else current
            assert url.endswith("/2.0.0")
            return withdrawn if removed else current
        # No latest row has changed since the cursor after withdrawal.
        return {"servers": ([] if params["updated_since"] else [previous]) if removed else [current],
                "metadata": {}}

    monkeypatch.setattr(base, "get_json", fake)
    async with httpx.AsyncClient() as http:
        await mirror.sync(src, http)
        assert (await src.get_detail(http, id=name, version="2.0.0"))["drafts"][0]["installable"]
        removed = True
        assert await mirror.sync(src, http) == 0
        assert (await src.list_servers(http, search=None, cursor=None, limit=10))["servers"][0]["version"] == "2.0.0"
        exact = await src.get_detail(http, id=name, version="2.0.0")
        assert exact["server"]["status"] == "deleted"
        assert not exact["drafts"][0]["installable"]
        assert not exact["drafts"][0]["command"]
        assert exact["remotes"] == []
        latest = await src.get_detail(http, id=name, version="latest")
        assert latest["server"]["version"] == "1.0.0"

        async def unavailable(http, url, params, headers=None):
            raise base.CatalogUpstreamError("outage")

        monkeypatch.setattr(base, "get_json", unavailable)
        cached = await src.get_detail(http, id=name, version="2.0.0")
        assert cached["server"]["version"] == "2.0.0"
        assert cached["drafts"] == cached["remotes"] == []
        assert cached["manual_install"]
        assert any("cached metadata only" in note for note in cached["notes"])

        async def not_found(http, url, params, headers=None):
            req = httpx.Request("GET", url)
            raise httpx.HTTPStatusError("not found", request=req,
                                        response=httpx.Response(404, request=req))

        monkeypatch.setattr(base, "get_json", not_found)
        with pytest.raises(httpx.HTTPStatusError):
            await src.get_detail(http, id=name, version="2.0.0")


async def test_official_daily_reconciliation_preserves_last_good_on_failure(monkeypatch, mirror_on):
    import httpx
    from app.catalog import mirror

    src = registry.SOURCES["official"]
    name = "io.example/withdrawal"
    gone = "io.example/fully-deleted"
    current = _reg(name, version="2.0.0")
    previous = _reg(name, version="1.0.0")
    newest = _reg("io.example/new-publication", version="3.0.0")
    calls = []
    mode = "initial"

    async def fake(http, url, params, headers=None):
        calls.append(dict(params))
        if mode == "initial":
            return {"servers": [current, _reg(gone)], "metadata": {}}
        if params["updated_since"]:
            return {"servers": [newest], "metadata": {}}
        if mode == "failure" and params["cursor"] == "next":
            raise base.CatalogUpstreamError("interrupted full listing")
        if mode == "failure":
            return {"servers": [previous], "metadata": {"nextCursor": "next"}}
        return {"servers": [previous, newest], "metadata": {}}

    monkeypatch.setattr(base, "get_json", fake)
    async with httpx.AsyncClient() as http:
        await mirror.sync(src, http)
        mode = "delta"
        await mirror.sync(src, http)
        assert calls[-1]["updated_since"]  # hourly incrementals still used
        assert (await mirror.get(src.id, name))["server"]["version"] == "2.0.0"
        assert (await mirror.get(src.id, newest["server"]["name"])) is not None

        # The checkpoint is for full syncs, not incrementals. Simulate 24h elapsed.
        with mirror._db() as conn:
            conn.execute("UPDATE full_sync SET started = started - ?", (src.mirror_full_interval + 1,))
        old_full = mirror._last_full(src.id)
        old_started = mirror._last_started(src.id)
        mode = "failure"
        with pytest.raises(base.CatalogUpstreamError):
            await mirror.sync(src, http)
        assert calls[-1]["updated_since"] is None
        assert mirror._last_full(src.id) == old_full
        assert mirror._last_started(src.id) == old_started
        assert (await mirror.get(src.id, name))["server"]["version"] == "2.0.0"
        assert await mirror.get(src.id, gone) is not None

        mode = "reconcile"
        await mirror.sync(src, http)
        assert calls[-1]["updated_since"] is None
        assert (await mirror.get(src.id, name))["server"]["version"] == "1.0.0"
        assert await mirror.get(src.id, gone) is None
        assert mirror._last_full(src.id) > old_full
        await mirror.sync(src, http)
        assert calls[-1]["updated_since"]  # no hourly re-crawl


async def test_official_existing_mirror_without_full_checkpoint_reconciles(monkeypatch, mirror_on):
    import httpx
    from app.catalog import mirror

    src = registry.SOURCES["official"]
    name = "io.example/old-cache"
    calls = []
    version = "2.0.0"

    async def fake(http, url, params, headers=None):
        calls.append(dict(params))
        return {"servers": [_reg(name, version=version)], "metadata": {}}

    monkeypatch.setattr(base, "get_json", fake)
    async with httpx.AsyncClient() as http:
        await mirror.sync(src, http)
        # Simulate upgrading from the previous on-disk schema.
        with mirror._db() as conn:
            conn.execute("DROP TABLE full_sync")
        version = "1.0.0"
        await mirror.sync(src, http)
        assert calls[-1]["updated_since"] is None
        assert (await mirror.get(src.id, name))["server"]["version"] == version
        await mirror.sync(src, http)
        assert calls[-1]["updated_since"]


@pytest.mark.parametrize("bad_metadata", [
    None, "not-an-object", [], 0, False,
    {"nextCursor": 0}, {"nextCursor": False}, {"nextCursor": []},
    {"nextCursor": {"unexpected": "cursor"}}, {"nextCursor": "next"},
])
async def test_official_full_sync_rejects_invalid_pagination(monkeypatch, mirror_on, bad_metadata):
    """A valid HTTP page is not proof the entire listing has been fetched."""
    import httpx

    from app.catalog import mirror

    src = registry.SOURCES["official"]
    name = "io.example/retained"
    removed = "io.example/removed"
    new = "io.example/new"
    mode = "initial"
    requested = []

    async def fake(http, url, params, headers=None):
        cursor = params["cursor"]
        requested.append(cursor)
        assert params["updated_since"] is None
        if mode == "initial":
            return {"servers": [_reg(name, "2.0.0"), _reg(removed)]}
        if cursor is None:
            return {"servers": [_reg(name, "1.0.0")], "metadata": {"nextCursor": "next"}}
        assert cursor == "next"
        # Fail explicitly if a repeated/non-string cursor is sent back upstream,
        # instead of allowing the broken iterator to spin forever.
        assert requested.count("next") == 1
        return {"servers": [_reg(new)], "metadata": bad_metadata}

    monkeypatch.setattr(base, "get_json", fake)
    async with httpx.AsyncClient() as http:
        await mirror.sync(src, http)
        with mirror._db() as conn:
            conn.execute("UPDATE full_sync SET started = started - ?", (src.mirror_full_interval + 1,))
        old_full = mirror._last_full(src.id)
        old_started = mirror._last_started(src.id)
        mode = "refresh"
        requested.clear()
        with pytest.raises(base.CatalogUpstreamError):
            await mirror.sync(src, http)
        assert requested == [None, "next"]
        assert mirror._last_full(src.id) == old_full
        assert mirror._last_started(src.id) == old_started
        assert (await mirror.get(src.id, name))["server"]["version"] == "2.0.0"
        assert await mirror.get(src.id, removed) is not None
        assert await mirror.get(src.id, new) is None
        with mirror._db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM staged_entry WHERE source = ?", (src.id,)).fetchone()[0] == 0


@pytest.mark.parametrize("end_of_list", [
    {}, {"metadata": {}}, {"metadata": {"nextCursor": None}},
    {"metadata": {"nextCursor": ""}},
])
async def test_official_full_sync_accepts_documented_end_of_list(monkeypatch, mirror_on, end_of_list):
    import httpx

    from app.catalog import mirror

    src = registry.SOURCES["official"]
    mode = "initial"
    seen = []
    old = "io.example/remove"
    new = "io.example/added"

    async def fake(http, url, params, headers=None):
        cursor = params["cursor"]
        seen.append(cursor)
        assert params["updated_since"] is None
        if mode == "initial":
            return {"servers": [_reg(old)]}
        if cursor is None:
            return {"servers": [_reg(new)], "metadata": {"nextCursor": "opaque+/="}}
        assert cursor == "opaque+/="
        return {"servers": [_reg("io.example/second")], **end_of_list}

    monkeypatch.setattr(base, "get_json", fake)
    async with httpx.AsyncClient() as http:
        await mirror.sync(src, http)
        with mirror._db() as conn:
            conn.execute("UPDATE full_sync SET started = started - ?", (src.mirror_full_interval + 1,))
        old_full = mirror._last_full(src.id)
        mode = "refresh"
        seen.clear()
        assert await mirror.sync(src, http) == 2
        assert seen == [None, "opaque+/="]
        assert await mirror.get(src.id, old) is None
        assert await mirror.get(src.id, new) is not None
        assert await mirror.get(src.id, "io.example/second") is not None
        assert mirror._last_full(src.id) > old_full


@pytest.mark.parametrize("bad_entry", [
    None, "not-an-object", [], {}, {"server": {}},
    {"server": {"name": ""}}, {"server": {"name": "  "}},
    {"server": {"name": 123}}, {"server": None},
])
async def test_official_full_sync_rejects_invalid_members(monkeypatch, mirror_on, bad_entry):
    """A malformed member must not make a partial snapshot look complete."""
    import httpx

    from app.catalog import mirror

    src = registry.SOURCES["official"]
    retained = _reg("io.example/retained", "2.0.0")
    removed = _reg("io.example/removed")
    new = _reg("io.example/new")
    mode = "initial"
    requested = []

    async def fake(http, url, params, headers=None):
        cursor = params["cursor"]
        requested.append(cursor)
        assert params["updated_since"] is None
        if mode == "initial":
            return {"servers": [retained, removed]}
        if cursor is None:
            return {"servers": [_reg("io.example/retained", "1.0.0")],
                    "metadata": {"nextCursor": "next"}}
        assert cursor == "next"
        return {"servers": [new, bad_entry] if mode == "invalid" else [],
                "metadata": {"nextCursor": None}}

    monkeypatch.setattr(base, "get_json", fake)
    async with httpx.AsyncClient() as http:
        await mirror.sync(src, http)
        with mirror._db() as conn:
            conn.execute("UPDATE full_sync SET started = started - ?", (src.mirror_full_interval + 1,))
        old_full = mirror._last_full(src.id)
        old_started = mirror._last_started(src.id)
        mode = "invalid"
        requested.clear()
        with pytest.raises(base.CatalogUpstreamError):
            await mirror.sync(src, http)
        assert requested == [None, "next"]
        assert mirror._last_full(src.id) == old_full
        assert mirror._last_started(src.id) == old_started
        assert await mirror.get(src.id, "io.example/retained") == retained
        assert await mirror.get(src.id, "io.example/removed") == removed
        assert await mirror.get(src.id, "io.example/new") is None
        with mirror._db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM staged_entry WHERE source = ?", (src.id,)).fetchone()[0] == 0

        # A genuinely empty terminal page is valid: the completed snapshot
        # replaces the old one and really removes the absent record.
        mode = "valid"
        requested.clear()
        assert await mirror.sync(src, http) == 1
        assert requested == [None, "next"]
        assert await mirror.get(src.id, "io.example/removed") is None
        assert (await mirror.get(src.id, "io.example/retained"))["server"]["version"] == "1.0.0"
        assert mirror._last_full(src.id) > old_full
        assert mirror._last_started(src.id) > old_started
