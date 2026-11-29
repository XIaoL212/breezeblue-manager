"""Check the running manager end to end.

    py check_live.py            # read-only health sweep
    py check_live.py --checkin  # also claim today's credits

It prints exactly what the user cares about: whether accounts survived the last
redeploy, their credits, whether today's credits were claimed, the API key, and
whether the relay reaches BreezeBlue.
"""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request

BASE = os.environ.get("APP_URL", "https://breezeblue-manager.orkestr.run")
ADMIN_USER = os.environ.get("BREEZEBLUE_ADMIN_USER", "XIaoL")
ADMIN_PASSWORD = os.environ.get("BREEZEBLUE_ADMIN_PASSWORD", "55588800qq")


def call(method: str, path: str, body=None, token: str = "", retries: int = 5):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(body).encode() if body is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return response.status, json.loads(response.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as exc:
            # A scale-to-wake app answers 503 until it is up again.
            if exc.code in (404, 503) and attempt < retries - 1:
                print(f"  服务唤醒中（HTTP {exc.code}），重试 {attempt + 2}/{retries} ...", flush=True)
                time.sleep(6)
                continue
            return exc.code, exc.read().decode("utf-8", "replace")[:300]
        except Exception as exc:  # DNS, TLS, offline
            return 0, f"{type(exc).__name__}: {exc}"
    return 0, "unreachable"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkin", action="store_true", help="claim today's credits before reporting")
    args = parser.parse_args()

    status, data = call("POST", "/api/login", {"username": ADMIN_USER, "password": ADMIN_PASSWORD})
    if status != 200:
        print(f"登录失败 HTTP {status}: {str(data)[:200]}")
        return 1
    token = data["token"]
    print(f"登录成功（{data['username']}）")

    status, backup = call("GET", "/api/backup", token=token)
    if status == 200:
        print(f"数据后端：{backup.get('database')}  ← {str(backup.get('database_note'))[:120]}")
        snaps = backup.get("snapshots") or []
        print(f"快照：{backup.get('snapshots_to')}，共 {len(snaps)} 份"
              + (f"，最新 {str(snaps[0].get('key')).split('/')[-1]}（{int(snaps[0].get('size', 0)) / 1024:.0f} KB，{snaps[0].get('last_modified')}）" if snaps else ""))

    if args.checkin:
        status, done = call("POST", "/api/checkin/all", {}, token)
        if status == 200:
            print(f"全部签到：成功 {done.get('success')}，失败 {done.get('failed')}")

    status, accounts = call("GET", "/api/accounts", token=token)
    if status != 200 or not isinstance(accounts, list):
        print(f"读取账户失败 HTTP {status}: {str(accounts)[:200]}")
        return 1
    print(f"账户 {len(accounts)} 个（能列出来就说明数据没随重新部署丢失）：")
    for a in accounts:
        print(f"  #{a['id']} {a['email']}  积分 {a['credits']:.1f}  "
              f"{'今日已签到' if a['checked_in_today'] else '今日未签到'}  "
              f"Key {'已创建 ' + a['api_key_masked'] if a['has_api_key'] else '未创建'}"
              + (f"  上次 {a['last_checkin_at'][:19]} 奖励 {a['last_reward']}" if a["last_checkin_at"] else ""))
        if a.get("last_error"):
            print(f"      最近错误：{a['last_error'][:160]}")

    if accounts:
        status, relay = call("GET", "/v1/balance?account_id=1", token=token)
        balance = relay.get("balance") if isinstance(relay, dict) else None
        print(f"中转 /v1/balance：HTTP {status}" + (f"，BreezeBlue 实时余额 {balance}" if balance is not None else f"，{str(relay)[:160]}"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
