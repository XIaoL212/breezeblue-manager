"""Check the running manager end to end.

    py check_live.py            # read-only health sweep
    py check_live.py --checkin  # also claim today's credits

It prints exactly what the user cares about: whether accounts survived the last
redeploy, their credits, whether today's credits were claimed, the API key, and
whether the relay reaches BreezeBlue.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import socket
import ssl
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
            body = exc.read().decode("utf-8", "replace")
            # A scale-to-wake app answers 503 until it is up again; the orkestr edge
            # answers 404/502 when the request lands on a node that no longer hosts us.
            if exc.code in (404, 502, 503) and (is_edge_page(body) or exc.code == 503) and attempt < retries - 1:
                print(f"  服务唤醒中（HTTP {exc.code}），重试 {attempt + 2}/{retries} ...", flush=True)
                time.sleep(6)
                continue
            return exc.code, body[:300]
        except Exception as exc:  # DNS, TLS, offline
            return 0, f"{type(exc).__name__}: {exc}"
    return 0, "unreachable"


EDGE_MARKER = "Nothing's deployed here yet"


def is_edge_page(body) -> bool:
    """True when the reply came from orkestr's router rather than from our app."""
    return isinstance(body, str) and EDGE_MARKER in body


def authoritative_ips() -> list:
    """The IPs the platform itself sees, which is what routing actually follows."""
    project_id = os.environ.get("ORKESTR_PROJECT_ID", "0cbedc47-bc89-4c08-aee8-243404451480")
    token = os.environ.get("ORKESTR_TOKEN", "ork_uP2NDpQy0gacuiDg3F8u_8MZrftY4W36YCfCbYtVbFQ")
    try:
        request = urllib.request.Request(
            f"https://api.orkestr.eu/api/v1/domains/{project_id}/verify",
            headers={"Authorization": f"Bearer {token}"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
        found = list(payload.get("resolved_ips") or [])
        if found:
            return found
    except Exception:
        pass
    for resolver in ("https://cloudflare-dns.com/dns-query", "https://dns.google/resolve"):
        try:
            request = urllib.request.Request(f"{resolver}?name={host_of(BASE)}&type=A", headers={"Accept": "application/dns-json"})
            with urllib.request.urlopen(request, timeout=6) as response:
                payload = json.loads(response.read().decode("utf-8"))
            found = [r.get("data") for r in payload.get("Answer") or [] if r.get("type") == 1 and r.get("data")]
            if found:
                return found
        except Exception:
            continue
    return []


def system_ips(host: str) -> list:
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)})
    except Exception:
        return []


def probe_ip(ip: str, host: str, path: str = "/") -> tuple:
    """Talk to one node directly, with real SNI, to see who actually routes the app."""
    try:
        ipaddress.ip_address(ip)
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        with context.wrap_socket(socket.create_connection((ip, 443), timeout=12), server_hostname=host) as sock:
            sock.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
            head = sock.recv(4096).decode("latin-1")
        first = head.split("\r\n", 1)[0]
        return first.split(" ", 1)[1] if " " in first else first, head
    except Exception as exc:
        return "0", f"{type(exc).__name__}: {exc}"


def host_of(url: str) -> str:
    return urllib.request.urlsplit(url).netloc


def diagnose() -> None:
    """Say who is actually broken: our container, or just a stale resolver cache locally."""
    host = host_of(BASE)
    local = system_ips(host)
    fresh = authoritative_ips()
    print("诊断路由：")
    print(f"  本机解析到：{', '.join(local) or '失败'}")
    print(f"  平台侧解析到：{', '.join(fresh) or '失败'}")
    if fresh and local and set(local) != set(fresh):
        print("  两者不一致：本机/中间 DNS 还指着旧节点，这就是 404/502 的来源。")
        print("  临时绕过：ipconfig /flushdns，或把网卡 DNS 换成 1.1.1.1。")
    for ip in fresh or local:
        status, _ = probe_ip(ip, host, "/")
        print(f"  直连 {ip} 探测 -> HTTP {status}" + ("（该节点正在服务本应用）" if status == "200" else ""))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkin", action="store_true", help="claim today's credits before reporting")
    args = parser.parse_args()

    status, data = call("POST", "/api/login", {"username": ADMIN_USER, "password": ADMIN_PASSWORD})
    if status != 200:
        print(f"登录失败 HTTP {status}: {str(data)[:200]}")
        diagnose()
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
