"""Bounded, cached discovery. Each response clearly describes its page."""
import hashlib
import json
from typing import Any
from .models import CatalogQuery


def resolve_contexts(raw: dict) -> list[dict]:
    children = raw.get("actions", {}).get("POST", {}).get("settings", {}).get("children", {})

    def values(key, instrument=None, region=None):
        node = children.get(key, {}).get("choices", [])
        if isinstance(node, dict) and "instrumentType" in node:
            node = node["instrumentType"].get(instrument, [])
        if isinstance(node, dict) and "region" in node:
            node = node["region"].get(region, [])
        if not isinstance(node, list):
            return []
        return [item.get("value") if isinstance(item, dict) else item for item in node]

    contexts = []
    for instrument in values("instrumentType"):
        for region in values("region", instrument):
            for delay in values("delay", instrument, region):
                contexts.append({"instrumentType": instrument, "region": region, "delay": delay,
                                 "universes": values("universe", instrument, region),
                                 "neutralizations": values("neutralization", instrument, region)})
    return contexts


class Catalog:
    def __init__(self, store, client):
        self.store, self.client = store, client

    def _cached(self, key: str, loader, refresh=False):
        entry = None if refresh else self.store.cache_get(key)
        cached = entry is not None
        if not cached:
            value = loader()
            self.store.cache_put(key, value, ttl=3600)
            entry = self.store.cache_get(key)
        return entry["value"], {"cached": cached, "cached_at": entry["cached_at"], "expires_at": entry["expires_at"]}

    def options(self, refresh=False):
        raw, metadata = self._cached("settings-options-v1", self.client.options, refresh)
        contexts = resolve_contexts(raw)
        return {"contexts": contexts, "raw_schema": raw, "schema_recognized": bool(contexts), **metadata}

    def page(self, query: CatalogQuery) -> dict[str, Any]:
        if query.kind == "operators":
            raw, metadata = self._cached("operators-v1", lambda: self.client.get_json("/operators"), query.refresh)
            items = raw if isinstance(raw, list) else raw.get("results", [])
            if query.scope:
                items = [x for x in items if query.scope in ([x.get("scope")] if isinstance(x.get("scope"), str) else x.get("scope", []))]
            if query.category:
                items = [x for x in items if str(x.get("category", "")).casefold() == query.category.casefold()]
            if query.search:
                search = query.search.casefold()
                items = [x for x in items if search in json.dumps(x, ensure_ascii=False).casefold()]
            total = len(items); page = items[query.offset:query.offset + query.limit]
            next_offset = query.offset + len(page) if query.offset + len(page) < total else None
        else:
            params = query.context.model_dump()
            params.update(limit=query.limit, offset=query.offset)
            if query.search: params["search"] = query.search
            if query.theme is not None: params["theme"] = "true" if query.theme else "false"
            if query.dataset_id: params["dataset.id"] = query.dataset_id
            if query.field_type: params["type"] = query.field_type
            if query.category: params["category"] = query.category
            path = "/data-sets" if query.kind == "datasets" else "/data-fields"
            key = "catalog-v1:" + hashlib.sha256(json.dumps([path, params], sort_keys=True).encode()).hexdigest()
            raw, metadata = self._cached(key, lambda: self.client.get_json(path, params=params), query.refresh)
            page = raw if isinstance(raw, list) else raw.get("results", [])
            total = None if isinstance(raw, list) else raw.get("count")
            if isinstance(total, int):
                next_offset = query.offset + len(page) if page and query.offset + len(page) < total else None
            elif isinstance(raw, dict) and "next" in raw:
                next_offset = query.offset + len(page) if raw["next"] and page else None
            else:
                next_offset = query.offset + len(page) if len(page) == query.limit else None
        return {"kind": query.kind, "context": query.context.model_dump() if query.context else None,
                "query": query.model_dump(exclude={"refresh"}), "items": page, "count": total,
                "offset": query.offset, "limit": query.limit, "next_offset": next_offset,
                "complete": next_offset is None, **metadata}
