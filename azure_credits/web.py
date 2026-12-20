"""Password gate shared by the standalone Azure viewer and the report UI."""

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections import deque
from datetime import UTC, datetime, timedelta, timezone
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs

from azure.core.exceptions import AzureError

BASE = "/api/usage/credits"
COOKIE = "__Host-xpilotcredit"
FAILED = {}
GUARD = Lock()
LOGIN = """<!doctype html><html lang="zh-CN"><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>访问赠金报告 · X-Pilot</title><style>
*{box-sizing:border-box}body{margin:0;background:#eff4f6;color:#112e36;display:grid;place-items:center;min-height:100dvh;font:15px system-ui}
form{background:white;padding:clamp(24px,6vw,48px);width:min(440px,92vw);border:1px solid #dbe5e7;border-radius:16px;box-shadow:0 18px 60px #1532420a}
b{color:#007166;letter-spacing:.12em}h1{font-size:26px;margin:24px 0}label{display:block;color:#526970}
input,button{font:inherit;width:100%;border:1px solid #9eafb4;border-radius:8px;padding:13px;margin-top:10px}button{background:#00695e;color:white;cursor:pointer;border:none;margin-top:20px}button:hover{background:#004f47}p{color:#a1331e}
</style><form method=post action="/api/usage/credits/login"><b>X-PILOT / AZURE</b><h1>创业赠金监控中心</h1>
<label>报告专用密码<input name=password type=password required maxlength=128 autocomplete=current-password></label><p role=alert>!error!</p><button>查看报告 →</button></form></html>"""


def make_hash(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    return (
        salt
        + ":"
        + hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt), 600000
        ).hex()
    )


def signature(value, key):
    return hmac.new(key.encode(), value.encode(), "sha256").hexdigest()


def valid(cookie, key):
    try:
        items = SimpleCookie(cookie)
        timestamp, mac = items[COOKIE].value.split(".")
        return 0 < int(timestamp) - time.time() <= 43200 and hmac.compare_digest(
            mac, signature(timestamp, key)
        )
    except (CookieError, KeyError, ValueError, TypeError):
        return False


def handle(method, path, headers, body, read):
    path = (path or "").strip("/")
    nonce = secrets.token_hex(16)
    h = {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "private, no-store, max-age=0",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Strict-Transport-Security": "max-age=31536000",
        "X-Robots-Tag": "noindex, nofollow",
        "Content-Security-Policy": f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    }
    password = os.getenv("CREDIT_PASSWORD_HASH", "")
    key = os.getenv("CREDIT_SESSION_KEY", "")
    if len(key) < 32 or not re.fullmatch("[a-f0-9]{32}:[a-f0-9]{64}", password):
        return 503, h, "报告尚未配置访问凭据"
    if headers.get("sec-fetch-site") == "cross-site" and method == "POST":
        return 403, h, "Forbidden"
    if method == "POST" and path in ("login", "logout"):
        value = ""
        if path == "login":
            ip = headers.get("x-forwarded-for", "local").split(",")[-1].strip()[:80]
            with GUARD:
                if len(FAILED) > 2048:
                    FAILED.pop(next(iter(FAILED)))
                attempts = FAILED.setdefault(ip, deque(maxlen=8))
                if len(attempts) >= 8 and attempts[0] > time.time() - 300:
                    return 429, h, LOGIN.replace("!error!", "请在五分钟后重试")
                attempts.append(time.time())
            if len(body) > 1024:
                return 413, h, "请求过长"
            entered = parse_qs(body.decode("utf8", "replace")).get("password", [""])[0]
            if not hmac.compare_digest(
                make_hash(entered, password.split(":")[0]), password
            ):
                return 401, h, LOGIN.replace("!error!", "密码错误，请重新输入")
            with GUARD:
                FAILED.pop(ip, None)
            expiry = str(int(time.time()) + 43200)
            value = expiry + "." + signature(expiry, key)
        h["Set-Cookie"] = (
            f"{COOKIE}={value}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age={43200 if value else 0}"
        )
        h["Location"] = BASE
        return 303, h, ""
    if method != "GET":
        return 405, h, ""
    if not valid(headers.get("cookie", ""), key):
        return 401, h, LOGIN.replace("!error!", "")
    if path not in ("", "history", "status") and not re.fullmatch(
        r"report/\d{4}-\d{2}-\d{2}", path
    ):
        return 404, h, "Not found"
    now = datetime.now(UTC)
    try:
        status = read("status") or {}
        if status.get("success"):
            status["stale"] = (
                now - datetime.fromisoformat(status["success"])
            ).total_seconds() > 108000
        if path == "status":
            h["Content-Type"] = "application/json; charset=utf-8"
            return 200, h, json.dumps(status, ensure_ascii=False)
        archive = path.startswith("report/")
        data = read("history/" + path[7:] if archive else "latest")
        if archive and not data:
            latest = read("latest") or {}
            if path[7:] in latest.get("days", {}):
                data = latest
                data["backfill"] = path[7:]
    except (AzureError, OSError, ValueError):
        return 503, h, "报告暂时无法读取，请稍后重试"
    if not data:
        return 404, h, "该日暂无报告"
    today = now.astimezone(timezone(timedelta(hours=8)))
    nxt = min(
        d
        for t in (today, today + timedelta(days=1))
        for hour, minute in ((9, 10), (18, 0), (23, 0))
        if (d := t.replace(hour=hour, minute=minute, second=0, microsecond=0)) > today
    )
    data.update(
        view=path,
        status=status,
        next=nxt.strftime("%m-%d %H:%M"),
        stale=(now - datetime.fromisoformat(data["timestamp"])).total_seconds() > 108000
        and not archive,
    )
    content = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace(
        "<", "\\u003c"
    )
    template = Path(__file__).with_name("report.html").read_text("utf-8")
    return 200, h, template.replace("__NONCE__", nonce).replace("__DATA__", content)
