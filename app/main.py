"""BreezeBlue account manager: login, daily credits, API-key creation and relay."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi import File, Form, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel


BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import breezeblue_client as breezeblue
import breezeblue_storage as storage
import breezeblue_snapshot as snapshot
import breezeblue_s3 as s3
import tokenharbor_client as tokenharbor
import relay_access as access


DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.environ.get("BREEZEBLUE_DB_PATH", os.path.join(DATA_DIR, "breezeblue_v3.db"))
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

SITE_ORIGIN = os.environ.get("BREEZEBLUE_SITE_ORIGIN", "https://breezeblue.ai").rstrip("/")
API_BASE_URL = os.environ.get("BREEZEBLUE_API_BASE_URL", "https://api.breeze.blue").rstrip("/")
WEB_BASE_URL = os.environ.get("BREEZEBLUE_SESSION_API_BASE_URL", API_BASE_URL).rstrip("/")
REQUEST_TIMEOUT = float(os.environ.get("BREEZEBLUE_TIMEOUT", "90"))
SESSION_TTL = float(os.environ.get("BREEZEBLUE_SESSION_TTL", "86400"))
# Jumping into another console should not ask for a second login: both sides hold
# the same secret and derive the same rolling ticket, refreshed every 15 minutes.
# An entry only overrides it when it stores its own fixed token.
HANDOFF_SECRET = os.environ.get("XL_HANDOFF_SECRET", "xl-handoff-2026")
HANDOFF_WINDOW = int(os.environ.get("XL_HANDOFF_WINDOW", "900"))
# The console we run on the second box, listed on first boot so the entry is
# never blank and never has to be typed by hand.
DEFAULT_CONSOLE = os.environ.get("XLVPS_CONSOLE_URL", "https://xlvps.freesrv.com")
# Never forwarded as-is: host would point upstream at our own domain, and the rest
# are per-hop framing headers that httpx recomputes.
HOP_HEADERS = {"connection", "keep-alive", "transfer-encoding", "content-encoding",
               "content-length", "date", "server", "host"}

def platform_of(base_url: str) -> str:
    base = str(base_url or "").lower()
    if "tokenharbor.ai" in base:
        return "tokenharbor"
    if "breeze" in base or not base:
        return "breezeblue"
    return "custom"


PLATFORM_LABELS = {"breezeblue": "BreezeBlue", "tokenharbor": "Token Harbor", "custom": "自定义上游"}


def handoff_ticket() -> str:
    """The current rolling ticket: window.signature, recomputable by the other side."""
    window = int(time.time() // HANDOFF_WINDOW)
    digest = hmac.new(HANDOFF_SECRET.encode(), str(window).encode(), hashlib.sha256).hexdigest()[:24]
    return f"{window}.{digest}"


def row_platform(row) -> str:
    try:
        stored = str(row["platform"] or "").strip().lower()
    except (IndexError, KeyError):
        stored = ""
    return stored or platform_of(row["base_url"] if "base_url" in row.keys() else "")


BREEZEBLUE_KNOWN_HOSTS = {
    "",
    "https://api.breeze.blue",
    "https://api.breezeblue.ai",
    "https://pre-api.breeze.blue",
}


def account_base_url(row) -> str:
    """Where this row's upstream lives.

    BreezeBlue rows were saved with the old api.breeze.blue host baked into the
    database. When that host gets blocked from our egress, a single
    BREEZEBLUE_API_BASE_URL change should move every default-host account with it;
    a custom base_url on a BreezeBlue-compatible site is left untouched.
    """
    try:
        base = str(row["base_url"] or "").rstrip("/")
    except (IndexError, KeyError):
        base = ""
    if row_platform(row) == "breezeblue" and base.lower() in BREEZEBLUE_KNOWN_HOSTS:
        return API_BASE_URL
    return base or API_BASE_URL


def upstream_origin(row) -> str:
    """Origin only: the request arrives on our own /v1 prefix, and that prefix has
    to survive the trip, so a stored base_url ending in /v1 is trimmed here."""
    base = account_base_url(row).rstrip("/")
    return base[:-3] if base.lower().endswith("/v1") else base
AUTO_CHECKIN_ENABLED = os.environ.get("BREEZEBLUE_AUTO_CHECKIN", "1").lower() not in ("0", "false", "no", "off")
AUTO_CHECKIN_INTERVAL = float(os.environ.get("BREEZEBLUE_CHECKIN_INTERVAL", "3600"))
DEFAULT_ADMIN = os.environ.get("BREEZEBLUE_ADMIN_USER", "XIaoL")
DEFAULT_ADMIN_PASSWORD = os.environ.get("BREEZEBLUE_ADMIN_PASSWORD", "55588800qq")

try:
    LOCAL_TZ = timezone(timedelta(hours=float(os.environ.get("LOCAL_TZ_OFFSET_HOURS", "8"))))
except Exception:
    LOCAL_TZ = timezone(timedelta(hours=8))


def now_local() -> datetime:
    return datetime.now(LOCAL_TZ)


def now_iso() -> str:
    return now_local().isoformat()


def local_date() -> str:
    return now_local().date().isoformat()


def is_today(value: Any) -> bool:
    return str(value or "").startswith(local_date())


def json_load(value: Any, default: Any) -> Any:
    try:
        return json.loads(str(value or ""))
    except Exception:
        return default


def mask_email(value: str) -> str:
    value = str(value or "")
    if "@" not in value:
        return value
    name, domain = value.split("@", 1)
    if len(name) <= 2:
        return f"{name[:1]}***@{domain}"
    return f"{name[:2]}***@{domain}"


def mask_secret(value: str) -> str:
    value = str(value or "")
    if not value:
        return ""
    if len(value) <= 10:
        return "*" * len(value)
    return f"{value[:4]}****{value[-4:]}"


def new_fingerprint() -> dict:
    return {
        "os": "linux",
        "browser": "chrome",
        "browser_version": "131.0.0.0",
        "platform": "Linux",
        "platform_version": "6.8.0",
        "screen_width": 1920,
        "screen_height": 1080,
        "locale": "zh-CN",
        "accept_language": "zh-CN,zh;q=0.9,en;q=0.8",
        "device_id": str(uuid.uuid4())[:24],
        "user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
        ),
        "sec_ch_ua": '"Chromium";v="141", "Not?A_Brand";v="24", "Google Chrome";v="141"',
        "color_depth": 24,
    }


def web_headers(fingerprint: dict) -> dict:
    value = fingerprint if isinstance(fingerprint, dict) else {}
    headers = {
        "User-Agent": str(value.get("user_agent") or new_fingerprint()["user_agent"]),
        "Accept-Language": str(value.get("accept_language") or "zh-CN,zh;q=0.9,en;q=0.8"),
        "Accept": "application/json, text/plain, */*",
        "Origin": SITE_ORIGIN,
        "Referer": f"{SITE_ORIGIN}/auth/login?next=%2Fapp%2Fhome",
        "Content-Type": "application/json",
        "DNT": "1",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }
    if value.get("sec_ch_ua"):
        headers["sec-ch-ua"] = str(value.get("sec_ch_ua"))
        headers["sec-ch-ua-mobile"] = "?0"
        headers["sec-ch-ua-platform"] = f'"{value.get("platform") or "Linux"}"'
    return headers


def make_client() -> httpx.AsyncClient:
    transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0", retries=3)
    return httpx.AsyncClient(timeout=REQUEST_TIMEOUT, follow_redirects=True, transport=transport)


storage.init(DB_PATH)
db = storage.db


def get_account_row(account_id: int):
    with db() as conn:
        return conn.execute("SELECT * FROM accounts WHERE id=?", (int(account_id),)).fetchone()


def get_account_by_email(email: str):
    with db() as conn:
        return conn.execute("SELECT * FROM accounts WHERE lower(email)=?", (str(email or "").strip().lower(),)).fetchone()


def account_public(row, include_catalog: bool = False) -> Optional[dict]:
    if not row:
        return None
    account = json_load(row["account_json"], {})
    if not isinstance(account, dict):
        account = {}
    models = json_load(row["models_json"], [])
    voices = json_load(row["voices_json"], [])
    status = str(row["status"] or "pending_login")
    if not status:
        status = "connected" if row["api_key"] else "pending_login"
    upstream = account_base_url(row)
    result = {
        "id": int(row["id"]),
        "label": str(row["label"] or f"BreezeBlue #{row['id']}"),
        "email": mask_email(row["email"] or ""),
        "full_email": str(row["email"] or ""),
        "base_url": upstream,
        "platform": row_platform(row),
        "relay_only": row_platform(row) != "breezeblue",
        "enabled": bool(row["enabled"]),
        "status": status,
        "plan_code": str(row["plan_code"] or ""),
        "credits": float(row["credits"] or 0),
        "checked_in_today": is_today(row["last_checkin_at"]),
        "has_api_key": bool(row["api_key"]),
        "api_key_masked": mask_secret(row["api_key"] or ""),
        "has_credentials": bool(row["email"] and row["password"]),
        "has_web_session": bool(row["web_session"]),
        "auto_checkin": bool(row["auto_checkin"]),
        "last_checkin_at": str(row["last_checkin_at"] or ""),
        "last_reward": str(row["last_reward"] or ""),
        "last_sync_at": str(row["last_sync_at"] or ""),
        "last_error": str(row["last_error"] or ""),
        "current_key": account.get("current_key") or {},
        "balance": account.get("balance") or {},
        "entitlements": account.get("entitlements") or {},
        "relay_base_url": upstream if upstream.lower().endswith("/v1") else f"{upstream}/v1",
        # Counts are cheap and always useful; the full catalog is opt-in so the
        # account list payload stays small on the 512 MB container.
        "model_count": len(models if isinstance(models, list) else []),
        "voice_count": len(voices if isinstance(voices, list) else []),
    }
    if include_catalog:
        result["models"] = models
        result["voices"] = voices
    return result


def add_checkin_log(account_id: int, status: str, credits_earned: float = 0.0, new_total: float = 0.0, error: str = "") -> None:
    with db() as conn:
        conn.execute(
            """INSERT INTO checkin_logs(account_id,ts,credits_earned,new_total,status,error)
               VALUES(?,?,?,?,?,?)""",
            (int(account_id), now_iso(), float(credits_earned or 0), float(new_total or 0), status, str(error or "")[:1000]),
        )


def update_account_error(account_id: int, error: str) -> None:
    with db() as conn:
        conn.execute("UPDATE accounts SET last_error=?,updated_at=? WHERE id=?", (str(error or "")[:1000], now_iso(), int(account_id)))


def extract_amount(*sources: dict) -> float:
    keys = (
        "reward_amount",
        "amount",
        "claimed_amount",
        "credits_earned",
        "daily_claim_amount",
        "rewardAmount",
        "totalClaimed",
        "reward",
        "credits",
    )
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source and source.get(key) is not None:
                try:
                    return float(source.get(key) or 0)
                except Exception:
                    continue
    return 0.0


async def breezeblue_web_login(email: str, password: str, fingerprint: dict) -> dict:
    if not email or not password:
        raise HTTPException(400, "BreezeBlue 邮箱和密码不能为空")
    try:
        async with make_client() as client:
            response = await client.post(
                f"{WEB_BASE_URL}/api/auth/email/continue",
                headers=web_headers(fingerprint),
                json={"email": email.strip(), "password": password, "locale": "zh", "next_path": "/app/home"},
            )
    except httpx.TimeoutException as exc:
        raise HTTPException(504, f"连接 BreezeBlue 登录接口超时：{exc}") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"无法连接 BreezeBlue 登录接口：{exc}") from exc

    try:
        payload = response.json()
    except Exception:
        payload = {}
    if response.status_code >= 400:
        raw_message = payload.get("detail") or payload.get("error") if isinstance(payload, dict) else ""
        message = breezeblue.clean_error_text(raw_message or response.text)[:500]
        if not message or "<" in message:
            message = f"上游返回 HTTP {response.status_code}（登录接口被拦截或暂时不可用）"
        status = response.status_code if response.status_code in (400, 401, 403, 422, 429) else 502
        raise HTTPException(status, f"BreezeBlue 登录失败：{message}")
    if str(payload.get("status") or "") != "authenticated":
        raise HTTPException(401, f"BreezeBlue 登录未完成：{str(payload)[:500]}")

    cookie = response.cookies.get("breeze_blue_session") or ""
    if not cookie:
        for header in response.headers.get_list("set-cookie"):
            match = re.search(r"(?:^|;\s*)breeze_blue_session=([^;]+)", header)
            if match:
                cookie = match.group(1)
                break
    if not cookie:
        raise HTTPException(502, "BreezeBlue 登录成功但未返回会话 Cookie")
    return {"cookie": "breeze_blue_session=" + cookie, "user": payload.get("user") or {}}


async def breezeblue_web_request(row, method: str, path: str, json_body: Optional[dict] = None) -> httpx.Response:
    cookie = str(row["web_session"] or "")
    if not cookie:
        raise HTTPException(409, "BreezeBlue 网页会话尚未登录")
    fingerprint = json_load(row["fingerprint_json"], {}) or new_fingerprint()
    headers = web_headers(fingerprint)
    headers["Cookie"] = cookie
    headers["Referer"] = f"{SITE_ORIGIN}/app/developer/api-keys"
    try:
        async with make_client() as client:
            return await client.request(method.upper(), WEB_BASE_URL + path, headers=headers, json=json_body)
    except httpx.TimeoutException as exc:
        raise HTTPException(504, f"连接 BreezeBlue 接口超时：{exc}") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"无法连接 BreezeBlue 接口：{exc}") from exc


async def breezeblue_sync_account(account_id: int) -> dict:
    row = get_account_row(account_id)
    if not row:
        raise HTTPException(404, "要找的账户不在这个后台里")
    key = str(row["api_key"] or "")
    if not key:
        raise HTTPException(400, "BreezeBlue API Key 尚未配置")
    try:
        snapshot = await breezeblue.account_snapshot(key, account_base_url(row))
    except breezeblue.BreezeBlueError as exc:
        update_account_error(account_id, str(exc))
        status = exc.status_code if 400 <= exc.status_code < 600 else 502
        raise HTTPException(status, str(exc)) from exc
    now = now_iso()
    with db() as conn:
        conn.execute(
            """UPDATE accounts SET status=?,plan_code=?,credits=?,account_json=?,models_json=?,
                       voices_json=?,last_sync_at=?,last_error='',updated_at=? WHERE id=?""",
            (
                snapshot["status"],
                snapshot["plan_code"],
                float(snapshot.get("credits") or 0),
                json.dumps(snapshot, ensure_ascii=False),
                json.dumps(snapshot.get("models") or [], ensure_ascii=False),
                json.dumps(snapshot.get("voices") or [], ensure_ascii=False),
                now,
                now,
                int(account_id),
            ),
        )
    return account_public(get_account_row(account_id), include_catalog=True)


async def breezeblue_create_key_internal(account_id: int, name: str, credit_limit: Optional[float], create_only_if_missing: bool = False) -> dict:
    row = get_account_row(account_id)
    if not row:
        raise HTTPException(404, "要找的账户不在这个后台里")
    if create_only_if_missing and row["api_key"]:
        return {"created": False, "api_key": ""}
    response = await breezeblue_web_request(row, "POST", "/v1/api-keys", json_body={"name": str(name or "BreezeBlue Manager")[:120], "credit_limit": credit_limit})
    try:
        payload = response.json()
    except Exception:
        payload = {"detail": response.text[:500]}
    if response.status_code >= 400:
        status = response.status_code if response.status_code < 500 else 502
        raise HTTPException(status, f"BreezeBlue 创建 Key 失败：{str(payload.get('detail') if isinstance(payload, dict) else payload)[:400]}")
    api_key = str(payload.get("api_key") or payload.get("token") or "") if isinstance(payload, dict) else ""
    if not api_key:
        raise HTTPException(502, "BreezeBlue 未返回一次性 API Key")
    with db() as conn:
        conn.execute("UPDATE accounts SET api_key=?,status='connected',last_error='',updated_at=? WHERE id=?", (api_key, now_iso(), int(account_id)))
    public = await breezeblue_sync_account(account_id)
    return {"created": True, "api_key": api_key, "item": public}


async def breezeblue_auto_login(account_id: int, create_key: bool = False) -> dict:
    row = get_account_row(account_id)
    if not row:
        raise HTTPException(404, "要找的账户不在这个后台里")
    if not row["email"] or not row["password"]:
        raise HTTPException(400, "尚未保存 BreezeBlue 登录邮箱和密码")
    fingerprint = json_load(row["fingerprint_json"], {}) or new_fingerprint()
    session = await breezeblue_web_login(row["email"], row["password"], fingerprint)
    with db() as conn:
        conn.execute(
            "UPDATE accounts SET web_session=?,fingerprint_json=?,last_error='',updated_at=? WHERE id=?",
            (session["cookie"], json.dumps(fingerprint, ensure_ascii=False), now_iso(), int(account_id)),
        )
    if create_key and not get_account_row(account_id)["api_key"]:
        await breezeblue_create_key_internal(account_id, "BreezeBlue Manager", None, create_only_if_missing=True)
    current = get_account_row(account_id)
    if current and current["api_key"]:
        try:
            await breezeblue_sync_account(account_id)
        except Exception:
            pass
    return {"ok": True, "user": session.get("user") or {}, "item": account_public(get_account_row(account_id), include_catalog=True)}


async def breezeblue_claim_daily(account_id: int, force: bool = True) -> dict:
    row = get_account_row(account_id)
    if not row:
        raise HTTPException(404, "要找的账户不在这个后台里")
    if not force and is_today(row["last_checkin_at"]):
        return {"ok": True, "already_claimed": True, "skipped": True, "item": account_public(row)}
    previous_balance = float(row["credits"] or 0)
    if not row["web_session"]:
        await breezeblue_auto_login(account_id, create_key=False)
        row = get_account_row(account_id)
    response = await breezeblue_web_request(row, "POST", "/api/credits/daily-claim")
    html_block = "html" in str(response.headers.get("content-type", "")).lower() or response.text.lstrip()[:15].lower().startswith(("<!doctype", "<html"))
    if response.status_code in (401, 403, 409) and not html_block:
        await breezeblue_auto_login(account_id, create_key=False)
        row = get_account_row(account_id)
        response = await breezeblue_web_request(row, "POST", "/api/credits/daily-claim")
    try:
        payload = response.json()
    except Exception:
        payload = {"detail": breezeblue.clean_error_text(response.text)[:500] or f"BreezeBlue HTTP {response.status_code}"}
    if response.status_code >= 400:
        text = breezeblue.clean_error_text(payload.get("detail") if isinstance(payload, dict) else payload)[:400]
        status = response.status_code if response.status_code in (401, 403, 422, 429) else 502
        update_account_error(account_id, f"签到失败：{text}")
        raise HTTPException(status, f"BreezeBlue 签到失败：{text}")

    summary_response = await breezeblue_web_request(row, "GET", "/api/credits/summary")
    try:
        summary = summary_response.json()
    except Exception:
        summary = {}
    summary = summary if isinstance(summary, dict) else {}
    payload_dict = payload if isinstance(payload, dict) else {}
    already_claimed = bool(payload_dict.get("already_claimed"))
    claimed_flag = payload_dict.get("claimed")
    claimed_today = bool(summary.get("daily_claim_claimed_today")) or already_claimed
    balance = float(summary.get("balance") or summary.get("credits") or row["credits"] or 0)
    # Prefer the amount the upstream says it actually issued. ``daily_claim_amount``
    # is only the face value of today's reward and stays 400 even when the day was
    # already claimed and zero credits moved.
    issued = payload_dict.get("credits_issued")
    if issued is not None:
        try:
            reward = max(0.0, float(issued or 0))
        except (TypeError, ValueError):
            reward = 0.0
    elif already_claimed or claimed_flag is False:
        reward = 0.0
    else:
        delta = balance - previous_balance
        reward = delta if delta > 0 else extract_amount(payload_dict, summary)
    if already_claimed and is_today(row["last_checkin_at"]):
        claimed_at = str(row["last_checkin_at"])
    else:
        claimed_at = now_iso() if claimed_today or response.status_code < 400 else str(row["last_checkin_at"] or "")
    with db() as conn:
        conn.execute(
            "UPDATE accounts SET credits=?,last_checkin_at=?,last_reward=?,last_error='',updated_at=? WHERE id=?",
            (balance, claimed_at, str(reward), now_iso(), int(account_id)),
        )
    add_checkin_log(account_id, "success", reward, balance, "already claimed" if already_claimed else "")
    try:
        await breezeblue_sync_account(account_id)
    except Exception:
        pass
    return {
        "ok": True,
        "already_claimed": already_claimed,
        "checked_in_today": is_today(claimed_at),
        "credits": balance,
        "credits_earned": reward,
        "last_checkin_at": claimed_at,
        "result": payload,
        "summary": summary,
        "item": account_public(get_account_row(account_id)),
    }


async def process_new_account(account_id: int) -> None:
    try:
        await breezeblue_auto_login(account_id, create_key=True)
        row = get_account_row(account_id)
        if row and bool(row["auto_checkin"]):
            await breezeblue_claim_daily(account_id, force=True)
    except Exception as exc:
        update_account_error(account_id, str(exc))


async def auto_checkin_accounts() -> int:
    with db() as conn:
        rows = conn.execute("SELECT id,last_checkin_at FROM accounts WHERE enabled=1 AND auto_checkin=1 ORDER BY id").fetchall()
    completed = 0
    for row in rows:
        if is_today(row["last_checkin_at"]):
            continue
        try:
            await breezeblue_claim_daily(int(row["id"]), force=True)
            completed += 1
        except Exception as exc:
            update_account_error(int(row["id"]), str(exc))
    return completed


async def auto_checkin_loop() -> None:
    if not AUTO_CHECKIN_ENABLED:
        return
    await asyncio.sleep(20)
    while True:
        try:
            await auto_checkin_accounts()
        except asyncio.CancelledError:
            break
        except Exception as exc:
            print("breezeblue-auto-checkin-failed", repr(exc), flush=True)
        await asyncio.sleep(AUTO_CHECKIN_INTERVAL)


def init_db() -> None:
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS admins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT DEFAULT '',
                email TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                api_key TEXT DEFAULT '',
                web_session TEXT DEFAULT '',
                fingerprint_json TEXT DEFAULT '{}',
                status TEXT DEFAULT 'pending_login',
                plan_code TEXT DEFAULT '',
                base_url TEXT DEFAULT '',
                credits REAL DEFAULT 0,
                account_json TEXT DEFAULT '{}',
                models_json TEXT DEFAULT '[]',
                voices_json TEXT DEFAULT '[]',
                auto_checkin INTEGER DEFAULT 1,
                enabled INTEGER DEFAULT 1,
                last_checkin_at TEXT DEFAULT '',
                last_reward TEXT DEFAULT '',
                last_sync_at TEXT DEFAULT '',
                last_used_at TEXT DEFAULT '',
                last_error TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS checkin_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                ts TEXT NOT NULL,
                credits_earned REAL DEFAULT 0,
                new_total REAL DEFAULT 0,
                status TEXT NOT NULL,
                error TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_checkin_logs_account_ts ON checkin_logs(account_id, ts);
            CREATE TABLE IF NOT EXISTS relay_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                key TEXT UNIQUE NOT NULL,
                enabled INTEGER DEFAULT 1,
                platforms TEXT DEFAULT '[]',
                allowed_models TEXT DEFAULT '[]',
                quota_preset TEXT DEFAULT 'unlimited',
                rpm_limit INTEGER DEFAULT 0,
                daily_request_limit INTEGER DEFAULT 0,
                daily_token_limit INTEGER DEFAULT 0,
                weekly_token_limit INTEGER DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS relay_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key_id INTEGER NOT NULL,
                account_id INTEGER DEFAULT 0,
                platform TEXT DEFAULT '',
                model TEXT DEFAULT '',
                kind TEXT DEFAULT '',
                path TEXT DEFAULT '',
                tokens INTEGER DEFAULT 0,
                status INTEGER DEFAULT 0,
                ts TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_relay_usage_key_ts ON relay_usage(key_id, ts);
            CREATE TABLE IF NOT EXISTS consoles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                url TEXT NOT NULL DEFAULT '',
                token TEXT DEFAULT '',
                enabled INTEGER DEFAULT 1,
                created_at TEXT NOT NULL
            );
            """
        )
        pw_hash = hashlib.sha256(DEFAULT_ADMIN_PASSWORD.encode()).hexdigest()
        row = conn.execute("SELECT id FROM admins WHERE username=?", (DEFAULT_ADMIN,)).fetchone()
        if row:
            conn.execute("UPDATE admins SET password_hash=? WHERE username=?", (pw_hash, DEFAULT_ADMIN))
        else:
            conn.execute("INSERT INTO admins(username,password_hash,created_at) VALUES(?,?,?)", (DEFAULT_ADMIN, pw_hash, now_iso()))
        if not conn.execute("SELECT id FROM consoles LIMIT 1").fetchone():
            conn.execute("INSERT INTO consoles(name,url,token,enabled,created_at) VALUES(?,?,?,1,?)",
                         ("二号机", DEFAULT_CONSOLE, "", now_iso()))
    ensure_columns()
    return seed_accounts_from_env()


