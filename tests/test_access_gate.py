"""外层访问口令锁（Access Gate）、安全响应头、防爆破限流、防开放重定向与群晖回环监听测试。"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from http.cookies import SimpleCookie
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI

from app import access_gate
from app import app_settings
from app import config as cfg
from app import login_service
from app import main as main_mod
from app import owner_store
from app import sessions_store
from app import whitelist_store
from app.routers import auth as auth_router
from app.store import JSONStore


async def _asgi_request(
    app,
    method: str,
    path: str,
    *,
    query: str = "",
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    json_body: dict | None = None,
    client: tuple[str, int] = ("127.0.0.1", 50000),
    scheme: str = "http",
) -> tuple[int, dict[str, str], list[str], bytes]:
    raw_headers: list[tuple[bytes, bytes]] = [(b"host", b"localhost:12306")]
    if headers:
        lower_keys = {k.lower() for k in headers}
        if "host" in lower_keys:
            raw_headers = []
        for k, v in headers.items():
            raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    if cookies:
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        raw_headers.append((b"cookie", cookie_str.encode("latin-1")))
    body_bytes = b""
    if json_body is not None:
        body_bytes = json.dumps(json_body).encode("utf-8")
        raw_headers.append((b"content-type", b"application/json"))
        raw_headers.append((b"content-length", str(len(body_bytes)).encode("ascii")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": scheme,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("ascii"),
        "headers": raw_headers,
        "client": client,
        "server": ("127.0.0.1", 12306),
    }

    sent_body = False
    response_finished = asyncio.Event()

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        # 客户端等响应传完再断开，否则静态文件可能只收到响应头。
        await response_finished.wait()
        return {"type": "http.disconnect"}

    status_code = 500
    resp_headers: dict[str, str] = {}
    set_cookies: list[str] = []
    chunks: list[bytes] = []

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
            for k, v in message.get("headers") or []:
                name = k.decode("latin-1").lower()
                val = v.decode("latin-1")
                if name == "set-cookie":
                    set_cookies.append(val)
                resp_headers[name] = val
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body") or b"")
            if not message.get("more_body", False):
                response_finished.set()

    await app(scope, receive, send)
    return status_code, resp_headers, set_cookies, b"".join(chunks)


def _req(*args, **kwargs):
    return asyncio.run(_asgi_request(main_mod.app, *args, **kwargs))


def _extract_cookie(set_cookies: list[str], name: str) -> tuple[str | None, str]:
    for raw in set_cookies:
        jar = SimpleCookie()
        jar.load(raw)
        if name in jar:
            return jar[name].value, raw
    return None, ""


class AccessGateTests(unittest.TestCase):
    def setUp(self) -> None:
        access_gate.reset_rate_limit_state()
        self.addCleanup(access_gate.reset_rate_limit_state)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        for obj, attr, val in (
            (cfg, "USERS_DIR", self.base / "users"),
            (cfg, "RUNTIME_USERS_DIR", self.base / "runtime"),
            (app_settings, "_store", JSONStore(self.base / "settings.json", {"version": 1, "session_idle_seconds": None})),
            (sessions_store, "_store", JSONStore(self.base / "sessions.json", {"version": 1, "sessions": []})),
            (whitelist_store, "_store", JSONStore(self.base / "whitelist.json", {"version": 1, "users": []})),
            (owner_store, "_store", JSONStore(self.base / "owner.json", {"version": 1, "owner_user_id": None, "claimed_at": None, "claimed_by_invite_code": None})),
        ):
            p = patch.object(obj, attr, val)
            self.addCleanup(p.stop)
            p.start()

    def _bind_owner(
        self,
        *,
        user_name: str = "owner12306",
        identity_kind: str = "username",
        disabled: bool = False,
    ) -> dict:
        entry = whitelist_store.add_whitelist(
            user_name_12306=user_name,
            note="单用户测试账号",
            added_by="<test>",
            allow_notifications=True,
            identity_kind=identity_kind,
        )
        if disabled:
            data = whitelist_store._read()
            for row in data["users"]:
                if row.get("user_id") == entry["user_id"]:
                    row["disabled"] = True
            whitelist_store._write(data)
            entry = whitelist_store.get_by_user_id(entry["user_id"])
        owner_store.claim_owner(entry["user_id"])
        return entry

    def _assert_security_headers(self, headers: dict[str, str]) -> None:
        self.assertEqual(headers.get("x-frame-options"), "DENY")
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("referrer-policy"), "strict-origin-when-cross-origin")

    def test_disabled_when_password_empty_keeps_full_backward_compatibility(self) -> None:
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", ""):
            self.assertFalse(access_gate.is_enabled())

            st, hdrs, _, body = _req("GET", "/api/gate/status")
            self.assertEqual(st, 200)
            self._assert_security_headers(hdrs)
            self.assertEqual(json.loads(body), {
                "enabled": False, "authenticated": True, "locked": False, "retry_after": 0,
            })

            st, hdrs, _, _ = _req("GET", "/gate")
            self.assertEqual(st, 302)
            self.assertEqual(hdrs.get("location"), "/")

            st, hdrs, _, body = _req("GET", "/api/health")
            self.assertEqual(st, 200)
            self._assert_security_headers(hdrs)
            self.assertTrue(json.loads(body)["ok"])

            st, hdrs, _, body = _req("GET", "/")
            self.assertEqual(st, 200)
            self._assert_security_headers(hdrs)
            self.assertIn("v0.8.35", body.decode("utf-8"))

            st, hdrs, _, body = _req("GET", "/openapi.json")
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body)["info"]["version"], "0.8.35")

    def test_enabled_blocks_all_non_allowlisted_paths_with_zero_12306_calls(self) -> None:
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "StrongPass!2026"), \
                patch.object(login_service, "start_login_async", side_effect=AssertionError("未过口令锁不得触发 12306")) as scan_mock:
            # 1. 仅放行 4 个白名单端点
            st, hdrs, _, body = _req("GET", "/api/health")
            self.assertEqual(st, 200)
            self._assert_security_headers(hdrs)

            st, hdrs, _, body = _req("GET", "/gate")
            self.assertEqual(st, 200)
            self._assert_security_headers(hdrs)
            html = body.decode("utf-8")
            self.assertIn("京津通访问验证", html)
            self.assertIn('autocomplete="current-password"', html)
            self.assertNotIn("<script src=", html)
            self.assertNotIn("<link ", html)

            st, hdrs, _, body = _req("GET", "/api/gate/status")
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body)["enabled"], True)
            self.assertEqual(json.loads(body)["authenticated"], False)

            # 2. 页面路径 → 302 跳转 /gate?next=...
            for page_path, expected_loc in (
                ("/", "/gate?next=%2F"),
                ("/auth.html", "/gate?next=%2Fauth.html"),
                ("/index.html", "/gate?next=%2Findex.html"),
            ):
                st, hdrs, _, _ = _req("GET", page_path)
                self.assertEqual(st, 302, page_path)
                self.assertEqual(hdrs.get("location"), expected_loc)
                self._assert_security_headers(hdrs)

            # 3. 接口与静态资源 → 401 + X-Auth-Required: gate
            for method, path in (
                ("POST", "/api/auth/scan-start"),
                ("GET", "/api/auth/scan-status"),
                ("GET", "/api/login/status"),
                ("GET", "/api/stations"),
                ("POST", "/api/health"),
                ("GET", "/app.js"),
                ("GET", "/alpine.min.js"),
                ("POST", "/api/gate/logout"),
            ):
                st, hdrs, _, _ = _req(method, path)
                self.assertEqual(st, 401, f"{method} {path}")
                self.assertEqual(hdrs.get("x-auth-required"), "gate")
                self._assert_security_headers(hdrs)

            # 4. 文档端点彻底隐藏（未登录与已登录、含尾部斜杠均 404）
            for doc_path in ("/docs", "/docs/", "/redoc", "/redoc/", "/openapi.json", "/openapi.json/"):
                st, hdrs, _, _ = _req("GET", doc_path)
                self.assertEqual(st, 404, doc_path)
                self._assert_security_headers(hdrs)

            scan_mock.assert_not_called()

            # 5. 登录成功后放行页面、静态与受保护接口，但文档依然 404；已登录访问 /gate 直接 302 回站内
            st, hdrs, set_cookies, body = _req(
                "POST", "/api/gate/login",
                json_body={"password": "StrongPass!2026", "next": "/auth.html"},
                headers={"host": "train.example.com:8443", "x-forwarded-proto": "https"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body), {"ok": True, "next": "/auth.html"})
            token, raw_cookie = _extract_cookie(set_cookies, access_gate.GATE_COOKIE)
            self.assertIsNotNone(token)
            self.assertIn("HttpOnly", raw_cookie)
            self.assertIn("SameSite=lax", raw_cookie)
            self.assertIn("Secure", raw_cookie)
            self.assertIn(f"Max-Age={access_gate.GATE_TTL_SECONDS}", raw_cookie)

            st, hdrs, _, _ = _req("GET", "/gate", query="next=%2Fauth.html", cookies={access_gate.GATE_COOKIE: token})
            self.assertEqual(st, 302)
            self.assertEqual(hdrs.get("location"), "/auth.html")

            st, _, _, body = _req("GET", "/auth.html", cookies={access_gate.GATE_COOKIE: token})
            self.assertEqual(st, 200)
            auth_html = body.decode("utf-8")
            self.assertIn("打开 12306 授权", auth_html)
            self.assertNotIn("打开 12306 授权（实验）", auth_html)

            for doc_path in ("/docs", "/docs/", "/redoc", "/redoc/", "/openapi.json", "/openapi.json/"):
                st, _, _, _ = _req("GET", doc_path, cookies={access_gate.GATE_COOKIE: token})
                self.assertEqual(st, 404, f"authed {doc_path}")

            # 6. 改口令后旧 gate_token 立即失效
            with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "RotatedPass#999"):
                st, hdrs, _, _ = _req("GET", "/api/stations", cookies={access_gate.GATE_COOKIE: token})
                self.assertEqual(st, 401)
                self.assertEqual(hdrs.get("x-auth-required"), "gate")
                st, hdrs, _, _ = _req("GET", "/", cookies={access_gate.GATE_COOKIE: token})
                self.assertEqual(st, 302)
                self.assertTrue((hdrs.get("location") or "").startswith("/gate"))

    def test_http_login_does_not_set_secure_flag_and_logout_clears_cookie(self) -> None:
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "LocalPass123"):
            st, _, set_cookies, _ = _req("POST", "/api/gate/login", json_body={"password": "LocalPass123"})
            self.assertEqual(st, 200)
            token, raw_cookie = _extract_cookie(set_cookies, access_gate.GATE_COOKIE)
            self.assertIsNotNone(token)
            self.assertNotIn("Secure", raw_cookie)

            st, _, del_cookies, _ = _req("POST", "/api/gate/logout", cookies={access_gate.GATE_COOKIE: token})
            self.assertEqual(st, 200)
            _, del_raw = _extract_cookie(del_cookies, access_gate.GATE_COOKIE)
            self.assertIn("Max-Age=0", del_raw)
            self.assertIn("HttpOnly", del_raw)
            self.assertIn("SameSite=lax", del_raw)
            self.assertIn("Path=/", del_raw)
            self.assertNotIn("Secure", del_raw)

            st, _, del_https_cookies, _ = _req(
                "POST", "/api/gate/logout",
                cookies={access_gate.GATE_COOKIE: token},
                headers={"x-forwarded-proto": "https"},
            )
            self.assertEqual(st, 200)
            _, del_https_raw = _extract_cookie(del_https_cookies, access_gate.GATE_COOKIE)
            self.assertIn("Max-Age=0", del_https_raw)
            self.assertIn("HttpOnly", del_https_raw)
            self.assertIn("SameSite=lax", del_https_raw)
            self.assertIn("Path=/", del_https_raw)
            self.assertIn("Secure", del_https_raw)

    def test_brute_force_lockout_ip_isolation_spoof_resistance_and_bounded_memory(self) -> None:
        fake_now = [1000.0]
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "RealPass#2026"), \
                patch.object(access_gate, "_now_mono", side_effect=lambda: fake_now[0]):
            # 空口令返回 400 且不消耗尝试次数
            st, _, _, _ = _req(
                "POST", "/api/gate/login",
                json_body={"password": ""},
                headers={"x-forwarded-for": "203.0.113.10"},
            )
            self.assertEqual(st, 400)

            # 同一 IP 连续 4 次错误 → 401 递减剩余次数
            for expected_rem in (4, 3, 2, 1):
                st, hdrs, _, body = _req(
                    "POST", "/api/gate/login",
                    json_body={"password": "wrong"},
                    headers={"x-forwarded-for": "203.0.113.10"},
                )
                self.assertEqual(st, 401)
                self._assert_security_headers(hdrs)
                data = json.loads(body)
                self.assertEqual(data["remaining_attempts"], expected_rem)
                self.assertIn(f"还可尝试 {expected_rem} 次", data["detail"])

            # 第 5 次错误 → 429 锁定 15 分钟并带 Retry-After
            st, hdrs, _, body = _req(
                "POST", "/api/gate/login",
                json_body={"password": "wrong"},
                headers={"x-forwarded-for": "203.0.113.10"},
            )
            self.assertEqual(st, 429)
            self.assertEqual(hdrs.get("retry-after"), str(access_gate.LOCKOUT_SECONDS))
            self.assertEqual(json.loads(body)["retry_after"], access_gate.LOCKOUT_SECONDS)

            # 锁定期间即使输入正确口令，或伪造 XFF 前缀，仍返回 429
            st, hdrs, _, _ = _req(
                "POST", "/api/gate/login",
                json_body={"password": "RealPass#2026"},
                headers={"x-forwarded-for": "1.2.3.4, 203.0.113.10"},
            )
            self.assertEqual(st, 429)

            # 另一真实 IP 不受影响，可正常登录
            st, _, _, _ = _req(
                "POST", "/api/gate/login",
                json_body={"password": "RealPass#2026"},
                headers={"x-forwarded-for": "203.0.113.99"},
            )
            self.assertEqual(st, 200)

            # 非回环直连对端伪造 X-Forwarded-For 无效，按真实 peer IP 计费
            for _ in range(4):
                st, _, _, _ = _req(
                    "POST", "/api/gate/login",
                    json_body={"password": "wrong"},
                    headers={"x-forwarded-for": f"10.0.0.{_}"},
                    client=("198.51.100.7", 40000),
                )
                self.assertEqual(st, 401)
            st, _, _, _ = _req(
                "POST", "/api/gate/login",
                json_body={"password": "wrong"},
                headers={"x-forwarded-for": "10.0.0.99"},
                client=("198.51.100.7", 40000),
            )
            self.assertEqual(st, 429)

            # 15 分钟锁定期满后自动解锁，正确口令可通过
            fake_now[0] += access_gate.LOCKOUT_SECONDS + 1
            st, _, _, _ = _req(
                "POST", "/api/gate/login",
                json_body={"password": "RealPass#2026"},
                headers={"x-forwarded-for": "203.0.113.10"},
            )
            self.assertEqual(st, 200)

            # 有界表上限保护：灌入大量不同 IP 不撑爆内存，且保留被锁定的源 IP
            with patch.object(access_gate, "MAX_RATE_LIMIT_IPS", 8):
                access_gate.reset_rate_limit_state()
                for _ in range(5):
                    access_gate._record_failure("192.0.2.1")
                for i in range(20):
                    access_gate._record_failure(f"192.0.2.{i + 10}")
                self.assertLessEqual(len(access_gate._rate_records), 8)
                self.assertGreater(access_gate._check_locked("192.0.2.1"), 0)

    def test_sanitize_next_blocks_open_redirects_and_loops(self) -> None:
        for bad in (
            None, "", "   ",
            "//evil.com",
            "//evil.com/path",
            "/\\evil.com",
            "/%5cevil.com",
            "https://evil.com",
            "http://evil.com/auth.html",
            "javascript:alert(1)",
            "/gate",
            "/gate?next=/",
            "/gate/extra",
            "/api/stations",
            "/api",
            "/api/",
            "/docs",
            "/docs/",
            "/redoc/",
            "/openapi.json",
            "/openapi.json/",
            "/auth.html\r\nSet-Cookie: a=1",
            "/auth.html%0d%0aSet-Cookie:a=1",
            "/" + "a" * 600,
        ):
            self.assertEqual(access_gate.sanitize_next_path(bad), "/", repr(bad))

        self.assertEqual(access_gate.sanitize_next_path("/"), "/")
        self.assertEqual(access_gate.sanitize_next_path("/auth.html"), "/auth.html")
        self.assertEqual(access_gate.sanitize_next_path("/index.html?view=cal"), "/index.html?view=cal")

        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "Pass1234"):
            st, _, _, body = _req(
                "POST", "/api/gate/login",
                json_body={"password": "Pass1234", "next": "//evil.com"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body)["next"], "/")

    def test_csrf_origin_guard_covers_gate_login_and_gate_token(self) -> None:
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "CsrfPass#1"):
            # 1. 跨源 POST /api/gate/login 被 403 拦截
            st, hdrs, _, _ = _req(
                "POST", "/api/gate/login",
                json_body={"password": "CsrfPass#1"},
                headers={"host": "train.example.com:8443", "origin": "https://evil.example"},
            )
            self.assertEqual(st, 403)
            self._assert_security_headers(hdrs)

            # 2. Origin: null 或 Sec-Fetch-Site: cross-site 被 403 拦截
            st, _, _, _ = _req(
                "POST", "/api/gate/login",
                json_body={"password": "CsrfPass#1"},
                headers={"host": "train.example.com:8443", "origin": "null"},
            )
            self.assertEqual(st, 403)
            st, _, _, _ = _req(
                "POST", "/api/gate/login",
                json_body={"password": "CsrfPass#1"},
                headers={"host": "train.example.com:8443", "sec-fetch-site": "cross-site"},
            )
            self.assertEqual(st, 403)

            # 3. 同源（含 X-Forwarded-Host）放行
            st, _, set_cookies, _ = _req(
                "POST", "/api/gate/login",
                json_body={"password": "CsrfPass#1"},
                headers={
                    "host": "127.0.0.1:12306",
                    "x-forwarded-host": "train.example.com:8443",
                    "x-forwarded-proto": "https",
                    "origin": "https://train.example.com:8443",
                },
            )
            self.assertEqual(st, 200)
            token, _ = _extract_cookie(set_cookies, access_gate.GATE_COOKIE)
            self.assertIsNotNone(token)

            # 4. 仅携带 gate_token Cookie 的跨源写请求同样被 403 拦截
            st, _, _, _ = _req(
                "POST", "/api/gate/logout",
                cookies={access_gate.GATE_COOKIE: token},
                headers={"host": "train.example.com:8443", "origin": "https://evil.example"},
            )
            self.assertEqual(st, 403)

    def test_token_tampering_and_expiry_rejected(self) -> None:
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "TokenTest!"):
            t = access_gate.issue_gate_token(now=1_700_000_000)
            self.assertTrue(access_gate.verify_gate_token(t, now=1_700_000_100))
            self.assertFalse(access_gate.verify_gate_token(t, now=1_700_000_000 + access_gate.GATE_TTL_SECONDS + 1))
            # 篡改最后一位签名
            bad_sig = t[:-1] + ("0" if t[-1] != "0" else "1")
            self.assertFalse(access_gate.verify_gate_token(bad_sig, now=1_700_000_100))
            self.assertFalse(access_gate.verify_gate_token("not-a-valid-token", now=1_700_000_100))
            # 畸形非 ASCII / 上标数字 / 超长 token 绝不抛异常，均安全返回 False
            now_s = str(1_700_000_000)
            exp_s = str(1_700_000_600)
            malformed_tokens = (
                f"v1.\xb2.\xb2.abc.{'a' * 64}",
                f"v1.{now_s}.{exp_s}.ab\xe9.{'a' * 64}",
                f"v1.{now_s}.{exp_s}.abc.\xe9{'a' * 63}",
                f"v1.{'9' * 100}.{'9' * 100}.abc.{'a' * 64}",
                f"v1.{now_s}.{exp_s}.{'a' * 300}.{'a' * 64}",
                f"v1.{now_s}.{exp_s}.zz!.{'a' * 64}",
                f"v1.{now_s}.{exp_s}.abc.{'G' * 64}",
            )
            for bad in malformed_tokens:
                self.assertFalse(access_gate.verify_gate_token(bad, now=1_700_000_100), repr(bad))

    def test_malformed_latin1_gate_cookie_never_causes_500_and_keeps_security_headers(self) -> None:
        now_s = str(int(access_gate._now_wall()))
        exp_s = str(int(access_gate._now_wall()) + 600)
        malformed_cookies = (
            f"v1.\xb2.\xb2.abc.{'a' * 64}",
            f"v1.{now_s}.{exp_s}.ab\xe9.{'a' * 64}",
            f"v1.{now_s}.{exp_s}.abc.\xe9{'a' * 63}",
        )
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "Latin1Guard#2026"):
            for bad in malformed_cookies:
                st, hdrs, _, _ = _req("GET", "/api/stations", cookies={access_gate.GATE_COOKIE: bad})
                self.assertEqual(st, 401, repr(bad))
                self.assertEqual(hdrs.get("x-auth-required"), "gate")
                self._assert_security_headers(hdrs)

                st, hdrs, _, _ = _req("GET", "/", cookies={access_gate.GATE_COOKIE: bad})
                self.assertEqual(st, 302, repr(bad))
                self.assertEqual(hdrs.get("location"), "/gate?next=%2F")
                self._assert_security_headers(hdrs)

    def test_gate_page_script_guards_control_chars_and_exact_api_path(self) -> None:
        self.assertIn(r"/[\x00-\x1f\x7f]/", access_gate._GATE_HTML)
        self.assertIn("trimmed === '/api'", access_gate._GATE_HTML)
        self.assertIn("new URL(p, window.location.origin)", access_gate._GATE_HTML)

    def test_fastapi_docs_urls_disabled_at_boot_when_password_configured(self) -> None:
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "BootPass"):
            docs_enabled = not access_gate.is_enabled()
            boot_app = FastAPI(
                docs_url="/docs" if docs_enabled else None,
                redoc_url="/redoc" if docs_enabled else None,
                openapi_url="/openapi.json" if docs_enabled else None,
            )
            self.assertIsNone(boot_app.docs_url)
            self.assertIsNone(boot_app.redoc_url)
            self.assertIsNone(boot_app.openapi_url)

    def test_nas_compose_binds_loopback_and_keeps_proxy_headers(self) -> None:
        compose_text = (ROOT / "docker-compose.nas.yml").read_text(encoding="utf-8")
        self.assertIn("--host=127.0.0.1", compose_text)
        self.assertNotIn("--host=0.0.0.0", compose_text)
        self.assertIn("--proxy-headers", compose_text)
        self.assertIn("--forwarded-allow-ips=127.0.0.1", compose_text)

    def test_gate_login_auto_issues_owner_session_normalizes_auth_next_and_reuses_valid_session(self) -> None:
        owner = self._bind_owner(user_name="owner12306")
        other = whitelist_store.add_whitelist(user_name_12306="other99999", note="其他账号", added_by="<test>")
        other_sid = sessions_store.create_session(other["user_id"], user_agent="other-browser")

        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "OwnerGate!2026"):
            # 1. 新浏览器通过 /api/gate/login（HTTPS 反代 + next=/auth.html?...）同时获得 gate_token + session_id，且归一为 /
            st, hdrs, set_cookies, body = _req(
                "POST", "/api/gate/login",
                json_body={"password": "OwnerGate!2026", "next": "/auth.html?from=gate"},
                headers={
                    "host": "train.example.com:8443",
                    "x-forwarded-proto": "https",
                    "user-agent": "MacDesktopBrowser/1.0",
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            self.assertEqual(json.loads(body), {"ok": True, "next": "/"})

            gate_tok, gate_raw = _extract_cookie(set_cookies, access_gate.GATE_COOKIE)
            sid, sid_raw = _extract_cookie(set_cookies, "session_id")
            self.assertIsNotNone(gate_tok)
            self.assertIsNotNone(sid)
            for raw in (gate_raw, sid_raw):
                self.assertIn("HttpOnly", raw)
                self.assertIn("SameSite=lax", raw)
                self.assertIn("Path=/", raw)
                self.assertIn("Secure", raw)
            self.assertIn(f"Max-Age={auth_router.PERSISTENT_SESSION_SECONDS}", sid_raw)

            sess = sessions_store.resolve_session(sid)
            self.assertIsNotNone(sess)
            self.assertEqual(sess["user_id"], owner["user_id"])
            self.assertEqual(sess["source"], "gate")

            # 凭借刚签发的双 Cookie 可直接访问受 get_current_user 保护的业务接口
            st, _, _, _ = _req("GET", "/api/routes", cookies={access_gate.GATE_COOKIE: gate_tok, "session_id": sid})
            self.assertEqual(st, 200)

            # 2. 同浏览器已带属于有效 owner 的有效 session_id 再调 /api/gate/login，不重复新建会话
            before_count = len(sessions_store._read()["sessions"])
            st, _, set_cookies_2, body_2 = _req(
                "POST", "/api/gate/login",
                json_body={"password": "OwnerGate!2026", "next": "/auth.html"},
                cookies={"session_id": sid},
            )
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body_2), {"ok": True, "next": "/"})
            sid_2, sid_2_raw = _extract_cookie(set_cookies_2, "session_id")
            self.assertEqual(sid_2, sid)
            self.assertNotIn("Secure", sid_2_raw)
            self.assertEqual(len(sessions_store._read()["sessions"]), before_count)

            # 3. 携带无效 session_id 或属于非 owner 的 session_id 时，必须为 owner 签发新会话
            for bad_sid in ("nonexistent-session", other_sid):
                st, _, set_cookies_3, _ = _req(
                    "POST", "/api/gate/login",
                    json_body={"password": "OwnerGate!2026", "next": "/"},
                    cookies={"session_id": bad_sid},
                )
                self.assertEqual(st, 200)
                new_sid, _ = _extract_cookie(set_cookies_3, "session_id")
                self.assertIsNotNone(new_sid)
                self.assertNotEqual(new_sid, bad_sid)
                self.assertEqual(sessions_store.resolve_session(new_sid)["user_id"], owner["user_id"])

            # 4. /auth.html 归一边界：匹配 /auth.html、/auth.html?...、/auth.html/，绝不误伤其他相似路径
            for raw_next, expected_next in (
                ("/auth.html", "/"),
                ("/auth.html?foo=1&bar=2", "/"),
                ("/auth.html/", "/"),
                ("/auth.html/?x=1", "/"),
                ("/auth.html.bak", "/auth.html.bak"),
                ("/auth.html2", "/auth.html2"),
                ("/auth.html/sub", "/auth.html/sub"),
                ("/sub/auth.html", "/sub/auth.html"),
                ("/index.html?from=/auth.html", "/index.html?from=/auth.html"),
                ("/index.html?view=cal", "/index.html?view=cal"),
            ):
                with self.subTest(raw_next=raw_next):
                    st, _, _, b = _req(
                        "POST", "/api/gate/login",
                        json_body={"password": "OwnerGate!2026", "next": raw_next},
                        cookies={"session_id": sid},
                    )
                    self.assertEqual(st, 200)
                    self.assertEqual(json.loads(b)["next"], expected_next)

            # 5. 已持有 gate_token 访问 GET /gate?next=/auth.html 同样直达 /，不误伤其他路径
            st, hdrs, _, _ = _req("GET", "/gate", query="next=%2Fauth.html%3Fa%3D1", cookies={access_gate.GATE_COOKIE: gate_tok})
            self.assertEqual(st, 302)
            self.assertEqual(hdrs.get("location"), "/")
            st, hdrs, _, _ = _req("GET", "/gate", query="next=%2Findex.html%3Ftab%3D1", cookies={access_gate.GATE_COOKIE: gate_tok})
            self.assertEqual(st, 302)
            self.assertEqual(hdrs.get("location"), "/index.html?tab=1")

    def test_gate_token_only_me_and_scan_start_auto_issue_session_with_zero_12306_calls(self) -> None:
        owner = self._bind_owner(user_name="owner12306")

        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "GateOnly!2026"), \
                patch.object(login_service, "start_login_async", side_effect=AssertionError("禁止触发 12306 扫码")) as scan_mock:
            gate_tok = access_gate.issue_gate_token()

            # 1. get_current_user 严格保持校验 session_id，仅带 gate_token 仍必须返回 401
            st, hdrs, set_cookies, _ = _req("GET", "/api/routes", cookies={access_gate.GATE_COOKIE: gate_tok})
            self.assertEqual(st, 401)
            self.assertEqual(hdrs.get("x-auth-required"), "webapp")
            self.assertEqual(_extract_cookie(set_cookies, "session_id")[0], None)

            # 2. 仅带 gate_token 调 GET /api/auth/me 自动补发 session_id 并返回完整用户信息
            st, hdrs, set_cookies, body = _req(
                "GET", "/api/auth/me",
                cookies={access_gate.GATE_COOKIE: gate_tok},
                headers={"x-forwarded-proto": "https"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            self.assertEqual(json.loads(body), {
                "logged_in": True,
                "user_id": owner["user_id"],
                "bound_user_name": "owner12306",
                "is_owner": True,
                "owner_claimed": True,
            })
            sid_from_me, raw_from_me = _extract_cookie(set_cookies, "session_id")
            self.assertIsNotNone(sid_from_me)
            self.assertIn("HttpOnly", raw_from_me)
            self.assertIn("SameSite=lax", raw_from_me)
            self.assertIn("Path=/", raw_from_me)
            self.assertIn("Secure", raw_from_me)

            # 带回新签发 session_id 后再次访问 /api/auth/me 与业务接口，均复用原会话不新增记录
            st, _, set_cookies_repeat, _ = _req(
                "GET", "/api/auth/me",
                cookies={access_gate.GATE_COOKIE: gate_tok, "session_id": sid_from_me},
            )
            self.assertEqual(st, 200)
            self.assertEqual(_extract_cookie(set_cookies_repeat, "session_id")[0], sid_from_me)
            self.assertEqual(len(sessions_store._read()["sessions"]), 1)

            st, _, _, _ = _req(
                "GET", "/api/routes",
                cookies={access_gate.GATE_COOKIE: gate_tok, "session_id": sid_from_me},
            )
            self.assertEqual(st, 200)

            # 3. 仅带 gate_token 调 POST /api/auth/scan-start 自动补发 session_id，返回 already_logged_in 且 0 调 12306
            st, hdrs, set_cookies_scan, body_scan = _req(
                "POST", "/api/auth/scan-start",
                cookies={access_gate.GATE_COOKIE: gate_tok},
                headers={"x-forwarded-proto": "https"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            self.assertEqual(json.loads(body_scan), {"already_logged_in": True})
            sid_from_scan, raw_from_scan = _extract_cookie(set_cookies_scan, "session_id")
            self.assertIsNotNone(sid_from_scan)
            self.assertIn("Secure", raw_from_scan)
            self.assertIsNone(_extract_cookie(set_cookies_scan, auth_router.SCAN_TEMP_COOKIE)[0])
            self.assertEqual(sessions_store.resolve_session(sid_from_scan)["user_id"], owner["user_id"])
            scan_mock.assert_not_called()

    def test_security_boundaries_never_auto_issue_session(self) -> None:
        # 1. 未开启口令锁（REMOTE_ACCESS_PASSWORD 为空），即使存在已核实 owner 也绝不自动签发
        self._bind_owner(user_name="owner12306")
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", ""), \
                patch.object(login_service, "start_login_async", return_value={"in_progress": True, "qr_path": None}) as scan_mock:
            st, _, cookies_login, body_login = _req("POST", "/api/gate/login", json_body={"password": "any", "next": "/auth.html"})
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body_login), {"ok": True, "next": "/auth.html"})
            self.assertEqual(cookies_login, [])

            st, _, cookies_me, body_me = _req("GET", "/api/auth/me", cookies={access_gate.GATE_COOKIE: "fake-token"})
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body_me), {"logged_in": False, "owner_claimed": True})
            self.assertEqual(cookies_me, [])

            st, _, cookies_scan, body_scan = _req("POST", "/api/auth/scan-start")
            self.assertEqual(st, 200)
            self.assertNotIn("already_logged_in", json.loads(body_scan))
            self.assertIsNone(_extract_cookie(cookies_scan, "session_id")[0])
            self.assertEqual(scan_mock.call_count, 1)
            self.assertEqual(sessions_store._read()["sessions"], [])

        # 2. 空环境未认领 / 旧未核实账号 / 已停用账号 / 白名单缺失孤儿 owner：即便口令正确也绝不自动签发
        scenarios = ("unclaimed", "legacy", "disabled", "orphan_owner")
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                sessions_store._write({"version": 1, "sessions": []})
                whitelist_store._write({"version": 1, "users": []})
                owner_store._store.write({"version": 1, "owner_user_id": None, "claimed_at": None, "claimed_by_invite_code": None})
                if scenario == "legacy":
                    self._bind_owner(user_name="旧姓名", identity_kind="legacy_name")
                elif scenario == "disabled":
                    self._bind_owner(user_name="disabled_user", disabled=True)
                elif scenario == "orphan_owner":
                    owner_store.claim_owner("ghost123")

                with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "StrictPass!2026"), \
                        patch.object(login_service, "start_login_async", return_value={"in_progress": True, "qr_path": None}) as scan_mock:
                    st, _, set_cookies, body = _req(
                        "POST", "/api/gate/login",
                        json_body={"password": "StrictPass!2026", "next": "/auth.html"},
                    )
                    self.assertEqual(st, 200)
                    self.assertEqual(json.loads(body), {"ok": True, "next": "/auth.html"})
                    gate_tok, _ = _extract_cookie(set_cookies, access_gate.GATE_COOKIE)
                    self.assertIsNotNone(gate_tok)
                    self.assertIsNone(_extract_cookie(set_cookies, "session_id")[0])

                    st, _, me_cookies, me_body = _req("GET", "/api/auth/me", cookies={access_gate.GATE_COOKIE: gate_tok})
                    self.assertEqual(st, 200)
                    self.assertFalse(json.loads(me_body)["logged_in"])
                    self.assertIsNone(_extract_cookie(me_cookies, "session_id")[0])

                    st, _, scan_cookies, scan_body = _req("POST", "/api/auth/scan-start", cookies={access_gate.GATE_COOKIE: gate_tok})
                    self.assertEqual(st, 200)
                    self.assertNotIn("already_logged_in", json.loads(scan_body))
                    self.assertIsNone(_extract_cookie(scan_cookies, "session_id")[0])
                    self.assertEqual(scan_mock.call_count, 1)
                    self.assertEqual(sessions_store._read()["sessions"], [])

        # 3. 口令验证失败或未通过口令验证：绝不签发 session_id
        sessions_store._write({"version": 1, "sessions": []})
        whitelist_store._write({"version": 1, "users": []})
        owner_store._store.write({"version": 1, "owner_user_id": None, "claimed_at": None, "claimed_by_invite_code": None})
        self._bind_owner(user_name="owner12306")
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "StrictPass!2026"):
            st, _, bad_login_cookies, _ = _req("POST", "/api/gate/login", json_body={"password": "wrong"})
            self.assertEqual(st, 401)
            self.assertEqual(bad_login_cookies, [])

            st, hdrs, no_gate_cookies, _ = _req("GET", "/api/auth/me")
            self.assertEqual(st, 401)
            self.assertEqual(hdrs.get("x-auth-required"), "gate")
            self.assertEqual(no_gate_cookies, [])
            self.assertEqual(sessions_store._read()["sessions"], [])

    def test_auth_logout_clears_both_cookies_prevents_relogin_loop_and_keeps_12306_cookies(self) -> None:
        owner = self._bind_owner(user_name="owner12306")
        railway_cookie_file = cfg.user_session_cookies_file(owner["user_id"])
        railway_cookie_file.parent.mkdir(parents=True, exist_ok=True)
        railway_cookie_file.write_text("live-12306-session-cookies", encoding="utf-8")

        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "LogoutPass!2026"), \
                patch.object(login_service, "logout") as railway_logout:
            # 设备 A 与设备 B 分别通过口令登录
            st, _, cookies_a, _ = _req(
                "POST", "/api/gate/login",
                json_body={"password": "LogoutPass!2026"},
                headers={"host": "train.example.com:8443", "x-forwarded-proto": "https"},
            )
            self.assertEqual(st, 200)
            gate_a, _ = _extract_cookie(cookies_a, access_gate.GATE_COOKIE)
            sid_a, _ = _extract_cookie(cookies_a, "session_id")

            st, _, cookies_b, _ = _req("POST", "/api/gate/login", json_body={"password": "LogoutPass!2026"})
            self.assertEqual(st, 200)
            sid_b, _ = _extract_cookie(cookies_b, "session_id")

            # 设备 A 在 HTTPS 下点退出：双清 session_id 与 gate_token，Cookie 删除属性与写入严格一致
            st, hdrs, del_cookies, body = _req(
                "POST", "/api/auth/logout",
                cookies={access_gate.GATE_COOKIE: gate_a, "session_id": sid_a},
                headers={
                    "host": "train.example.com:8443",
                    "origin": "https://train.example.com:8443",
                    "x-forwarded-proto": "https",
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            self.assertEqual(json.loads(body), {"ok": True, "gate_enabled": True})

            _, del_sid_raw = _extract_cookie(del_cookies, "session_id")
            _, del_gate_raw = _extract_cookie(del_cookies, access_gate.GATE_COOKIE)
            for raw in (del_sid_raw, del_gate_raw):
                self.assertIn("Max-Age=0", raw)
                self.assertIn("HttpOnly", raw)
                self.assertIn("SameSite=lax", raw)
                self.assertIn("Path=/", raw)
                self.assertIn("Secure", raw)

            # 服务端仅删除设备 A 会话，保留设备 B 会话，且绝不动后台 12306 session.cookies
            self.assertIsNone(sessions_store.resolve_session(sid_a))
            self.assertIsNotNone(sessions_store.resolve_session(sid_b))
            railway_logout.assert_not_called()
            self.assertEqual(railway_cookie_file.read_text(encoding="utf-8"), "live-12306-session-cookies")

            # 退出后刷新 /gate 或访问 /、/api/auth/me 均不会自动回登
            st, _, _, html_body = _req("GET", "/gate")
            self.assertEqual(st, 200)
            self.assertIn("京津通访问验证", html_body.decode("utf-8"))
            st, hdrs, _, _ = _req("GET", "/")
            self.assertEqual(st, 302)
            self.assertEqual(hdrs.get("location"), "/gate?next=%2F")
            st, hdrs, _, _ = _req("GET", "/api/auth/me")
            self.assertEqual(st, 401)
            self.assertEqual(hdrs.get("x-auth-required"), "gate")

            # HTTP 模式下退出删除 Cookie 不带 Secure
            st, _, del_http, _ = _req("POST", "/api/auth/logout", cookies={access_gate.GATE_COOKIE: gate_a, "session_id": sid_b})
            self.assertEqual(st, 200)
            for name in ("session_id", access_gate.GATE_COOKIE):
                _, raw = _extract_cookie(del_http, name)
                self.assertIn("Max-Age=0", raw)
                self.assertIn("HttpOnly", raw)
                self.assertNotIn("Secure", raw)

        # 未开启口令锁时退出仅清 session_id，不发送 gate_token 删除头，返回 gate_enabled=False
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", ""):
            sid_local = sessions_store.create_session(owner["user_id"])
            st, _, del_local, body_local = _req("POST", "/api/auth/logout", cookies={"session_id": sid_local})
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body_local), {"ok": True, "gate_enabled": False})
            self.assertIsNone(sessions_store.resolve_session(sid_local))
            self.assertIn("Max-Age=0", _extract_cookie(del_local, "session_id")[1])
            self.assertIsNone(_extract_cookie(del_local, access_gate.GATE_COOKIE)[0])

    def test_sessions_store_anti_bloat_on_repeated_login_and_ephemeral_clients(self) -> None:
        owner = self._bind_owner(user_name="owner12306")

        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "BloatGuard!2026"):
            # 1. 单浏览器反复登录-退出 10 轮：sessions.json 始终只有 1 条活跃会话
            for _ in range(10):
                st, _, cookies, _ = _req("POST", "/api/gate/login", json_body={"password": "BloatGuard!2026"})
                self.assertEqual(st, 200)
                gate_tok, _ = _extract_cookie(cookies, access_gate.GATE_COOKIE)
                sid, _ = _extract_cookie(cookies, "session_id")
                self.assertEqual(len(sessions_store._read()["sessions"]), 1)
                st, _, _, _ = _req("GET", "/api/auth/me", cookies={access_gate.GATE_COOKIE: gate_tok, "session_id": sid})
                self.assertEqual(st, 200)
                self.assertEqual(len(sessions_store._read()["sessions"]), 1)
                st, _, _, _ = _req("POST", "/api/auth/logout", cookies={access_gate.GATE_COOKIE: gate_tok, "session_id": sid})
                self.assertEqual(st, 200)
                self.assertEqual(len(sessions_store._read()["sessions"]), 0)

            # 2. 即使 session_idle_seconds=None 且持续从无 Cookie 新客户端重登，口令会话数受上限严格约束，且不挤掉已有扫码会话
            scan_sid = sessions_store.create_session(owner["user_id"], user_agent="scan-browser", source="scan")
            with patch.object(sessions_store, "MAX_GATE_SESSIONS_PER_USER", 4):
                issued: list[str] = []
                for _ in range(12):
                    st, _, cookies, _ = _req("POST", "/api/gate/login", json_body={"password": "BloatGuard!2026"})
                    self.assertEqual(st, 200)
                    sid, _ = _extract_cookie(cookies, "session_id")
                    self.assertIsNotNone(sid)
                    issued.append(sid)
                saved = sessions_store._read()["sessions"]
                gate_saved = [s for s in saved if s.get("source") == "gate"]
                self.assertEqual(len(gate_saved), 4)
                self.assertIsNone(sessions_store.resolve_session(issued[0]))
                self.assertIsNotNone(sessions_store.resolve_session(issued[-1]))
                self.assertIsNotNone(sessions_store.resolve_session(scan_sid))

    def test_expired_owner_session_replaced_corrupted_storage_and_https_temp_cookie_clear(self) -> None:
        owner = self._bind_owner(user_name="owner12306")
        self.assertTrue(callable(access_gate.is_https_request))

        # 1. 已过期的 owner 会话在重新口令登录后应替换为新会话
        with patch.object(app_settings, "get_session_idle_seconds", return_value=60), \
                patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "EdgeGuard!2026"):
            expired_sid = sessions_store.create_session(owner["user_id"], source="gate")
            data = sessions_store._read()
            data["sessions"][-1]["last_seen_at"] = "2020-01-01T00:00:00"
            sessions_store._write(data)
            self.assertIsNone(sessions_store.resolve_session(expired_sid))

            st, _, cookies, _ = _req(
                "POST", "/api/gate/login",
                json_body={"password": "EdgeGuard!2026", "next": "/auth.html"},
                cookies={"session_id": expired_sid},
            )
            self.assertEqual(st, 200)
            fresh_sid, _ = _extract_cookie(cookies, "session_id")
            self.assertIsNotNone(fresh_sid)
            self.assertNotEqual(fresh_sid, expired_sid)
            self.assertIsNotNone(sessions_store.resolve_session(fresh_sid))

        # 2. owner_id 含异常空格或白名单 user_name_12306 为空白时均绝不自动签发
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "EdgeGuard!2026"):
            owner_store._store.write({"version": 1, "owner_user_id": f" {owner['user_id']} ", "claimed_at": None, "claimed_by_invite_code": None})
            self.assertIsNone(access_gate.resolve_gate_auto_owner_id())

            owner_store._store.write({"version": 1, "owner_user_id": owner["user_id"], "claimed_at": None, "claimed_by_invite_code": None})
            wl = whitelist_store._read()
            wl["users"][0]["user_name_12306"] = "   "
            whitelist_store._write(wl)
            self.assertIsNone(access_gate.resolve_gate_auto_owner_id())

        # 3. owner.json 格式损坏：/api/gate/login 不抛 500 且不发会话；/api/auth/me 与 /api/auth/scan-start 返回 503 且 0 调 12306
        owner_store._store.write([])
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "EdgeGuard!2026"), \
                patch.object(login_service, "start_login_async", side_effect=AssertionError("存储异常时禁止扫码")) as scan_mock:
            st, _, cookies, body = _req("POST", "/api/gate/login", json_body={"password": "EdgeGuard!2026", "next": "/auth.html"})
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body), {"ok": True, "next": "/auth.html"})
            gate_tok, _ = _extract_cookie(cookies, access_gate.GATE_COOKIE)
            self.assertIsNotNone(gate_tok)
            self.assertIsNone(_extract_cookie(cookies, "session_id")[0])

            st, hdrs, _, _ = _req("GET", "/api/auth/me", cookies={access_gate.GATE_COOKIE: gate_tok})
            self.assertEqual(st, 503)
            self.assertEqual(hdrs.get("cache-control"), "no-store")

            st, hdrs, _, _ = _req("POST", "/api/auth/scan-start", cookies={access_gate.GATE_COOKIE: gate_tok})
            self.assertEqual(st, 503)
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            scan_mock.assert_not_called()

        # 4. HTTPS 反代下取消扫码清除 SCAN_TEMP_COOKIE 与写入属性严格一致
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "EdgeGuard!2026"):
            gate_tok = access_gate.issue_gate_token()
            st, _, del_cookies, _ = _req(
                "POST", "/api/auth/scan-cancel",
                cookies={access_gate.GATE_COOKIE: gate_tok},
                headers={
                    "host": "train.example.com:8443",
                    "origin": "https://train.example.com:8443",
                    "x-forwarded-proto": "https",
                },
            )
            self.assertEqual(st, 200)
            _, temp_raw = _extract_cookie(del_cookies, auth_router.SCAN_TEMP_COOKIE)
            for attr in ("Max-Age=0", "HttpOnly", "SameSite=lax", "Path=/", "Secure"):
                self.assertIn(attr, temp_raw)


if __name__ == "__main__":
    unittest.main()
