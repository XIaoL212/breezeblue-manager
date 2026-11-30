"""Scoped relay keys: which channel a key may touch, which models it may run, and
the limits it lives under.

Ported from the xl-agent gateway and reshaped for the channels we actually front.
BreezeBlue bills in credits and answers with audio, so a request ceiling is all that
bites there; Token Harbor speaks OpenAI and reports ``usage.total_tokens``, so the
token ceilings have something real to count. Everything here is pure so it can be
checked without a database.
"""
from __future__ import annotations

import ast
import json
import time
from typing import Any, Iterable, Optional

# (daily tokens, weekly tokens, daily requests); 0 means that ceiling is off.
QUOTA_PRESETS = {
    "trial": (100_000, 500_000, 200),
    "light": (1_000_000, 5_000_000, 1_000),
    "standard": (5_000_000, 25_000_000, 5_000),
    "unlimited": (0, 0, 0),
}
QUOTA_PRESET_LABELS = {
    "trial": "试用：10 万 Token/日，200 次/日",
    "light": "轻量：100 万 Token/日，1000 次/日",
    "standard": "标准：500 万 Token/日，5000 次/日",
    "unlimited": "不限量",
    "custom": "自定义",
}

_buckets: dict[str, list[float]] = {}


def parse_list(value: Any) -> list[str]:
    """Read a JSON list, a Python-ish list, or a comma separated string."""
    items: Iterable[Any] = []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            decoded: Any = None
            try:
                decoded = json.loads(text)
            except Exception:
                try:
                    decoded = ast.literal_eval(text)
                except Exception:
                    decoded = None
            items = decoded if isinstance(decoded, list) else [text]
        else:
            items = text.replace(",", " ").split()
    elif isinstance(value, (list, tuple, set)):
        items = value
    out: list[str] = []
    for item in items:
        name = str(item).strip()
        if name and name not in out:
            out.append(name)
    return out


def dumps_list(values: Iterable[str]) -> str:
    return json.dumps([str(v) for v in values or []], ensure_ascii=False)


def model_matches(model: str, allowed: Iterable[str]) -> bool:
    """Exact id, a ``*`` glob, a ``vendor/`` namespace, or the same model under a
    variant suffix: allowing ``fake-echo`` covers ``fake-echo:free``."""
    name = str(model or "").strip()
    if not name:
        return False
    for item in allowed or []:
        candidate = str(item).strip()
        if not candidate:
            continue
        if candidate == "*" or candidate == name:
            return True
        if candidate.endswith("*") and name.startswith(candidate[:-1]):
            return True
        if name.startswith(candidate + "/") or name.startswith(candidate + ":"):
            return True
    return False


def filter_models(models: Iterable[dict], allowed: Iterable[str]) -> list[dict]:
    """The catalogue a caller is actually allowed to see."""
    allowed = list(allowed or [])
    if not allowed:
        return list(models or [])
    return [m for m in (models or []) if isinstance(m, dict)
            and model_matches(str(m.get("model_id") or m.get("id") or ""), allowed)]


def relay_path_kind(path: str, model: str = "") -> str:
    """What kind of call this was, so the usage row says something useful."""
    clean = str(path or "").strip("/").lower()
    name = str(model or "").lower()
    if "text-to-speech" in clean or "speech" in clean or "audio" in clean:
        return "audio"
    if "embedding" in clean:
        return "embedding"
    if "image" in clean or "image" in name:
        return "image"
    if "video" in clean or "video" in name:
        return "video"
    if "transcri" in clean:
        return "transcribe"
    return "text"


def limits_of(row) -> dict:
    """The four ceilings a key carries, read off a DB row."""
    return {
        "rpm": int(row["rpm_limit"] or 0) if "rpm_limit" in row.keys() else 0,
        "daily_tokens": int(row["daily_token_limit"] or 0) if "daily_token_limit" in row.keys() else 0,
        "weekly_tokens": int(row["weekly_token_limit"] or 0) if "weekly_token_limit" in row.keys() else 0,
        "daily_requests": int(row["daily_request_limit"] or 0) if "daily_request_limit" in row.keys() else 0,
    }


def quota_exceeded(limits: dict, usage: dict) -> Optional[str]:
    """Why this key is spent for now, or None when it may still be used."""
    if limits.get("daily_tokens") and int(usage.get("today_tokens") or 0) >= int(limits["daily_tokens"]):
        return f"这把 Key 今日 Token 已用满（{usage.get('today_tokens')} / {limits['daily_tokens']}）"
    if limits.get("weekly_tokens") and int(usage.get("week_tokens") or 0) >= int(limits["weekly_tokens"]):
        return f"这把 Key 本周 Token 已用满（{usage.get('week_tokens')} / {limits['weekly_tokens']}）"
    if limits.get("daily_requests") and int(usage.get("today_requests") or 0) >= int(limits["daily_requests"]):
        return f"这把 Key 今日请求数已用满（{usage.get('today_requests')} / {limits['daily_requests']}）"
    return None


def rate_ok(bucket: str, rpm: int) -> bool:
    if rpm <= 0:
        return True
    now = time.time()
    window = _buckets.setdefault(bucket, [])
    window[:] = [t for t in window if now - t < 60]
    if len(window) >= rpm:
        return False
    window.append(now)
    return True


def tokens_in_body(content_type: str, raw: bytes) -> int:
    """Tokens the upstream admitted spending, when it bothered to say."""
    if "json" not in str(content_type or "").lower() or not raw:
        return 0
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return 0
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return 0
    for name in ("total_tokens", "totalTokens"):
        if usage.get(name) is not None:
            try:
                return int(usage[name])
            except (TypeError, ValueError):
                return 0
    return 0