def ensure_columns() -> None:
    """Grow the schema in place; container-local rows come back from a snapshot, not from a reset."""
    wanted = {
        # Each account carries the upstream it belongs to so a second site can be
        # added later without rewriting the relay.
        "base_url": "TEXT DEFAULT ''",
        # ... and which of those sites it is, so the relay signs requests the way
        # that site expects instead of always speaking BreezeBlue.
        "platform": "TEXT DEFAULT ''",
    }
    with db() as conn:
        try:
            existing = {str(r["name"]) for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
        except Exception:
            return
        for column, kind in wanted.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE accounts ADD COLUMN {column} {kind}")


def seed_accounts_from_env() -> list:
    """Restore accounts from BREEZEBLUE_SEED_ACCOUNTS.

    Container-local SQLite is wiped on every redeploy, so the account list can
    live in the environment instead: a JSON array of {"email","password","label"}.
    """
    raw = os.environ.get("BREEZEBLUE_SEED_ACCOUNTS", "").strip()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except Exception as exc:
        print(f"breezeblue-seed-invalid-json: {exc}", flush=True)
        return []
    if not isinstance(items, list):
        return []
    seeded = []
    with db() as conn:
        for item in items:
            item = item if isinstance(item, dict) else {}
            email = str(item.get("email") or "").strip().lower()
            password = str(item.get("password") or "")
            if not email or not password:
                continue
            if conn.execute("SELECT id FROM accounts WHERE lower(email)=?", (email,)).fetchone():
                continue
            conn.execute(
                "INSERT INTO accounts(email,password,label,auto_checkin,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (email, password, str(item.get("label") or "")[:120], 1, now_iso(), now_iso()),
            )
            seeded.append(email)
    return seeded


class LoginIn(BaseModel):
    username: str
    password: str


class AdminIn(BaseModel):
    username: str
    password: str


class AccountIn(BaseModel):
    email: str = ""
    password: str = ""
    label: str = ""
    auto_checkin: bool = True
    # A relay-only upstream carries an address and a key instead of a login.
    base_url: str = ""
    api_key: str = ""


class KeyIn(BaseModel):
    name: str = "BreezeBlue Manager"
    credit_limit: Optional[float] = None


class RelayKeyIn(BaseModel):
    """A key the relay itself issues: a channel list, a model list, and ceilings."""
    name: str = "我的中转 Key"
    platforms: list[str] = []
    allowed_models: list[str] = []
    quota_preset: str = "unlimited"
    rpm_limit: int = 0
    daily_request_limit: int = 0
    daily_token_limit: int = 0
    weekly_token_limit: int = 0


class RelayKeyPatch(BaseModel):
    enabled: Optional[bool] = None
    quota_preset: Optional[str] = None
    rpm_limit: Optional[int] = None
    daily_request_limit: Optional[int] = None
    daily_token_limit: Optional[int] = None
    weekly_token_limit: Optional[int] = None
    allowed_models: Optional[list[str]] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    restored = await snapshot.restore(DB_PATH)
    print(f"breezeblue-restore: {restored}", flush=True)
    seeded = init_db()
    for email in seeded:
        row = get_account_by_email(email)
        if row:
            asyncio.create_task(process_new_account(int(row["id"])))
    task = asyncio.create_task(auto_checkin_loop())
    backup_task = asyncio.create_task(snapshot.snapshot_loop(DB_PATH))
    try:
        yield
    finally:
        task.cancel()
        backup_task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        try:
            await backup_task
        except asyncio.CancelledError:
            pass
        # Flush the newest state so a redeploy never replays lost work.
        try:
            print(f"breezeblue-final-snapshot: {await snapshot.snapshot(DB_PATH)}", flush=True)
        except Exception as exc:
            print(f"breezeblue-final-snapshot-failed: {exc!r}", flush=True)


app = FastAPI(title="BreezeBlue Manager", version="3.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.post("/api/admin")
async def create_admin(body: AdminIn):
    with db() as conn:
        conn.execute(
            "INSERT INTO admins(username,password_hash,created_at) VALUES(?,?,?)",
            (body.username, hashlib.sha256(body.password.encode()).hexdigest(), now_iso()),
        )
    return {"ok": True}


@app.post("/api/login")
async def login(body: LoginIn):
    pw_hash = hashlib.sha256(body.password.encode()).hexdigest()
    with db() as conn:
        row = conn.execute("SELECT * FROM admins WHERE username=? AND password_hash=?", (body.username, pw_hash)).fetchone()
        if not row:
            raise HTTPException(401, "用户名或密码错误")
        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO sessions(token,username,expires_at) VALUES(?,?,?)",
            (token, body.username, time.time() + SESSION_TTL),
        )
        return {"token": token, "username": body.username}


def get_admin(request: Request) -> str:
    token = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    if not token:
        raise HTTPException(401, "未登录")
    with db() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE token=? AND expires_at>?", (token, time.time())).fetchone()
    if not row:
        raise HTTPException(401, "会话过期")
    return str(row["username"])


async def relay_sync_account(account_id: int) -> dict:
    """Refresh what a relay-only upstream exposes: its model list, nothing else.

    Token Harbor publishes its free list inside the marketing page and its callable
    list through the key, so both are read and merged; a row with no key still ends
    up usable for browsing, which is exactly how the site itself behaves.
    """
    row = get_account_row(account_id)
    if not row:
        raise HTTPException(404, "上游不存在")
    base, key = str(row["base_url"] or ""), str(row["api_key"] or "")
    platform = row_platform(row)
    free: list[dict] = []
    called: list[dict] = []
    note = ""
    if platform == "tokenharbor":
        try:
            free = await tokenharbor.page_catalog()
        except Exception as exc:
            note = f"官网目录页没读到：{str(exc)[:140]}"
    if key:
        try:
            called = await tokenharbor.key_catalog(base, key)
        except Exception as exc:
            note = (note + "；" if note else "") + f"这个 Key 读不到模型：{str(exc)[:140]}"
    models = tokenharbor.merge_catalogs(free, called)
    if platform == "tokenharbor":
        # This account only holds a free tier, so the paid ids the key can list are
        # not models anyone here can actually call.
        models = tokenharbor.only_free(models)
    if not models:
        raise HTTPException(502, note or "这个上游没给出可用的模型列表")
    with db() as conn:
        conn.execute(
            "UPDATE accounts SET models_json=?,status='connected',last_sync_at=?,last_error=?,updated_at=? WHERE id=?",
            (json.dumps(models, ensure_ascii=False), now_iso(), note[:1000], now_iso(), int(row["id"])),
        )
    return account_public(get_account_row(int(row["id"])), include_catalog=True)


async def add_relay_upstream(body: AccountIn) -> dict:
    """Add a site the relay only forwards to: an address plus a key, no login flow."""
    name = (body.label or body.email).strip() or "中转上游"
    slug = re.sub(r"[^a-z0-9.]+", "-", name.lower()).strip("-.") or "relay"
    handle = f"{slug}@relay"
    existing = get_account_by_email(handle)
    if not existing:
        # Same address under a different label is still the same upstream.
        with db() as conn:
            existing = conn.execute("SELECT * FROM accounts WHERE base_url=? LIMIT 1",
                                   (body.base_url.strip().rstrip("/")[:300],)).fetchone()
    if existing:
        # Re-adding the same site with a key is how someone upgrades a browse-only
        # row, so honour the new key instead of shrugging.
        if body.api_key.strip() and body.api_key.strip() != str(existing["api_key"] or ""):
            with db() as conn:
                conn.execute("UPDATE accounts SET api_key=?,updated_at=? WHERE id=?",
                             (body.api_key.strip(), now_iso(), int(existing["id"])))
            try:
                return {"ok": True, "updated": True, "item": await relay_sync_account(int(existing["id"]))}
            except Exception as exc:
                update_account_error(int(existing["id"]), str(exc))
                return {"ok": True, "updated": True, "item": account_public(get_account_row(int(existing["id"])))}
        return {"ok": True, "duplicate": True, "item": account_public(existing)}
    now = now_iso()
    with db() as conn:
        conn.execute(
            """INSERT INTO accounts(email,password,label,auto_checkin,base_url,platform,api_key,
                                    status,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (handle, "", name[:120], 0, body.base_url.strip().rstrip("/")[:300],
             platform_of(body.base_url), body.api_key.strip(), "pending_login", now, now),
        )
    row = get_account_by_email(handle)
    try:
        await relay_sync_account(int(row["id"]))
    except Exception as exc:
        update_account_error(int(row["id"]), str(exc))
    return {"ok": True, "item": account_public(get_account_row(int(row["id"])))}


@app.post("/api/accounts")
async def add_account(body: AccountIn, admin: str = Depends(get_admin)):
    if body.base_url.strip() and platform_of(body.base_url) != "breezeblue":
        return await add_relay_upstream(body)
    email = (body.email or body.label).strip().lower()
    existing = get_account_by_email(email)
    if existing:
        return {"ok": True, "duplicate": True, "item": account_public(existing)}
    now = now_iso()
    with db() as conn:
        conn.execute(
            "INSERT INTO accounts(email,password,label,auto_checkin,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (email, body.password, body.label.strip()[:120], int(body.auto_checkin), now, now),
        )
    row = get_account_by_email(email)
    asyncio.create_task(process_new_account(int(row["id"])))
    return {"ok": True, "item": account_public(row)}


@app.get("/api/accounts")
async def list_accounts(request: Request, admin: str = Depends(get_admin)):
    with db() as conn:
        rows = conn.execute("SELECT * FROM accounts ORDER BY id").fetchall()
    # The key form needs the whole model shelf to offer, not just counts.
    expand = request.query_params.get("catalog") == "1"
    return [account_public(row, include_catalog=expand) for row in rows]


@app.get("/api/accounts/{aid}/catalog")
async def get_account_catalog(aid: int, admin: str = Depends(get_admin)):
    """Models and voices the account can actually be called with, straight from the last sync."""
    row = get_account_row(aid)
    if not row:
        raise HTTPException(404, "账户不存在")
    return {
        "ok": True,
        "account_id": int(row["id"]),
        "models": json_load(row["models_json"], []),
        "voices": json_load(row["voices_json"], []),
        "synced_at": str(row["last_sync_at"] or ""),
    }


class VoiceDesignIn(BaseModel):
    description: str
    text: str = ""
    model_id: str = ""
    language_code: str = "zh"
    preview_count: int = 1


class VoiceSaveIn(BaseModel):
    generated_voice_id: str
    name: str
    language_code: str = "zh"
    description: str = ""


UPSTREAM_HINTS = (
    ("no remaining saved voice slots", "音色库存位满了，先在列表里点「删掉它」腾一个位置再试"),
    ("no clear speech was detected", "样本里没听出清楚的人声，换一段至少 3 秒的说话录音"),
    ("must use mp3", "上游只收音频：MP3/WAV/M4A/FLAC/AAC/OGG/Opus/WebM/WMA/AIFF"),
    ("not playable", "这个文件上游放不出来，换个常见音频格式再试"),
)


def upstream_error(exc: breezeblue.BreezeBlueError) -> HTTPException:
    """Keep upstream's English complaints from landing raw in front of the user."""
    message = str(exc)
    status = exc.status_code if 400 <= exc.status_code < 500 else 502
    for needle, hint in UPSTREAM_HINTS:
        if needle in message.lower():
            return HTTPException(status, hint)
    return HTTPException(status, message)


VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".wmv", ".flv", ".mpg", ".mpeg", ".ts"}
MAX_SAMPLE_BYTES = 30 * 1024 * 1024


def sample_is_video(filename: str, mime: str) -> bool:
    """Upstream only accepts audio samples, so a clip has to be stripped down first."""
    base = os.path.basename(str(filename or ""))
    return os.path.splitext(base)[1].lower() in VIDEO_SUFFIXES or str(mime or "").lower().startswith("video/")


async def extract_audio_from_video(raw: bytes, filename: str) -> tuple[bytes, str]:
    """Copy the sound track out of a video file and hand back what upstream accepts."""
    exe = os.environ.get("BREEZEBLUE_FFMPEG_PATH", "ffmpeg")
    suffix = os.path.splitext(os.path.basename(str(filename or "")))[1].lower() or ".mp4"
    handle, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(handle, "wb") as source:
        source.write(raw)
    try:
        try:
            proc = await asyncio.create_subprocess_exec(
                exe, "-hide_banner", "-loglevel", "error", "-i", path,
                "-vn", "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-b:a", "64k", "-f", "mp3", "pipe:1",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            audio, stderr = await proc.communicate()
        except FileNotFoundError:
            raise HTTPException(501, "这个容器里没有 ffmpeg，抽不出视频音轨，请先直接上传音频")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    if proc.returncode != 0 or not audio:
        raise HTTPException(422, f"这个文件里没有能用的音轨：{(stderr or b'').decode('utf-8', 'replace').strip()[:160]}")
    return audio, "audio/mpeg"


@app.post("/api/accounts/{aid}/voice/clone")
async def clone_voice(
    aid: int,
    file: UploadFile = File(...),
    name: str = Form(""),
    description: str = Form(""),
    language_code: str = Form(""),
    remove_background_noise: bool = Form(True),
    text: str = Form(""),
    save: bool = Form(True),
    admin: str = Depends(get_admin),
):
    """Clone a voice from a sample, save it, and hand back audio you can actually play.

    The developer API hands back nothing but a generated voice id: upstream writes the
    demo line itself and never tells us what the sample said, so we save the voice here
    and return both its own preview clip and a clip read in the caller's own words.
    """
    row = get_account_row(aid)
    if not row:
        raise HTTPException(404, "账户不存在")
    raw = await file.read()
    if len(raw) > MAX_SAMPLE_BYTES:
        raise HTTPException(422, "样本文件超过 30 MB，请先截短")
    is_video = sample_is_video(file.filename, file.content_type)
    source_kind = "视频" if is_video else "音频"
    if is_video:
        raw, mime = await extract_audio_from_video(raw, file.filename)
    else:
        mime = file.content_type or "application/octet-stream"
    base_url = account_base_url(row)
    try:
        preview = await breezeblue.clone_preview(
            str(row["api_key"]),
            filename=file.filename or "reference.mp3",
            raw=raw,
            mime=mime,
            name=name,
            description=description,
            language_code=language_code,
            remove_background_noise=bool(remove_background_noise),
            base_url=base_url,
        )
    except breezeblue.BreezeBlueError as exc:
        raise upstream_error(exc)
    preview = preview if isinstance(preview, dict) else {"value": preview}
    generated_id = str(preview.get("generated_voice_id") or "")
    saved: dict[str, Any] = {}
    clips: list[dict[str, Any]] = []
    if save and generated_id:
        try:
            saved = await breezeblue.save_preview(
                str(row["api_key"]),
                generated_voice_id=generated_id,
                name=name or f"{source_kind}克隆音色",
                language_code=language_code or "zh",
                description=description,
                base_url=base_url,
            ) or {}
        except breezeblue.BreezeBlueError as exc:
            raise upstream_error(exc)
        saved = saved if isinstance(saved, dict) else {"value": saved}
        clip = await breezeblue.fetch_preview_audio(str(saved.get("preview_url") or ""))
        if clip:
            clips.append({"label": f"上游自动生成的试听（{source_kind}样本克隆出来的声音）", **clip})
        if str(text or "").strip():
            try:
                spoken = await breezeblue.synthesize(
                    str(row["api_key"]),
                    voice_id=str(saved.get("voice_id") or ""),
                    text=text,
                    language_code=language_code or "zh",
                    base_url=base_url,
                )
                clips.append({"label": "用你填的那段文本念的", **breezeblue.audio_clip(spoken["audio"], spoken["content_type"])})
            except breezeblue.BreezeBlueError as exc:
                raise upstream_error(exc)
    try:
        await breezeblue_sync_account(int(row["id"]))
    except Exception:
        pass
    return {
        "ok": True,
        "preview": {
            **preview,
            "saved": saved,
            "clips": clips,
            "sample_kind": source_kind,
            "note": (
                f"上游克隆接口只回一个音色 ID，试听是保存后由上游自己写词生成的；"
                f"它不告诉采样里说了什么，想听原文就把原文填到文本框里。"
            ),
        },
    }


@app.post("/api/accounts/{aid}/voice/design")
async def design_voice(aid: int, body: VoiceDesignIn, admin: str = Depends(get_admin)):
    """Describe a voice in words instead of handing over a recording."""
    row = get_account_row(aid)
    if not row:
        raise HTTPException(404, "账户不存在")
    try:
        preview = await breezeblue.design_preview(
            str(row["api_key"]),
            description=body.description,
            text=body.text,
            model_id=body.model_id,
            language_code=body.language_code,
            preview_count=body.preview_count,
            base_url=account_base_url(row),
        )
    except breezeblue.BreezeBlueError as exc:
        raise upstream_error(exc)
    return {"ok": True, "preview": preview}


@app.post("/api/accounts/{aid}/voice/save")
async def save_voice(aid: int, body: VoiceSaveIn, admin: str = Depends(get_admin)):
    """Turn a preview into a real voice, then keep the catalog in step so it is usable right away."""
    row = get_account_row(aid)
    if not row:
        raise HTTPException(404, "账户不存在")
    if not row["api_key"]:
        raise HTTPException(409, "BreezeBlue API Key 尚未生成")
    try:
        saved = await breezeblue.save_preview(
            str(row["api_key"]),
            generated_voice_id=body.generated_voice_id,
            name=body.name,
            language_code=body.language_code,
            description=body.description,
            base_url=account_base_url(row),
        )
    except breezeblue.BreezeBlueError as exc:
        raise upstream_error(exc)
    try:
        await breezeblue_sync_account(int(row["id"]))
    except Exception:
        pass
    return {"ok": True, "saved": saved, "item": account_public(get_account_row(int(row["id"])), include_catalog=True)}


@app.delete("/api/accounts/{aid}/voice/{voice_id}")
async def remove_saved_voice(aid: int, voice_id: str, admin: str = Depends(get_admin)):
    """Drop a voice we just made, because the free plan only allows a few saved voices."""
    row = get_account_row(aid)
    if not row:
        raise HTTPException(404, "账户不存在")
    if not row["api_key"]:
        raise HTTPException(409, "BreezeBlue API Key 尚未生成")
    try:
        removed = await breezeblue.delete_voice(
            str(row["api_key"]), voice_id=voice_id, base_url=account_base_url(row)
        )
    except breezeblue.BreezeBlueError as exc:
        raise upstream_error(exc)
    try:
        await breezeblue_sync_account(int(row["id"]))
    except Exception:
        pass
    return {"ok": True, "removed": removed, "item": account_public(get_account_row(int(row["id"])), include_catalog=True)}


@app.delete("/api/accounts/{aid}")
async def delete_account(aid: int, admin: str = Depends(get_admin)):
    if not get_account_row(aid):
        raise HTTPException(404, "账户不存在")
    with db() as conn:
        conn.execute("DELETE FROM accounts WHERE id=?", (int(aid),))
    return {"ok": True}


@app.post("/api/accounts/{aid}/login")
async def login_account(aid: int, admin: str = Depends(get_admin)):
    return await breezeblue_auto_login(aid, create_key=False)


@app.post("/api/accounts/{aid}/sync")
async def sync_account_endpoint(aid: int, admin: str = Depends(get_admin)):
    if row_platform(get_account_row(aid)) != "breezeblue":
        return {"ok": True, "item": await relay_sync_account(aid)}
    return {"ok": True, "item": await breezeblue_sync_account(aid)}


@app.post("/api/accounts/{aid}/checkin")
async def checkin_account(aid: int, admin: str = Depends(get_admin)):
    row = get_account_row(aid)
    if not row:
        raise HTTPException(404, "账户不存在")
    return await breezeblue_claim_daily(aid, force=True)


@app.get("/api/accounts/{aid}/keys")
async def list_account_keys(aid: int, admin: str = Depends(get_admin)):
    row = get_account_row(aid)
    if not row:
        raise HTTPException(404, "账户不存在")
    response = await breezeblue_web_request(row, "GET", "/v1/api-keys")
    try:
        payload = response.json()
    except Exception:
        payload = {"detail": response.text[:500]}
    if response.status_code >= 400:
        raise HTTPException(502, f"读取 BreezeBlue Key 失败：{payload}")
    return {"ok": True, "items": payload}


@app.post("/api/accounts/{aid}/keys")
async def create_account_key(aid: int, body: Optional[KeyIn] = None, admin: str = Depends(get_admin)):
    body = body or KeyIn()
    result = await breezeblue_create_key_internal(aid, body.name, body.credit_limit)
    return {"ok": True, **result}


@app.get("/api/credits/ledger")
async def credits_ledger(admin: str = Depends(get_admin)):
    """Merge every BreezeBlue account's recent top-ups and charges.

    The developer API's ``/v1/balance`` already carries the exact ledger entries:
    ``topups`` says when credits were added (including daily claims) and ``charges``
    says which request consumed them. The manager only needs to fan out with each
    account's own API key and put the rows on one timeline.
    """
    with db() as conn:
        rows = conn.execute("SELECT * FROM accounts WHERE enabled=1 ORDER BY id").fetchall()
    targets = [row for row in rows if row_platform(row) == "breezeblue"]

    async def fetch(row):
        aid = int(row["id"])
        account = mask_email(str(row["email"] or ""))
        label = str(row["label"] or account or f"#{aid}")
        meta = {"id": aid, "label": label, "email": account, "credits": float(row["credits"] or 0)}
        key = str(row["api_key"] or "")
        if not key:
            return meta, [], {"account_id": aid, "account": account or label, "message": "还没创建 API Key，读不到上游积分流水"}
        try:
            response = await breezeblue.request(key, "GET", "/v1/balance", base_url=account_base_url(row))
            payload = response.json()
        except breezeblue.BreezeBlueError as exc:
            return meta, [], {"account_id": aid, "account": account or label, "message": str(exc)[:300]}
        except Exception as exc:  # noqa: BLE001
            return meta, [], {"account_id": aid, "account": account or label, "message": f"读取失败：{exc}"[:300]}
        if not isinstance(payload, dict):
            return meta, [], {"account_id": aid, "account": account or label, "message": "上游返回了无法识别的余额数据"}
        try:
            meta["credits"] = float(payload.get("balance") or meta["credits"])
        except (TypeError, ValueError):
            pass
        events = []
        for entry in payload.get("topups") or []:
            if not isinstance(entry, dict):
                continue
            try:
                amount = float(entry.get("amount") or 0)
            except (TypeError, ValueError):
                amount = 0.0
            events.append({
                "account_id": aid,
                "account": account or label,
                "kind": "topup",
                "amount": amount,
                "time": str(entry.get("created_at") or ""),
                "title": str(entry.get("description") or "积分入账"),
                "detail": str(entry.get("id") or ""),
                "status": None,
            })
        for entry in payload.get("charges") or []:
            if not isinstance(entry, dict):
                continue
            raw_amount = entry.get("amount")
            if raw_amount is None:
                raw_amount = float(entry.get("amount_millicredits") or 0) / 1000.0
            try:
                amount = abs(float(raw_amount or 0))
            except (TypeError, ValueError):
                amount = 0.0
            events.append({
                "account_id": aid,
                "account": account or label,
                "kind": "charge",
                "amount": -amount,
                "time": str(entry.get("created_at") or ""),
                "title": str(entry.get("action_code") or "积分消耗"),
                "detail": str(entry.get("endpoint") or ""),
                "status": entry.get("status"),
            })
        return meta, events, None

    results = await asyncio.gather(*(fetch(row) for row in targets)) if targets else []
    accounts = []
    items = []
    errors = []
    for meta, events, error in results:
        accounts.append(meta)
        items.extend(events)
        if error:
            errors.append(error)
    items.sort(key=lambda item: str(item.get("time") or ""), reverse=True)
    return {"ok": True, "fetched_at": now_iso(), "accounts": accounts, "items": items, "errors": errors}


@app.get("/api/logs")
async def get_logs(admin: str = Depends(get_admin)):
    with db() as conn:
        rows = conn.execute(
            """SELECT l.*, a.email AS account_email FROM checkin_logs l
               LEFT JOIN accounts a ON a.id=l.account_id ORDER BY l.id DESC LIMIT 50"""
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["account_email"] = mask_email(item.get("account_email") or "")
        item["success"] = str(item.get("status") or "") == "success"
        item["message"] = str(item.get("error") or ("已领取" if item["success"] else "失败"))
        items.append(item)
    return items


@app.post("/api/checkin/all")
async def checkin_all(admin: str = Depends(get_admin)):
    results = {"success": 0, "failed": 0, "items": []}
    with db() as conn:
        rows = conn.execute("SELECT id,email FROM accounts WHERE enabled=1 ORDER BY id").fetchall()
    for row in rows:
        try:
            res = await breezeblue_claim_daily(int(row["id"]), force=True)
            results["success"] += 1
            results["items"].append({"id": int(row["id"]), "email": mask_email(row["email"]), "ok": True, "already_claimed": bool(res.get("already_claimed"))})
        except Exception as exc:
            results["failed"] += 1
            results["items"].append({"id": int(row["id"]), "email": mask_email(row["email"]), "ok": False, "error": str(exc)[:200]})
    return results


@app.get("/api/stats")
async def get_stats(admin: str = Depends(get_admin)):
    today = local_date()
    with db() as conn:
        account_count = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        total_credits = conn.execute("SELECT COALESCE(SUM(credits),0) FROM accounts").fetchone()[0]
        today_checkins = conn.execute("SELECT COUNT(*) FROM checkin_logs WHERE status='success' AND ts LIKE ?", (f"{today}%",)).fetchone()[0]
    return {"account_count": int(account_count), "total_credits": float(total_credits), "today_checkins": int(today_checkins)}


class ConsoleIn(BaseModel):
    name: str | None = None
    url: str | None = None
    token: str | None = None
    enabled: bool | None = None


def console_public(row) -> dict:
    """One of the other backends we link to, shaped for the entry list."""
    return {
        "id": int(row["id"]),
        "name": str(row["name"] or ""),
        "url": str(row["url"] or ""),
        "enabled": bool(row["enabled"]),
        "carries_token": bool(str(row["token"] or "")),
        "auth_mode": "固定令牌" if str(row["token"] or "") else "共用口令的滚动票",
    }


@app.get("/api/consoles")
async def list_consoles(admin: str = Depends(get_admin)):
    with db() as conn:
        rows = conn.execute("SELECT * FROM consoles ORDER BY id").fetchall()
    return {"ok": True, "items": [console_public(r) for r in rows]}


@app.post("/api/consoles")
async def add_console(body: ConsoleIn, admin: str = Depends(get_admin)):
    url = str(body.url or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="地址得是 http(s):// 开头")
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO consoles(name,url,token,enabled,created_at) VALUES(?,?,?,?,?)",
            (str(body.name or "").strip()[:120] or "另一个后台", url, (body.token or "").strip(),
             1 if body.enabled is not False else 0, now_iso()))
        cid = int(cur.lastrowid or conn.execute("SELECT MAX(id) AS id FROM consoles").fetchone()["id"])
        row = conn.execute("SELECT * FROM consoles WHERE id=?", (cid,)).fetchone()
    return {"ok": True, "item": console_public(row)}


@app.patch("/api/consoles/{cid}")
async def patch_console(cid: int, body: ConsoleIn, admin: str = Depends(get_admin)):
    fields, values = [], []
    for name in ("name", "url", "token", "enabled"):
        value = getattr(body, name)
        if value is not None:
            fields.append(f"{name}=?")
            values.append(int(value) if name == "enabled" else str(value).strip().rstrip("/") if name == "url" else str(value).strip())
    if not fields:
        raise HTTPException(status_code=400, detail="没说要改什么")
    values.append(cid)
    with db() as conn:
        cur = conn.execute(f"UPDATE consoles SET {', '.join(fields)} WHERE id=?", tuple(values))
        if not cur.rowcount:
            raise HTTPException(status_code=404, detail="没有这个后台")
        row = conn.execute("SELECT * FROM consoles WHERE id=?", (cid,)).fetchone()
    return {"ok": True, "item": console_public(row)}


@app.get("/api/consoles/{cid}/open")
async def open_console(cid: int, admin: str = Depends(get_admin)):
    """The link to hand the browser: the other console, already carrying its token.

    Landing there straight still asks for a login; coming from our console rides
    on a ticket, so nobody has to authenticate twice. That ticket is the entry's
    own stored token when it has one, otherwise the rolling one both sides can
    derive from the shared secret.
    """
    with db() as conn:
        row = conn.execute("SELECT * FROM consoles WHERE id=?", (cid,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="没有这个后台")
    token = str(row["token"] or "").strip() or handoff_ticket()
    return {"ok": True, "url": str(row["url"]) + (f"/?t={token}" if token else "/")}


@app.delete("/api/consoles/{cid}")
async def remove_console(cid: int, admin: str = Depends(get_admin)):
    with db() as conn:
        cur = conn.execute("DELETE FROM consoles WHERE id=?", (cid,))
    if not cur.rowcount:
        raise HTTPException(status_code=404, detail="没有这个后台")
    return {"ok": True}


@app.get("/api/backup")
async def get_backup(admin: str = Depends(get_admin)):
    """Show where account data actually lives between redeploys."""
    listed: list = []
    error = ""
    if snapshot.enabled():
        try:
            listed = await s3_list_snapshots()
        except Exception as exc:
            error = str(exc)[:200]
    return {
        "database": storage.backend,
        "database_note": storage.note,
        "snapshots_to": "对象存储 (S3 兼容)" if snapshot.enabled() else "未配置",
        "config": snapshot.public_config(),
        "snapshots": listed,
        "error": error,
    }


@app.post("/api/backup/run")
async def run_backup_now(admin: str = Depends(get_admin)):
    result = await snapshot.snapshot(DB_PATH)
    return {"ok": bool(result.get("ok")), "config": snapshot.public_config(), "result": result}


async def s3_list_snapshots() -> list:
    listed = await s3.s3_list_objects(snapshot.config(), snapshot.SNAPSHOT_PREFIX)
    return sorted(listed, key=lambda item: item["key"])[-10:][::-1]


def requested_model(body: bytes) -> str:
    """The model a call names, wherever this channel happens to put it."""
    try:
        payload = json.loads(body.decode("utf-8", "replace")) if body else None
    except Exception:
        return ""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("model") or payload.get("model_id") or "").strip()


def key_public(row, usage: dict) -> dict:
    limits = access.limits_of(row)
    return {
        "id": int(row["id"]),
        "name": str(row["name"] or ""),
        "key_masked": mask_secret(str(row["key"] or "")),
        "enabled": bool(row["enabled"]),
        "platforms": access.parse_list(row["platforms"]),
        "allowed_models": access.parse_list(row["allowed_models"]),
        "quota_preset": str(row["quota_preset"] or ""),
        "preset_label": access.QUOTA_PRESET_LABELS.get(str(row["quota_preset"] or ""), "自定义"),
        "rpm_limit": limits["rpm"],
        "daily_request_limit": limits["daily_requests"],
        "daily_token_limit": limits["daily_tokens"],
        "weekly_token_limit": limits["weekly_tokens"],
        "created_at": str(row["created_at"] or ""),
        "usage": usage,
    }


def key_usage_window(key_id: int) -> dict:
    """What this key has spent today and this week, straight from the call log."""
    now = datetime.now(LOCAL_TZ)
    monday = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
    with db() as conn:
        today = conn.execute("SELECT COUNT(*) c, COALESCE(SUM(tokens),0) t FROM relay_usage WHERE key_id=? AND ts LIKE ?",
                            (int(key_id), now.strftime("%Y-%m-%d") + "%")).fetchone()
        week = conn.execute("SELECT COUNT(*) c, COALESCE(SUM(tokens),0) t FROM relay_usage WHERE key_id=? AND ts>=?",
                           (int(key_id), monday)).fetchone()
    return {"today_requests": int(today["c"] or 0), "today_tokens": int(today["t"] or 0),
            "week_requests": int(week["c"] or 0), "week_tokens": int(week["t"] or 0)}


def record_relay_usage(scope: dict, row, path: str, model: str, tokens: int, status: int) -> None:
    """One row per forwarded call, which is what the ceilings are measured against."""
    with db() as conn:
        conn.execute(
            """INSERT INTO relay_usage(key_id,account_id,platform,model,kind,path,tokens,status,ts)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (int(scope["row"]["id"]), int(row["id"]), row_platform(row), str(model or "")[:160],
             access.relay_path_kind(path, model), str(path)[:300], int(tokens or 0), int(status), now_iso()),
        )


@app.get("/api/relay-keys")
async def list_relay_keys(admin: str = Depends(get_admin)):
    with db() as conn:
        rows = conn.execute("SELECT * FROM relay_keys ORDER BY id").fetchall()
    return {"ok": True, "items": [key_public(r, key_usage_window(int(r["id"]))) for r in rows],
            "presets": [{"id": k, "label": v, "limits": list(access.QUOTA_PRESETS[k])}
                        for k, v in access.QUOTA_PRESET_LABELS.items() if k != "custom"],
            "channels": [{"id": k, "label": v} for k, v in PLATFORM_LABELS.items()]}


@app.post("/api/relay-keys")
async def create_relay_key(body: RelayKeyIn, request: Request, admin: str = Depends(get_admin)):
    preset = (body.quota_preset or "unlimited").strip()
    if preset in access.QUOTA_PRESETS:
        pdt, pwt, pdr = access.QUOTA_PRESETS[preset]
        # The preset is the default; anything the admin typed outright wins.
        dt = body.daily_token_limit or pdt
        wt = body.weekly_token_limit or pwt
        dr = body.daily_request_limit or pdr
    else:
        dt, wt, dr = body.daily_token_limit, body.weekly_token_limit, body.daily_request_limit
    key = "rk-" + secrets.token_urlsafe(24)
    with db() as conn:
        conn.execute(
            """INSERT INTO relay_keys(name,key,enabled,platforms,allowed_models,quota_preset,rpm_limit,
                   daily_request_limit,daily_token_limit,weekly_token_limit,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (body.name.strip()[:120] or "我的中转 Key", key, 1,
             access.dumps_list(body.platforms), access.dumps_list(body.allowed_models),
             preset or "custom", max(0, int(body.rpm_limit or 0)), max(0, int(dr)),
             max(0, int(dt)), max(0, int(wt)), now_iso()),
        )
    with db() as conn:
        row = conn.execute("SELECT * FROM relay_keys WHERE key=?", (key,)).fetchone()
    return {"ok": True, "key": key, "base_url": public_origin(request) + "/v1",
            "item": key_public(row, key_usage_window(int(row["id"])))}


@app.put("/api/relay-keys/{kid}")
async def update_relay_key(kid: int, body: RelayKeyPatch, admin: str = Depends(get_admin)):
    with db() as conn:
        row = conn.execute("SELECT * FROM relay_keys WHERE id=?", (int(kid),)).fetchone()
        if not row:
            raise HTTPException(404, "这把 Key 不存在")
        limits = access.limits_of(row)
        preset = body.quota_preset or str(row["quota_preset"] or "custom")
        dt = body.daily_token_limit if body.daily_token_limit is not None else limits["daily_tokens"]
        wt = body.weekly_token_limit if body.weekly_token_limit is not None else limits["weekly_tokens"]
        dr = body.daily_request_limit if body.daily_request_limit is not None else limits["daily_requests"]
        rpm = body.rpm_limit if body.rpm_limit is not None else limits["rpm"]
        models = access.dumps_list(body.allowed_models) if body.allowed_models is not None else str(row["allowed_models"] or "[]")
        conn.execute(
            """UPDATE relay_keys SET enabled=?,quota_preset=?,rpm_limit=?,daily_request_limit=?,
                   daily_token_limit=?,weekly_token_limit=?,allowed_models=?,created_at=created_at
               WHERE id=?""",
            (int(row["enabled"]) if body.enabled is None else int(body.enabled), preset, max(0, int(rpm)),
             max(0, int(dr)), max(0, int(dt)), max(0, int(wt)), models, int(kid)),
        )
        row = conn.execute("SELECT * FROM relay_keys WHERE id=?", (int(kid),)).fetchone()
    return {"ok": True, "item": key_public(row, key_usage_window(int(kid)))}


@app.delete("/api/relay-keys/{kid}")
async def delete_relay_key(kid: int, admin: str = Depends(get_admin)):
    with db() as conn:
        conn.execute("DELETE FROM relay_keys WHERE id=?", (int(kid),))
    return {"ok": True}


def public_origin(request: Request) -> str:
    """The address to hand the caller, with the scheme the proxy saw, not the one
    the container was addressed with."""
    proto = str(request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    host = request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}"


def relay_caller(request: Request) -> dict:
    """Who is calling: an admin session, one of the keys we issue, or an account itself.

    Accepting the account's own upstream key is what makes "call it from my own
    machine" work: local tools keep sending xi-api-key and only change base_url.
    A key we issue carries its own scope, which is checked before anything leaves.
    """
    bearer = str(request.headers.get("Authorization") or "").replace("Bearer ", "").strip()
    credential = str(request.headers.get("xi-api-key") or "").strip() or bearer
    if not credential:
        raise HTTPException(401, "缺少凭证：带上后台给你的这个 /v1 地址对应的 Key")
    with db() as conn:
        session = conn.execute("SELECT username FROM sessions WHERE token=? AND expires_at>?", (credential, time.time())).fetchone()
    if session:
        return {"kind": "session", "account": None, "scope": None}
    with db() as conn:
        relay_key = conn.execute("SELECT * FROM relay_keys WHERE key=? AND enabled=1", (credential,)).fetchone()
    if relay_key:
        return {"kind": "key", "account": None, "scope": {
            "row": relay_key,
            "platforms": access.parse_list(relay_key["platforms"]),
            "allowed_models": access.parse_list(relay_key["allowed_models"]),
            "limits": access.limits_of(relay_key),
        }}
    with db() as conn:
        account = conn.execute("SELECT * FROM accounts WHERE api_key=? AND enabled=1", (credential,)).fetchone()
    if account:
        return {"kind": "account", "account": account, "scope": None}
    raise HTTPException(401, "凭证无效：既不是后台会话，也不是后台发出去的 Key")


def pick_rows(request: Request, caller: dict, model: str = "") -> list:
    """The upstream rows a caller may use, narrowed by an explicit pin, the channels
    the key is allowed on, and the model the request names.

    A scoped key names a model, not a row: when one channel holds several rows, the
    ones whose catalogue actually carry that model are the ones it meant.
    """
    if caller["kind"] == "account":
        return [caller["account"]]
    scope = caller.get("scope") or {}
    channels = scope.get("platforms") or []
    names = "/".join(PLATFORM_LABELS.get(p, p) for p in channels)
    value = request.headers.get("X-BreezeBlue-Account") or request.query_params.get("account_id") or ""
    if value:
        row = get_account_row(int(value))
        if not row:
            raise HTTPException(404, "要找的账户不在这个后台里")
        if channels and row_platform(row) not in channels:
            raise HTTPException(403, f"这把 Key 只允许走 {names}，用不到 {PLATFORM_LABELS.get(row_platform(row), '这个渠道')}")
        return [row]
    with db() as conn:
        rows = conn.execute("SELECT * FROM accounts WHERE enabled=1 ORDER BY id").fetchall()
    if channels:
        rows = [r for r in rows if row_platform(r) in channels]
    if len(rows) > 1 and model:
        named = [r for r in rows if any(
            access.model_matches(model, [str(m.get("model_id") or m.get("id") or "")])
            for m in json_load(r["models_json"], []) if isinstance(m, dict))]
        if named:
            rows = named
    if not rows:
        raise HTTPException(404, f"还没有 {names} 这个渠道的账户" if channels else "还没有添加任何账户或中转上游")
    return rows


def catalog_of(rows: list) -> list[dict]:
    """The models these rows expose, deduplicated and tagged with their channel."""
    seen: dict[str, dict] = {}
    for row in rows:
        label = PLATFORM_LABELS.get(row_platform(row), "上游")
        for entry in json_load(row["models_json"], []):
            if isinstance(entry, dict) and entry.get("model_id"):
                seen.setdefault(str(entry["model_id"]), dict(entry, channel=label))
    return list(seen.values())


@app.api_route("/v1/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def relay_v1(rest: str, request: Request):
    body = await request.body()
    caller = relay_caller(request)
    model = requested_model(body)
    scope = caller.get("scope") or {}
    allowed_models = scope.get("allowed_models") or []
    rows = pick_rows(request, caller, model)
    # "What can this key call?" is a question we can answer ourselves: listing straight
    # from the rows in front of us means a key never sees a model it would be refused.
    if request.method == "GET" and rest.strip("/").lower() == "models":
        return JSONResponse({"object": "list", "data": [
            {"id": str(m["model_id"]), "object": "model",
             "name": str(m.get("name") or m["model_id"]), "owned_by": str(m.get("channel") or "api")}
            for m in access.filter_models(catalog_of(rows), allowed_models)]})
    if len(rows) > 1:
        raise HTTPException(400, f"有 {len(rows)} 个上游都提供 {model}，请在请求里带上 account_id 指定一个"
                                if model else f"这个渠道有 {len(rows)} 个上游，请带上 account_id 或写明 model")
    row = rows[0]
    platform = row_platform(row)
    label = PLATFORM_LABELS.get(platform, "上游")
    if allowed_models and not access.model_matches(model, allowed_models):
        raise HTTPException(403, f"这把 Key 不允许调用模型 {model or '(请求里没写 model)'}")
    if platform == "breezeblue" and not row["api_key"]:
        try:
            await breezeblue_auto_login(int(row["id"]), create_key=True)
        except Exception as exc:
            return JSONResponse({"detail": f"账户尚未生成可用 API Key：{exc}"}, status_code=409)
    row = get_account_row(int(row["id"]))
    if not row:
        raise HTTPException(404, f"{label} 账户不存在")
    # Pass the caller's own headers through untouched, and only swap in the credential
    # we hold on their behalf: an admin session token is meaningless upstream, and each
    # site is signed the way it expects. BreezeBlue reads xi-api-key, every
    # OpenAI-shaped site just wants a bearer token.
    upstream_headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_HEADERS}
    key = str(row["api_key"] or "")
    if not key and platform == "breezeblue":
        raise HTTPException(409, "BreezeBlue API Key 尚未生成")
    # An admin session token and one of our own scoped keys both mean the same thing
    # here: what travels upstream is the channel's credential, never the caller's.
    if key and caller["kind"] in ("session", "key"):
        upstream_headers = {k: v for k, v in upstream_headers.items()
                           if k.lower() not in ("xi-api-key", "authorization")}
        if platform == "breezeblue":
            upstream_headers["xi-api-key"] = key
        upstream_headers["authorization"] = f"Bearer {key}"
    query = [(k, v) for k, v in request.query_params.multi_items() if k != "account_id"]
    # Ceilings are checked before anything leaves, so a spent key never spends more.
    if scope:
        limits = scope.get("limits") or {}
        usage = key_usage_window(int(scope["row"]["id"]))
        spent = access.quota_exceeded(limits, usage)
        if spent:
            raise HTTPException(429, spent)
        if not access.rate_ok(f"rk:{scope['row']['id']}", int(limits.get("rpm") or 0)):
            raise HTTPException(429, f"这把 Key 太快了，限 {limits['rpm']} 次/分钟")
    client = make_client()
    try:
        req = client.build_request(request.method, upstream_origin(row) + request.url.path, headers=upstream_headers, params=query, content=body)
        upstream = await client.send(req, stream=True)
    except breezeblue.BreezeBlueError as exc:
        await client.aclose()
        return JSONResponse({"detail": str(exc)}, status_code=exc.status_code or 502)
    except httpx.HTTPError as exc:
        await client.aclose()
        return JSONResponse({"detail": f"无法连接 {label}：{exc}"}, status_code=502)

    response_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in HOP_HEADERS}

    async def stream_body():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    with db() as conn:
        conn.execute("UPDATE accounts SET last_used_at=?,updated_at=? WHERE id=?", (now_iso(), now_iso(), int(row["id"])))
    ctype = str(upstream.headers.get("content-type", "application/json"))
    if caller["kind"] == "key" or "json" in ctype.lower():
        # JSON answers are read in full: that is what lets us count the tokens the
        # upstream says it spent, and httpx hands back already decompressed bytes.
        raw = await upstream.aread()
        await upstream.aclose()
        await client.aclose()
        if caller["kind"] == "key":
            record_relay_usage(scope, row, request.url.path, model,
                               access.tokens_in_body(ctype, raw), int(upstream.status_code))
        return Response(content=raw, status_code=upstream.status_code, headers=response_headers, media_type=ctype)
    if caller["kind"] == "key":
        record_relay_usage(scope, row, request.url.path, model, 0, int(upstream.status_code))
    return StreamingResponse(stream_body(), status_code=upstream.status_code, headers=response_headers, media_type=ctype)


@app.get("/")
async def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))
