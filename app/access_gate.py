"""独立外层访问口令锁（应用层 Access Gate）。

当环境变量 REMOTE_ACCESS_PASSWORD 非空时生效：
  - 作为最外层 HTTP 中间件拦截除 GET /api/health、GET /gate、POST /api/gate/login、
    GET /api/gate/status 之外的所有路径，防止公网扫描器触发任何 12306 请求；
  - 验证通过后下发无状态 HMAC-SHA256 签名 Cookie `gate_token`（30 天有效，修改口令后立即失效）；
  - 内置有界单 IP 失败计数与防爆破锁定（连错 5 次锁 15 分钟返回 429 + Retry-After）；
  - 严格校验回跳地址 next，仅允许站内相对路径，防止开放重定向。
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import math
import re
import secrets
import threading
import time
from collections import OrderedDict
from urllib.parse import quote, unquote, urlsplit

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from . import config as cfg
from . import owner_store, whitelist_store
from .auth import is_https_request, issue_owner_session_cookie, web_cookie_options

log = logging.getLogger("train.access_gate")

GATE_COOKIE = "gate_token"
GATE_TTL_SECONDS = 30 * 24 * 3600
MAX_FAIL_ATTEMPTS = 5
LOCKOUT_SECONDS = 15 * 60
MAX_RATE_LIMIT_IPS = 4096

HIDDEN_DOC_PATHS = frozenset({
    "/docs",
    "/redoc",
    "/openapi.json",
    "/docs/oauth2-redirect",
})

PUBLIC_ALLOWLIST = frozenset({
    ("GET", "/api/health"),
    ("GET", "/gate"),
    ("POST", "/api/gate/login"),
    ("GET", "/api/gate/status"),
})

_NON_HTML_EXTENSIONS = (
    ".js", ".mjs", ".css", ".png", ".jpg", ".jpeg", ".gif", ".svg",
    ".ico", ".webp", ".woff", ".woff2", ".ttf", ".eot", ".map",
    ".json", ".txt", ".xml",
)

SECURITY_HEADERS = (
    ("X-Frame-Options", "DENY"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "strict-origin-when-cross-origin"),
)

_ASCII_DIGITS_RE = re.compile(r"^[0-9]{1,16}\Z")
_HEX_NONCE_RE = re.compile(r"^[0-9a-fA-F]{1,64}\Z")
_HEX_SIG_RE = re.compile(r"^[0-9a-f]{64}\Z")

_rate_lock = threading.Lock()
_rate_records: OrderedDict[str, dict] = OrderedDict()

router = APIRouter()


class GateLoginBody(BaseModel):
    password: str = ""
    next: str | None = None


def is_enabled() -> bool:
    return bool(cfg.REMOTE_ACCESS_PASSWORD)


def _now_mono() -> float:
    return time.monotonic()


def _now_wall() -> float:
    return time.time()


def apply_security_headers(response: Response) -> Response:
    for name, value in SECURITY_HEADERS:
        response.headers.setdefault(name, value)
    return response


def get_client_ip(request: Request) -> str:
    """获取用于防爆破限流的客户端 IP。

    仅在直连对端是本机回环代理（如群晖本机 Nginx）时采信转发头；
    并且取 X-Forwarded-For 最右侧条目（由受信任反代追加），防止客户端伪造头部绕过限流。
    """
    peer = (request.client.host if request.client and request.client.host else "").strip()
    if peer in ("127.0.0.1", "::1", "localhost"):
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                return parts[-1][:64]
        xri = (request.headers.get("x-real-ip") or "").strip()
        if xri:
            return xri[:64]
    return (peer or "unknown")[:64]


def _is_hidden_doc_path(path: str) -> bool:
    normalized = path.rstrip("/") or "/"
    return normalized in HIDDEN_DOC_PATHS


def sanitize_next_path(raw: str | None) -> str:
    """仅允许站内安全相对路径，阻止外部域名跳转、协议跳转、反斜杠绕过与控制字符注入。"""
    if not isinstance(raw, str):
        return "/"
    val = raw.strip()
    if not val or len(val) > 512:
        return "/"
    if not val.startswith("/") or val.startswith("//") or "\\" in val:
        return "/"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
        return "/"
    decoded = unquote(val)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded) or "\\" in decoded:
        return "/"
    parsed = urlsplit(val)
    if parsed.scheme or parsed.netloc:
        return "/"
    path = parsed.path or "/"
    if not path.startswith("/") or path.startswith("//"):
        return "/"
    normalized_path = path.rstrip("/") or "/"
    if (
        normalized_path == "/gate"
        or path.startswith("/gate/")
        or normalized_path == "/api"
        or path.startswith("/api/")
        or _is_hidden_doc_path(path)
    ):
        return "/"
    return f"{path}?{parsed.query}" if parsed.query else path


def _signing_key(password: str) -> bytes:
    return hashlib.sha256(f"train-access-gate-v1:{password}".encode("utf-8")).digest()


def _password_matches(submitted: str, expected: str) -> bool:
    if not expected:
        return False
    a = hashlib.sha256(submitted.encode("utf-8")).digest()
    b = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(a, b)


def issue_gate_token(*, now: float | None = None) -> str:
    password = cfg.REMOTE_ACCESS_PASSWORD
    if not password:
        raise ValueError("REMOTE_ACCESS_PASSWORD 未配置")
    issued = int(_now_wall() if now is None else now)
    exp = issued + GATE_TTL_SECONDS
    nonce = secrets.token_hex(12)
    payload = f"v1.{issued}.{exp}.{nonce}"
    sig = hmac.new(_signing_key(password), payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_gate_token(token: str | None, *, now: float | None = None) -> bool:
    password = cfg.REMOTE_ACCESS_PASSWORD
    if (
        not password
        or not isinstance(token, str)
        or not token
        or len(token) > 256
        or not token.isascii()
    ):
        return False
    parts = token.split(".")
    if len(parts) != 5:
        return False
    ver, issued_s, exp_s, nonce, sig = parts
    if (
        ver != "v1"
        or not _ASCII_DIGITS_RE.fullmatch(issued_s)
        or not _ASCII_DIGITS_RE.fullmatch(exp_s)
        or not _HEX_NONCE_RE.fullmatch(nonce)
        or not _HEX_SIG_RE.fullmatch(sig)
    ):
        return False
    issued = int(issued_s)
    exp = int(exp_s)
    current = _now_wall() if now is None else now
    if issued > current + 60 or current >= exp or exp <= issued or (exp - issued) > GATE_TTL_SECONDS + 60:
        return False
    payload = f"{ver}.{issued_s}.{exp_s}.{nonce}"
    expected_sig = hmac.new(_signing_key(password), payload.encode("ascii"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected_sig)


def is_authenticated(request: Request) -> bool:
    if not is_enabled():
        return True
    return verify_gate_token(request.cookies.get(GATE_COOKIE))


def set_gate_cookie(response: Response, token: str, request: Request | None = None) -> None:
    response.set_cookie(
        GATE_COOKIE,
        token,
        **web_cookie_options(request),
        max_age=GATE_TTL_SECONDS,
    )


def clear_gate_cookie(response: Response, request: Request | None = None) -> None:
    response.delete_cookie(GATE_COOKIE, **web_cookie_options(request))


def resolve_gate_auto_owner_id(*, raise_on_storage_error: bool = False) -> str | None:
    """口令锁开启且已完成单用户唯一身份核实绑定时返回 owner_id，否则严格返回 None。"""
    if not is_enabled():
        return None
    try:
        owner_id = owner_store.get_owner_user_id()
    except Exception:
        log.warning("读取 owner_store 失败，拒绝自动签发网页会话", exc_info=True)
        if raise_on_storage_error:
            raise
        return None
    if not isinstance(owner_id, str) or not owner_id or owner_id != owner_id.strip():
        return None
    try:
        entry = whitelist_store.get_by_user_id(owner_id)
    except Exception:
        log.warning("读取 whitelist_store 失败，拒绝自动签发网页会话", exc_info=True)
        if raise_on_storage_error:
            raise
        return None
    if not entry or entry.get("disabled") or entry.get("identity_kind") != "username":
        return None
    bound_name = entry.get("user_name_12306")
    if not isinstance(bound_name, str) or not bound_name.strip():
        return None
    return owner_id


def normalize_auto_login_next(safe_next: str) -> str:
    """口令打通单用户会话时，仅把指向 /auth.html（含查询参数/尾斜杠）的回跳归一为 /。"""
    parsed = urlsplit(safe_next)
    normalized_path = (parsed.path or "/").rstrip("/") or "/"
    return "/" if normalized_path == "/auth.html" else safe_next


def reset_rate_limit_state() -> None:
    """清空内存限流记录（供自动化测试复用隔离）。"""
    with _rate_lock:
        _rate_records.clear()


def _prune_rate_records_locked(now: float) -> None:
    if len(_rate_records) < MAX_RATE_LIMIT_IPS:
        return
    expired = [
        ip for ip, rec in _rate_records.items()
        if rec["locked_until"] <= now and (now - rec["updated_at"]) >= LOCKOUT_SECONDS
    ]
    for ip in expired:
        _rate_records.pop(ip, None)
    if len(_rate_records) < MAX_RATE_LIMIT_IPS:
        return
    # 优先淘汰未锁定的最旧记录，避免刷随机 IP 冲掉真实被锁定的攻击源
    unlocked = [ip for ip, rec in _rate_records.items() if rec["locked_until"] <= now]
    for ip in unlocked:
        _rate_records.pop(ip, None)
        if len(_rate_records) < MAX_RATE_LIMIT_IPS:
            return
    while len(_rate_records) >= MAX_RATE_LIMIT_IPS:
        _rate_records.popitem(last=False)


def _check_locked(ip: str) -> int:
    now = _now_mono()
    with _rate_lock:
        rec = _rate_records.get(ip)
        if not rec:
            return 0
        rem = rec["locked_until"] - now
        if rem > 0:
            return max(1, math.ceil(rem))
        if (now - rec["updated_at"]) >= LOCKOUT_SECONDS:
            _rate_records.pop(ip, None)
        return 0


def _record_failure(ip: str) -> tuple[bool, int, int]:
    """记录一次失败口令，返回 (是否刚触发锁定, 剩余可尝试次数, 锁定秒数)。"""
    now = _now_mono()
    with _rate_lock:
        rec = _rate_records.get(ip)
        if rec is None:
            _prune_rate_records_locked(now)
            rec = {"failures": 0, "locked_until": 0.0, "updated_at": now}
        else:
            if rec["locked_until"] > now:
                rem = max(1, math.ceil(rec["locked_until"] - now))
                return True, 0, rem
            if rec["locked_until"] > 0 or (now - rec["updated_at"]) >= LOCKOUT_SECONDS:
                rec["failures"] = 0
                rec["locked_until"] = 0.0
        rec["failures"] += 1
        rec["updated_at"] = now
        if rec["failures"] >= MAX_FAIL_ATTEMPTS:
            rec["failures"] = 0
            rec["locked_until"] = now + LOCKOUT_SECONDS
            _rate_records[ip] = rec
            _rate_records.move_to_end(ip)
            return True, 0, LOCKOUT_SECONDS
        remaining = MAX_FAIL_ATTEMPTS - rec["failures"]
        _rate_records[ip] = rec
        _rate_records.move_to_end(ip)
        return False, remaining, 0


def _clear_ip(ip: str) -> None:
    with _rate_lock:
        _rate_records.pop(ip, None)


def _format_wait_cn(seconds: int) -> str:
    secs = max(1, int(seconds))
    mins, rem = divmod(secs, 60)
    if mins > 0 and rem > 0:
        return f"{mins} 分 {rem} 秒"
    if mins > 0:
        return f"{mins} 分钟"
    return f"{rem} 秒"


def _is_browser_page_request(method: str, path: str) -> bool:
    if method != "GET":
        return False
    if path == "/api" or path.startswith("/api/"):
        return False
    lower = path.lower()
    if lower.endswith(_NON_HTML_EXTENSIONS):
        return False
    return True


async def remote_access_gate_middleware(request: Request, call_next):
    """最外层口令锁中间件：必须在 app/main.py 最后注册以确保 LIFO 最先执行。"""
    if not is_enabled():
        response = await call_next(request)
        return apply_security_headers(response)

    path = request.url.path
    method = request.method.upper()

    # 公网开启口令锁时彻底隐藏 OpenAPI / Swagger 文档（含尾部斜杠）
    if _is_hidden_doc_path(path):
        return apply_security_headers(
            JSONResponse({"detail": "Not Found"}, status_code=404, headers={"Cache-Control": "no-store"})
        )

    if (method, path) in PUBLIC_ALLOWLIST:
        response = await call_next(request)
        return apply_security_headers(response)

    if verify_gate_token(request.cookies.get(GATE_COOKIE)):
        response = await call_next(request)
        return apply_security_headers(response)

    if _is_browser_page_request(method, path):
        raw_next = f"{path}?{request.url.query}" if request.url.query else path
        safe_next = sanitize_next_path(raw_next)
        location = f"/gate?next={quote(safe_next, safe='')}"
        return apply_security_headers(
            RedirectResponse(url=location, status_code=302, headers={"Cache-Control": "no-store"})
        )

    return apply_security_headers(
        JSONResponse(
            {"detail": "需要访问口令验证"},
            status_code=401,
            headers={"X-Auth-Required": "gate", "Cache-Control": "no-store"},
        )
    )


_GATE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
    <title>访问验证 · 京津通</title>
    <style>
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
            background: #f6f7f9;
            color: #222;
            line-height: 1.5;
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 16px;
        }
        .gate-card {
            width: 100%;
            max-width: 400px;
            background: #fff;
            border-radius: 14px;
            padding: 32px 28px 26px;
            box-shadow: 0 2px 14px rgba(0, 0, 0, 0.08);
        }
        .gate-head {
            text-align: center;
            margin-bottom: 22px;
        }
        .gate-icon {
            width: 44px;
            height: 44px;
            margin: 0 auto 12px;
            border-radius: 12px;
            background: #e8f0fe;
            color: #1976d2;
            display: flex;
            align-items: center;
            justify-content: center;
        }
        .gate-head h1 {
            font-size: 20px;
            font-weight: 600;
            color: #202124;
            margin-bottom: 6px;
        }
        .gate-head p {
            font-size: 13px;
            color: #666;
        }
        .input-group {
            position: relative;
            display: flex;
            align-items: center;
            border: 1px solid #d2d6dc;
            border-radius: 8px;
            background: #fff;
            transition: border-color 0.15s, box-shadow 0.15s;
        }
        .input-group:focus-within {
            border-color: #1976d2;
            box-shadow: 0 0 0 3px rgba(25, 118, 210, 0.12);
        }
        .input-group input {
            flex: 1;
            min-width: 0;
            border: none;
            outline: none;
            background: transparent;
            padding: 12px 12px;
            font-size: 15px;
            color: #222;
            font-family: inherit;
        }
        .toggle-btn {
            flex-shrink: 0;
            border: none;
            background: transparent;
            color: #1976d2;
            font-size: 13px;
            font-weight: 500;
            padding: 8px 12px;
            cursor: pointer;
        }
        .toggle-btn:hover { opacity: 0.8; }
        .toggle-btn:disabled { opacity: 0.45; cursor: not-allowed; }
        .submit-btn {
            width: 100%;
            margin-top: 14px;
            padding: 12px 16px;
            border: none;
            border-radius: 8px;
            background: #1976d2;
            color: #fff;
            font-size: 15px;
            font-weight: 500;
            cursor: pointer;
            transition: opacity 0.15s;
        }
        .submit-btn:hover { opacity: 0.92; }
        .submit-btn:disabled {
            background: #9dbce0;
            cursor: not-allowed;
            opacity: 1;
        }
        .alert {
            margin-top: 14px;
            padding: 10px 12px;
            border-radius: 8px;
            background: #fce8e6;
            border: 1px solid #f5c2be;
            color: #b3261e;
            font-size: 13px;
            line-height: 1.5;
            text-align: center;
        }
        .alert[hidden] { display: none; }
        .gate-foot {
            margin-top: 18px;
            text-align: center;
            font-size: 12px;
            color: #888;
        }
        @media (max-width: 768px) {
            .input-group input { font-size: 16px; }
        }
        @media (max-width: 480px) {
            body {
                min-height: 100dvh;
                padding: 16px 14px calc(16px + env(safe-area-inset-bottom));
            }
            .gate-card { padding: 26px 20px 22px; }
            .submit-btn { min-height: 46px; font-size: 16px; }
        }
    </style>
</head>
<body>
<main class="gate-card">
    <div class="gate-head">
        <div class="gate-icon" aria-hidden="true">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <rect x="4" y="11" width="16" height="10" rx="2"></rect>
                <path d="M8 11V7a4 4 0 0 1 8 0v4"></path>
            </svg>
        </div>
        <h1>京津通访问验证</h1>
        <p>请输入访问口令后再进入抢票控制台</p>
    </div>

    <form id="gate-form" novalidate>
        <div class="input-group">
            <input id="gate-password" name="password" type="password"
                   autocomplete="current-password" placeholder="请输入访问口令"
                   aria-label="访问口令" autofocus>
            <button id="toggle-visibility" class="toggle-btn" type="button"
                    aria-label="显示访问口令">显示</button>
        </div>
        <button id="gate-submit" class="submit-btn" type="submit">确认进入</button>
        <div id="gate-alert" class="alert" role="alert" hidden></div>
    </form>

    <div class="gate-foot">验证通过后本浏览器 30 天免重输</div>
</main>

<script>
(function () {
    var form = document.getElementById('gate-form');
    var input = document.getElementById('gate-password');
    var toggleBtn = document.getElementById('toggle-visibility');
    var submitBtn = document.getElementById('gate-submit');
    var alertBox = document.getElementById('gate-alert');

    var submitting = false;
    var lockTimer = null;
    var lockRemaining = 0;

    function isSafeNext(p) {
        if (typeof p !== 'string' || !p || p.length > 512) return false;
        if (p.indexOf('/') !== 0 || p.indexOf('//') === 0 || p.indexOf('\\') !== -1) return false;
        if (/[\x00-\x1f\x7f]/.test(p)) return false;
        try {
            var decoded = decodeURIComponent(p);
            if (/[\x00-\x1f\x7f]/.test(decoded) || decoded.indexOf('\\') !== -1) return false;
        } catch (e) {
            return false;
        }
        var pathOnly = p.split('?')[0].split('#')[0];
        var trimmed = pathOnly.length > 1 ? pathOnly.replace(/\/+$/, '') : pathOnly;
        if (trimmed === '/gate' || trimmed.indexOf('/gate/') === 0
            || trimmed === '/api' || trimmed.indexOf('/api/') === 0
            || trimmed === '/docs' || trimmed === '/redoc' || trimmed === '/openapi.json') {
            return false;
        }
        try {
            if (typeof URL === 'function' && window.location && window.location.origin && window.location.origin !== 'null') {
                var resolved = new URL(p, window.location.origin);
                if (resolved.origin !== window.location.origin) return false;
            }
        } catch (e) {
            return false;
        }
        return true;
    }

    function getNextPath() {
        try {
            var p = new URLSearchParams(window.location.search).get('next') || '/';
            if (isSafeNext(p)) {
                return p;
            }
        } catch (e) {}
        return '/';
    }

    function formatWait(secs) {
        var s = Math.max(1, Math.ceil(secs));
        var m = Math.floor(s / 60);
        var r = s % 60;
        if (m > 0 && r > 0) return m + ' 分 ' + r + ' 秒';
        if (m > 0) return m + ' 分钟';
        return r + ' 秒';
    }

    function showAlert(msg) {
        if (!msg) {
            alertBox.hidden = true;
            alertBox.textContent = '';
            return;
        }
        alertBox.textContent = msg;
        alertBox.hidden = false;
    }

    function stopLockCountdown() {
        if (lockTimer) {
            clearInterval(lockTimer);
            lockTimer = null;
        }
        lockRemaining = 0;
    }

    function startLockCountdown(seconds) {
        stopLockCountdown();
        lockRemaining = Math.max(1, parseInt(seconds, 10) || 60);
        submitBtn.disabled = true;
        submitBtn.textContent = '暂时锁定';
        showAlert('尝试次数过多，请 ' + formatWait(lockRemaining) + ' 后再试');
        lockTimer = setInterval(function () {
            lockRemaining -= 1;
            if (lockRemaining <= 0) {
                stopLockCountdown();
                submitBtn.disabled = false;
                submitBtn.textContent = '确认进入';
                showAlert('');
                input.focus();
                return;
            }
            showAlert('尝试次数过多，请 ' + formatWait(lockRemaining) + ' 后再试');
        }, 1000);
    }

    toggleBtn.addEventListener('click', function () {
        var showing = input.type === 'text';
        input.type = showing ? 'password' : 'text';
        toggleBtn.textContent = showing ? '显示' : '隐藏';
        toggleBtn.setAttribute('aria-label', showing ? '显示访问口令' : '隐藏访问口令');
        input.focus();
    });

    input.addEventListener('input', function () {
        if (!lockTimer && alertBox.textContent === '请输入访问口令') {
            showAlert('');
        }
    });

    form.addEventListener('submit', function (ev) {
        ev.preventDefault();
        if (submitting || lockRemaining > 0) return;
        var password = input.value || '';
        if (!password) {
            showAlert('请输入访问口令');
            input.focus();
            return;
        }
        submitting = true;
        showAlert('');
        input.readOnly = true;
        toggleBtn.disabled = true;
        submitBtn.disabled = true;
        submitBtn.textContent = '验证中…';

        fetch('/api/gate/login', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ password: password, next: getNextPath() })
        }).then(function (resp) {
            return resp.text().then(function (raw) {
                var data = {};
                try { data = JSON.parse(raw || '{}'); } catch (e) {}
                return { resp: resp, data: data };
            });
        }).then(function (res) {
            submitting = false;
            input.readOnly = false;
            toggleBtn.disabled = false;
            if (res.resp.ok) {
                var target = (res.data && isSafeNext(res.data.next)) ? res.data.next : '/';
                window.location.replace(target);
                return;
            }
            if (res.resp.status === 429) {
                var headerRetry = parseInt(res.resp.headers.get('Retry-After') || '0', 10);
                var retryAfter = (res.data && res.data.retry_after) || headerRetry || 900;
                input.value = '';
                startLockCountdown(retryAfter);
                return;
            }
            submitBtn.disabled = false;
            submitBtn.textContent = '确认进入';
            input.select();
            input.focus();
            showAlert((res.data && res.data.detail) || '口令不正确，请重试');
        }).catch(function () {
            submitting = false;
            input.readOnly = false;
            toggleBtn.disabled = false;
            submitBtn.disabled = false;
            submitBtn.textContent = '确认进入';
            showAlert('网络连接失败，请稍后重试');
        });
    });

    fetch('/api/gate/status', { credentials: 'same-origin' })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (st) {
            if (!st) return;
            if (!st.enabled || st.authenticated) {
                window.location.replace(getNextPath());
                return;
            }
            if (st.locked && st.retry_after > 0) {
                startLockCountdown(st.retry_after);
            }
        })
        .catch(function () {});
})();
</script>
</body>
</html>
"""


