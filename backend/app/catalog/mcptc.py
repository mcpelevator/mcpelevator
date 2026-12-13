"""mcp.tc's keyless registry-compatible directory, queried live for exact filters."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any, Literal
from urllib.parse import quote

import httpx

from app.catalog import base, official

_BASE_URL = "https://mcp.tc/v0.1/servers"
_META_KEY = "tc.mcp/listing"
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def _listing_url(entry: dict[str, Any]) -> str | None:
    metadata = entry.get("_meta")
    listing = metadata.get(_META_KEY) if isinstance(metadata, dict) else None
    slug = listing.get("slug") if isinstance(listing, dict) else None
    if isinstance(slug, str) and len(slug) <= 100 and _SLUG.fullmatch(slug):
        return f"https://mcp.tc/i/{slug}"
    return None


def _page(data: Any) -> tuple[list[dict[str, Any]], str | None]:
    if not isinstance(data, dict) or not isinstance(data.get("servers"), list):
        raise base.CatalogUpstreamError("unexpected registry list response")
    metadata = data.get("metadata", {})
    cursor = metadata.get("nextCursor") if isinstance(metadata, dict) else None
    if cursor is not None and not isinstance(cursor, str):
        raise base.CatalogUpstreamError("unexpected registry cursor")
    return [e for e in data["servers"] if isinstance(e, dict)], cursor or None


class McpTcSource:
    id = "mcptc"
    label = "mcp.tc"
    install_support: Literal["auto"] = "auto"
    attribution_url = "https://mcp.tc"
    mirror_incremental = False

    def __init__(self) -> None:
        self._cache = base.TTLCache()

    def enabled(self) -> bool:
        return True

    def mirror_interval(self) -> None:
        # The SQLite mirror cannot reproduce upstream search, versions or tombstones.
        return None

    async def mirror_pages(
        self, http: httpx.AsyncClient, *, since: str | None
    ) -> AsyncIterator[list[base.MirrorRow]]:
        return
        yield []  # Keep the async iterator contract; never called for this source.

    async def list_servers(
        self, http: httpx.AsyncClient, *, search: str | None, cursor: str | None,
        limit: int | None, version: str | None = None, updated_since: str | None = None,
        include_deleted: bool | None = None,
    ) -> dict[str, Any]:
        params = {
            "search": search, "cursor": cursor, "limit": limit or 30,
            "version": version, "updated_since": updated_since, "include_deleted": include_deleted,
        }

        async def fetch() -> dict[str, Any]:
            entries, next_cursor = _page(await base.get_json(http, _BASE_URL, params))
            rows = [
                official._list_item(e, source=self.id, meta_key=_META_KEY) for e in entries
            ]
            for row, entry in zip(rows, entries, strict=True):
                row["web_url"] = _listing_url(entry)
            return {"servers": [row for row in rows if row["id"]], "next_cursor": next_cursor}

        # Keep filter/cursor combinations separate. Honor the directory's five-minute TTL.
        return await base.cached(self._cache, repr(tuple(params.values())), fetch)

    async def list_versions(self, http: httpx.AsyncClient, *, id: str) -> list[str]:
        entries, _ = _page(await base.get_json(
            http, f"{_BASE_URL}/{quote(id, safe='')}/versions", {}
        ))
        return list(dict.fromkeys(
            server["version"] for e in entries
            if isinstance(server := e.get("server"), dict) and isinstance(server.get("version"), str)
        ))

    async def get_detail(
        self, http: httpx.AsyncClient, *, id: str, version: str
    ) -> dict[str, Any]:
        # Resolve from upstream each time before review: a cached listing might have been
        # removed. Include tombstones so the shared mapper strips all runnable drafts.
        data = await base.get_json(
            http, f"{_BASE_URL}/{quote(id, safe='')}/versions/{quote(version or 'latest', safe='')}",
            {"include_deleted": True},
        )
        if not isinstance(data, dict) or not isinstance(data.get("server"), dict):
            raise base.CatalogUpstreamError("unexpected registry detail response")
        detail = official.to_detail(data, source=self.id, meta_key=_META_KEY)
        if detail["server"]["name"].casefold() != id.casefold() or (
            version not in ("", "latest") and detail["server"]["version"] != version
        ):
            raise base.CatalogUpstreamError("registry returned a different server or version")
        detail["server"]["web_url"] = _listing_url(data)
        if any(draft["installable"] and draft["version"] in (None, "latest") for draft in detail["drafts"]):
            detail["notes"].append(
                "At least one package has no specific version in mcp.tc. The catalog version does not pin "
                "that package; review the package reference in the launch command before starting."
            )
        return detail
