"""Client for WispByte, the free-VPS platform we watch so the account never sleeps.

Two quirks worth knowing before editing this file:

1. Their edge rejects non-browser User-Agents ("If you're using a script..."),
   so every request here has to look like a real browser.
2. The session ticket is an Express ``connect.sid`` cookie whose expiry *slides*:
   every authenticated response re-issues it with a fresh 15-day ``Max-Age``.
   Reading that header back and storing it again is the whole keep-alive trick -
   no password login, and therefore no Turnstile, is involved.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional

import httpx


ORIGIN = "https://wispbyte.com"
SESSION_KEY = "connect.sid"
# A real browser UA or the WAF answers 403 before the app ever sees the call.
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0")


def normalize_cookie(raw: str) -> str:
    """Accept a Cookie header, the grabber extension's JSON dump, or a bare sid."""
    text = (raw or "").strip()
    if not text:
        return ""
    if text.startswith("{"):
        try:
            text = str(json.loads(text).get("cookieHeader") or "")
        except (ValueError, AttributeError):
            pass
    if text and "=" not in text and SESSION_KEY not in text:
        text = f"{SESSION_KEY}={text}"
    return text.strip().rstrip(";").strip()


def has_ticket(cookie: str) -> bool:
    return any(p.strip().split("=", 1)[0].strip() == SESSION_KEY for p in (cookie or "").split(";"))


def _attr(parts: list[str], name: str) -> str:
    for p in parts[1:]:
        key, _, value = p.strip().partition("=")
        if key.lower() == name:
            return value.strip()
    return ""


def _as_utc(value: str) -> Optional[datetime]:
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return moment.astimezone(timezone.utc) if moment else None


def merge_set_cookie(cookie: str, set_cookies: list[str]) -> tuple[str, str]:
    """Fold re-issued Set-Cookie headers into the stored cookie.

    Returns the new cookie string plus the ticket's expiry in UTC ISO form, which
    is what slides on every call and is what the UI counts down to.
    """
    jar: dict[str, str] = {}
    for piece in (cookie or "").split(";"):
        name, sep, value = piece.strip().partition("=")
        if sep and name:
            jar[name] = value
    ticket_expiry = ""
    for header in set_cookies or []:
        parts = header.split(";")
        name, sep, value = parts[0].partition("=")
        if not sep or not name.strip():
            continue
        jar[name.strip()] = value.strip()
        if name.strip() != SESSION_KEY:
            continue
        max_age = _attr(parts, "max-age")
        if max_age.isdigit():
            ticket_expiry = (datetime.now(timezone.utc) + timedelta(seconds=int(max_age))).isoformat()
        else:
            moment = _as_utc(_attr(parts, "expires"))
            if moment:
                ticket_expiry = moment.isoformat()
    rebuilt = "; ".join(f"{k}={v}" for k, v in jar.items())
    return rebuilt, ticket_expiry


def ticket_left(expires_at: str) -> float:
    """Hours until the stored ticket dies; negative means it already did."""
    moment = _as_utc(expires_at) if expires_at else None
    if not moment and expires_at:
        try:
            moment = datetime.fromisoformat(expires_at)
        except ValueError:
            moment = None
    if not moment:
        return -1.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return round((moment - datetime.now(timezone.utc)).total_seconds() / 3600, 1)


class WispByteError(RuntimeError):
    pass


async def fetch_account(cookie: str, origin: str = ORIGIN) -> dict:
    """Read who I am plus every server this ticket can see, and re-capture the cookie.

    The fleet comes from the dashboard endpoint rather than ``servers/status``:
    it is the only one that carries the server's human name alongside its live
    state, which is what the panel needs to show.
    """
    headers = {"User-Agent": UA, "Accept": "application/json", "Cookie": cookie,
               "Origin": origin, "Referer": f"{origin}/client/dashboard"}
    out: dict[str, Any] = {"user": {}, "plan": "free", "servers": [], "incomplete": [], "unavailable": []}
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        seen: list[str] = []
        for path, key in (("/client/api/user/account", "user"), ("/client/api/dashboard", "fleet")):
            try:
                resp = await client.get(f"{origin}{path}", headers=headers)
            except httpx.HTTPError as exc:
                raise WispByteError(f"请求 {path} 失败：{exc}") from exc
            seen += resp.headers.get_list("set-cookie")
            if resp.status_code == 401:
                raise WispByteError("Cookie 已失效，需要重新登录一次并把新的 Cookie 贴进来")
            if resp.status_code != 200:
                raise WispByteError(f"{path} 返回 HTTP {resp.status_code}：{resp.text[:120]}")
            body = resp.json()
            if key == "user":
                out["user"] = body.get("user") or {}
                out["plan"] = "premium" if body.get("hasPremium") else "free"
            else:
                out["servers"] = body.get("servers") or []
                out["incomplete"] = body.get("incompletePanels") or []
                out["unavailable"] = body.get("unavailablePanels") or []
    merged, expiry = merge_set_cookie(cookie, seen)
    out["cookie"] = merged
    out["ticket_expires_at"] = expiry
    return out