@router.get("/gate")
def api_gate_page(request: Request, next: str | None = None):
    safe_next = sanitize_next_path(next)
    if not is_enabled():
        return RedirectResponse(url=safe_next, status_code=302, headers={"Cache-Control": "no-store"})
    if is_authenticated(request):
        if resolve_gate_auto_owner_id():
            safe_next = normalize_auto_login_next(safe_next)
        return RedirectResponse(url=safe_next, status_code=302, headers={"Cache-Control": "no-store"})
    return HTMLResponse(content=_GATE_HTML, status_code=200, headers={"Cache-Control": "no-store"})


@router.get("/api/gate/status")
def api_gate_status(request: Request):
    enabled = is_enabled()
    authenticated = is_authenticated(request)
    retry_after = _check_locked(get_client_ip(request)) if (enabled and not authenticated) else 0
    return JSONResponse(
        {
            "enabled": enabled,
            "authenticated": authenticated,
            "locked": retry_after > 0,
            "retry_after": retry_after,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/gate/login")
def api_gate_login(body: GateLoginBody, request: Request):
    safe_next = sanitize_next_path(body.next)
    if not is_enabled():
        return JSONResponse({"ok": True, "next": safe_next}, headers={"Cache-Control": "no-store"})

    ip = get_client_ip(request)
    locked_secs = _check_locked(ip)
    if locked_secs > 0:
        return JSONResponse(
            {
                "detail": f"尝试次数过多，请 {_format_wait_cn(locked_secs)} 后再试",
                "retry_after": locked_secs,
                "remaining_attempts": 0,
            },
            status_code=429,
            headers={"Retry-After": str(locked_secs), "Cache-Control": "no-store"},
        )

    submitted = body.password if isinstance(body.password, str) else ""
    if not submitted:
        return JSONResponse(
            {"detail": "请输入访问口令"},
            status_code=400,
            headers={"Cache-Control": "no-store"},
        )

    if _password_matches(submitted, cfg.REMOTE_ACCESS_PASSWORD):
        _clear_ip(ip)
        token = issue_gate_token()
        auto_owner_id = resolve_gate_auto_owner_id()
        target_next = normalize_auto_login_next(safe_next) if auto_owner_id else safe_next
        resp = JSONResponse({"ok": True, "next": target_next}, headers={"Cache-Control": "no-store"})
        set_gate_cookie(resp, token, request)
        if auto_owner_id:
            issue_owner_session_cookie(resp, request, auto_owner_id)
        return resp

    locked_now, remaining, retry_after = _record_failure(ip)
    if locked_now:
        return JSONResponse(
            {
                "detail": f"尝试次数过多，请 {_format_wait_cn(retry_after)} 后再试",
                "retry_after": retry_after,
                "remaining_attempts": 0,
            },
            status_code=429,
            headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
        )
    return JSONResponse(
        {
            "detail": f"口令不正确，还可尝试 {remaining} 次",
            "remaining_attempts": remaining,
        },
        status_code=401,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/gate/logout")
def api_gate_logout(request: Request, response: Response):
    clear_gate_cookie(response, request)
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}
