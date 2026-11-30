"""Client for Token Harbor, the second platform the relay fronts.

Unlike BreezeBlue this one is an OpenAI-shaped endpoint, and its free model list
lives in the ``freeRows`` blob baked into the marketing page rather than in a
public docs endpoint, so the catalog is read from there and merged with whatever
the key itself can see.
"""
from __future__ import annotations

import html as html_lib
import json
import os
from typing import Any

import httpx


PAGE_URL = os.environ.get("TOKEN_HARBOR_PAGE_URL", "https://tokenharbor.ai/models")
CATALOG_TTL = float(os.environ.get("TOKEN_HARBOR_CATALOG_TTL", "900"))

# The page labels are already human, these only cover ids that show up bare.
LABEL_HINTS = {
    "mimo-v2.5": "MiMo V2.5",
    "deepseek-v4-flash": "DeepSeek V4 Flash",
    "deepseek-v4.1-flash": "DeepSeek V4.1 Flash",
    "mimo-v2.6-flash": "MiMo V2.6 Flash",
}


def free_label(model_id: str) -> str:
    base = model_id[:-5] if model_id.lower().endswith(":free") else model_id
    for hint, label in sorted(LABEL_HINTS.items(), key=lambda x: -len(x[0])):
        if base.lower().startswith(hint):
            return label
    return base.replace("-", " ").replace("_", " ").title()


def parse_free_catalog(page_html: str) -> list[dict]:
    """Pull the freeRows array out of the Next.js payload on the models page."""
    text = html_lib.unescape(page_html or "").replace('\\"', '"')
    pos = text.find('"freeRows"')
    if pos < 0:
        return []
    start = text.find("[", pos)
    if start < 0:
        return []
    try:
        rows, _ = json.JSONDecoder().raw_decode(text[start:])
    except (TypeError, ValueError):
        return []
    models, seen = [], set()
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        model_id = str(row.get("surface") or row.get("id") or "").strip()
        if not model_id or not model_id.lower().endswith(":free") or model_id in seen:
            continue
        seen.add(model_id)
        window = int(row.get("contextWindow") or 0)
        options = ["256K"]
        if window >= 524288:
            options.append("512K")
        if window >= 1048576:
            options.append("1M")
        models.append({
            "model_id": model_id,
            "name": str(row.get("label") or free_label(model_id)).replace("(Free)", "").strip(),
            "language_code": "",
            "origin": "free",
            "voice_type": "",
            "context_options": options,
            "is_private": False,
        })
    return models


def normalize_api_models(payload: Any) -> list[dict]:
    """Accept either an OpenAI ``{"data": [...]}`` body or a bare id list."""
    items = payload
    if isinstance(payload, dict):
        items = payload.get("data") or payload.get("models") or []
    models = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, str):
            model_id = item
        elif isinstance(item, dict):
            model_id = str(item.get("id") or item.get("model_id") or "")
        else:
            continue
        model_id = model_id.strip()
        if not model_id:
            continue
        free = model_id.lower().endswith(":free")
        given = str(item.get("name") or "").strip() if isinstance(item, dict) else ""
        models.append({
            "model_id": model_id,
            "name": free_label(model_id) if free else given or model_id,
            "language_code": "",
            "origin": "free" if free else "api",
            "voice_type": "",
            "is_private": False,
        })
    return models


def merge_catalogs(*catalogs: list[dict]) -> list[dict]:
    """Union every source by id, keeping the richest label whoever offered."""
    merged: dict[str, dict] = {}
    for catalog in catalogs:
        for model in catalog or []:
            model_id = str(model.get("model_id") or "")
            if not model_id:
                continue
            current = merged.get(model_id, {})
            merged[model_id] = {**current, **{k: v for k, v in model.items() if v not in (None, "", [])}}
            merged[model_id]["model_id"] = model_id
    return list(merged.values())


def only_free(models: list[dict]) -> list[dict]:
    """What the key is actually allowed to spend: this account holds a free tier only,
    so a paid id on the list is a promise we cannot keep."""
    return [m for m in (models or []) if str(m.get("model_id") or "").lower().endswith(":free")]


async def page_catalog() -> list[dict]:
    """The free list as the site publishes it; empty when the page shape changes."""
    async with httpx.AsyncClient(timeout=40, follow_redirects=True) as client:
        response = await client.get(PAGE_URL, headers={"User-Agent": "Mozilla/5.0"})
        response.raise_for_status()
    return parse_free_catalog(response.text)


async def key_catalog(base_url: str, api_key: str) -> list[dict]:
    """What this key is actually allowed to call."""
    async with httpx.AsyncClient(timeout=40, follow_redirects=True) as client:
        response = await client.get(
            str(base_url).rstrip("/") + "/models",
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
        )
        response.raise_for_status()
        return normalize_api_models(response.json())
