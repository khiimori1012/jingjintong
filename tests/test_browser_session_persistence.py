"""验证网页长期登录、打开时续期，以及退出网页不会清掉抢票凭据。"""
import asyncio
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from email.message import Message
from http.cookiejar import MozillaCookieJar
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.request import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI

from app import access_gate, app_settings, config as cfg, login_service, owner_store
from app import scheduling, sessions_store, whitelist_store
from app.routers import auth
from app.store import JSONStore


class BrowserSessionPersistenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.patch(cfg, "USERS_DIR", self.base / "users")
        self.patch(cfg, "RUNTIME_USERS_DIR", self.base / "runtime")
        for module, name, default in (
            (app_settings, "settings", {"session_idle_seconds": None}),
            (sessions_store, "sessions", {"sessions": []}),
            (whitelist_store, "whitelist", {"users": []}),
            (owner_store, "owner", {}),
        ):
            self.patch(module, "_store", JSONStore(self.base / (name + ".json"), default))
        self.patch(login_service.requests.sessions.Session, "request",
                   side_effect=AssertionError("离线测试禁止访问 12306"))
        self.app = FastAPI()
        self.app.include_router(auth.router)

    def patch(self, obj, name, *args, **kwargs):
        p = patch.object(obj, name, *args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def existing_login(self):
        entry = whitelist_store.add_whitelist(user_name_12306="persistent-account")
        owner_store.claim_owner(entry["user_id"])
        return entry, sessions_store.create_session(entry["user_id"])

    def call(self, path="/api/auth/me", cookie=None, method="GET"):
        async def request():
            messages = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                messages.append(message)

            headers = [(b"cookie", cookie.encode())] if cookie else []
            await self.app({
                "type": "http", "asgi": {"version": "3.0"},
                "http_version": "1.1", "scheme": "http", "method": method,
                "path": path, "raw_path": path.encode(), "root_path": "",
                "query_string": b"", "headers": headers,
                "client": ("127.0.0.1", 1), "server": ("test", 80),
            }, receive, send)
            start = next(m for m in messages if m["type"] == "http.response.start")
            body = b"".join(m.get("body", b"") for m in messages
                            if m["type"] == "http.response.body")
            cookies = SimpleCookie()
            for key, value in start["headers"]:
                if key.lower() == b"set-cookie":
                    cookies.load(value.decode())
            return start["status"], json.loads(body), cookies

        return asyncio.run(request())

    def assert_persistent_cookie(self, cookies, sid=None, lifetime=365 * 24 * 3600):
        self.assertIn("session_id", cookies)
        cookie = cookies["session_id"]
        self.assertEqual(int(cookie["max-age"]), lifetime)
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "lax")
        self.assertEqual(cookie["path"], "/")
        headers = Message()
        headers.add_header("Set-Cookie", cookie.OutputString())
        cookie_file = str(self.base / "browser.cookies")
        jar = MozillaCookieJar(cookie_file)
        jar.extract_cookies(SimpleNamespace(info=lambda: headers),
                            Request("http://localhost:12306/api/auth/me"))
        jar.save()
        reopened = MozillaCookieJar(cookie_file)
        reopened.load()
        self.assertEqual(len(reopened), 1)
        saved = next(iter(reopened))
        self.assertFalse(saved.discard)
        self.assertEqual(saved.value, cookie.value)
        self.assertAlmostEqual(saved.expires - time.time(), lifetime, delta=10)
        if sid is not None:
            self.assertEqual(cookie.value, sid)

    def test_existing_login_survives_store_reopen_and_gets_persistent_cookie(self):
        _, sid = self.existing_login()
        store = sessions_store._store
        with patch.object(sessions_store, "_store", JSONStore(store.path, {"sessions": []})):
            code, body, cookies = self.call(cookie="session_id=" + sid)
        self.assertEqual(code, 200)
        self.assertTrue(body["logged_in"])
        self.assert_persistent_cookie(cookies, sid)

    def test_opening_page_renews_existing_login_without_creating_a_new_one(self):
        _, sid = self.existing_login()
        data = sessions_store._store.read()
        old_seen = (datetime.now() - timedelta(days=2)).isoformat(timespec="seconds")
        data["sessions"][0]["last_seen_at"] = old_seen
        sessions_store._store.write(data)
        _, body, cookies = self.call(cookie="session_id=" + sid)
        self.assertTrue(body["logged_in"])
        self.assert_persistent_cookie(cookies, sid)
        saved = sessions_store._store.read()["sessions"]
        self.assertEqual(len(saved), 1)
        self.assertNotEqual(saved[0]["last_seen_at"], old_seen)

    def test_seven_and_thirty_day_idle_limits_are_preserved(self):
        _, sid = self.existing_login()
        for lifetime in (7 * 24 * 3600, 30 * 24 * 3600):
            with self.subTest(lifetime=lifetime):
                app_settings.set_session_idle_seconds(lifetime)
                _, body, cookies = self.call(cookie="session_id=" + sid)
                self.assertTrue(body["logged_in"])
                self.assert_persistent_cookie(cookies, sid, lifetime)

    def test_anonymous_and_unknown_sessions_cannot_gain_login(self):
        for cookie in (None, "session_id=unknown"):
            with self.subTest(cookie=cookie):
                code, body, cookies = self.call(cookie=cookie)
                self.assertEqual(code, 200)
                self.assertFalse(body["logged_in"])
                self.assertNotIn("session_id", cookies)
                self.assertEqual(sessions_store._store.read()["sessions"], [])

    def test_expired_session_cannot_be_renewed(self):
        _, sid = self.existing_login()
        app_settings.set_session_idle_seconds(7 * 24 * 3600)
        data = sessions_store._store.read()
        data["sessions"][0]["last_seen_at"] = (datetime.now() - timedelta(days=8)).isoformat()
        sessions_store._store.write(data)
        _, body, cookies = self.call(cookie="session_id=" + sid)
        self.assertFalse(body["logged_in"])
        self.assertNotIn("session_id", cookies)

    def test_disabled_user_cannot_renew_login(self):
        entry, sid = self.existing_login()
        data = whitelist_store._read()
        for row in data["users"]:
            if row.get("user_id") == entry["user_id"]:
                row["disabled"] = True
        whitelist_store._write(data)
        _, body, cookies = self.call(cookie="session_id=" + sid)
        self.assertFalse(body["logged_in"])
        self.assertNotIn("session_id", cookies)

    def test_deleted_session_cannot_be_restored(self):
        _, sid = self.existing_login()
        sessions_store.delete_session(sid)
        _, body, cookies = self.call(cookie="session_id=" + sid)
        self.assertFalse(body["logged_in"])
        self.assertNotIn("session_id", cookies)

    def scan(self):
        temp_id = "pending_" + "b" * 32
        with patch.object(login_service, "login_status", return_value={"result": "success", "account_name": "persistent-account"}), \
                patch.object(auth, "_migrate_temp_runtime"), \
                patch.object(scheduling, "reload_jobs"):
            return self.call("/api/auth/scan-status", cookie="scan_temp_id=" + temp_id)

    def test_approved_account_scan_saves_persistent_login(self):
        self.existing_login()
        code, body, cookies = self.scan()
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "ok")
        self.assert_persistent_cookie(cookies)
        self.assertIsNotNone(sessions_store.resolve_session(cookies["session_id"].value))

    def test_first_owner_scan_saves_persistent_login(self):
        code, body, cookies = self.scan()
        self.assertEqual(code, 200)
        self.assertTrue(body["first_owner"])
        self.assert_persistent_cookie(cookies)

    def test_web_logout_preserves_railway_login_and_saved_tasks(self):
        entry, sid = self.existing_login()
        railway = cfg.user_session_cookies_file(entry["user_id"])
        railway.parent.mkdir(parents=True, exist_ok=True)
        railway.write_text("synthetic-railway-login")
        routes = cfg.user_routes_file(entry["user_id"])
        routes.parent.mkdir(parents=True, exist_ok=True)
        routes.write_text('{"routes": [{"name": "keep-task"}]}')
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", ""), \
                patch.object(login_service, "logout") as railway_logout:
            code, body, cookies = self.call("/api/auth/logout", cookie="session_id=" + sid, method="POST")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertIs(body["gate_enabled"], False)
        self.assertIsNone(sessions_store.resolve_session(sid))
        self.assertEqual(cookies["session_id"]["max-age"], "0")
        self.assertTrue(cookies["session_id"]["httponly"])
        self.assertEqual(cookies["session_id"]["samesite"], "lax")
        self.assertNotIn(access_gate.GATE_COOKIE, cookies)
        railway_logout.assert_not_called()
        self.assertEqual(railway.read_text(), "synthetic-railway-login")
        self.assertEqual(json.loads(routes.read_text())["routes"][0]["name"], "keep-task")

    def test_direct_router_requires_valid_gate_token_when_gate_enabled(self):
        entry = whitelist_store.add_whitelist(user_name_12306="persistent-account")
        owner_store.claim_owner(entry["user_id"])
        with patch.object(cfg, "REMOTE_ACCESS_PASSWORD", "DirectRouterPass#1"):
            for bad_cookie in (None, f"{access_gate.GATE_COOKIE}=forged.token"):
                code, body, cookies = self.call("/api/auth/me", cookie=bad_cookie)
                self.assertEqual(code, 200)
                self.assertFalse(body["logged_in"])
                self.assertNotIn("session_id", cookies)
            valid_gate = access_gate.issue_gate_token()
            code, body, cookies = self.call("/api/auth/me", cookie=f"{access_gate.GATE_COOKIE}={valid_gate}")
            self.assertEqual(code, 200)
            self.assertTrue(body["logged_in"])
            self.assertEqual(body["user_id"], entry["user_id"])
            self.assert_persistent_cookie(cookies)

    def test_gate_sessions_cap_prunes_legacy_lru_keeps_scan_and_handles_aware_timestamps(self):
        entry = whitelist_store.add_whitelist(user_name_12306="persistent-account")
        other = whitelist_store.add_whitelist(user_name_12306="other-account")
        uid = entry["user_id"]
        now = datetime.now()
        old_time = (now - timedelta(days=10)).isoformat(timespec="seconds")
        mid_time = (now - timedelta(days=5)).isoformat(timespec="seconds")
        recent_time = (now - timedelta(hours=1)).isoformat(timespec="seconds")
        future_time = (now + timedelta(hours=2)).isoformat(timespec="seconds")
        aware_time = "2026-12-09T12:00:00+08:00"

        sessions_store._write({
            "version": 1,
            "sessions": [
                {"session_id": "legacy-v1", "user_id": uid, "source": "gate", "created_at": recent_time, "last_seen_at": recent_time},
                {"session_id": "other-aware", "user_id": other["user_id"], "source": "scan", "identity_version": 2, "created_at": aware_time, "last_seen_at": aware_time},
                {"session_id": "keep-scan", "user_id": uid, "source": "scan", "identity_version": 2, "created_at": old_time, "last_seen_at": old_time},
                {"session_id": "active-old-created", "user_id": uid, "source": "gate", "identity_version": 2, "created_at": old_time, "last_seen_at": recent_time},
                {"session_id": "stale-mid", "user_id": uid, "source": "gate", "identity_version": 2, "created_at": mid_time, "last_seen_at": mid_time},
                {"session_id": "future-skew", "user_id": uid, "source": "gate", "identity_version": 2, "created_at": future_time, "last_seen_at": future_time},
            ],
        })
        with patch.object(sessions_store, "MAX_GATE_SESSIONS_PER_USER", 3):
            newest = sessions_store.create_session(uid, user_agent="new-device", source="gate")
        saved_ids = [s["session_id"] for s in sessions_store._read()["sessions"]]
        self.assertNotIn("legacy-v1", saved_ids)
        self.assertNotIn("stale-mid", saved_ids)
        self.assertIn("other-aware", saved_ids)
        self.assertIn("keep-scan", saved_ids)
        self.assertIn("active-old-created", saved_ids)
        self.assertIn("future-skew", saved_ids)
        self.assertIn(newest, saved_ids)

        # 未开口令锁的正常扫码会话不受口令上限影响（即使显式永不过期，35 条扫码会话全部保留）
        sessions_store._write({"version": 1, "sessions": []})
        scan_ids = [sessions_store.create_session(uid, source="scan") for _ in range(35)]
        self.assertEqual(len(sessions_store._read()["sessions"]), 35)
        self.assertIsNotNone(sessions_store.resolve_session(scan_ids[0]))
        self.assertIsNotNone(sessions_store.resolve_session(scan_ids[-1]))

        # purge_expired 在显式永不过期时也会回收旧版无效会话，并兼容带时区时间戳
        sessions_store._write({
            "version": 1,
            "sessions": [
                {"session_id": "legacy-old", "user_id": uid, "created_at": aware_time, "last_seen_at": aware_time},
                {"session_id": "valid-aware", "user_id": uid, "identity_version": 2, "created_at": aware_time, "last_seen_at": aware_time},
            ],
        })
        self.assertEqual(sessions_store.purge_expired(), 1)
        self.assertEqual([s["session_id"] for s in sessions_store._read()["sessions"]], ["valid-aware"])


if __name__ == "__main__":
    unittest.main()
