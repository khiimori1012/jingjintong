"""登录失效未恢复期间「每日重提醒」的行为测试。

支持 `python3 -m unittest discover -s tests`（不污染全局 sys.modules）以及直接运行本文件。
"""
import hashlib
import json
import sys
import tempfile
import types
import unittest
from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

UID = "user_abc1"


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


class LoginRenotifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)

        stub_mods: dict[str, types.ModuleType] = {}
        try:
            import ticket_app  # noqa: F401
        except ImportError:
            t_app = types.ModuleType("ticket_app")
            t_cfg = types.ModuleType("ticket_app.configuration")
            t_cfg.load_config = lambda *a, **k: object()
            t_cli = types.ModuleType("ticket_app.client")
            t_cli.RailwayClient = object
            t_app.configuration = t_cfg
            t_app.client = t_cli
            stub_mods.update({
                "ticket_app": t_app,
                "ticket_app.configuration": t_cfg,
                "ticket_app.client": t_cli,
            })

        try:
            import apscheduler  # noqa: F401
        except ImportError:
            class _FakeScheduler:
                def __init__(self, *a, **k):
                    self.running = False
                    self.jobs = {}

                def add_job(self, func, *a, id=None, **k):
                    self.jobs[id] = func

                def add_listener(self, *a, **k):
                    pass

                def get_jobs(self):
                    return []

                def start(self):
                    self.running = True

            ap = types.ModuleType("apscheduler")
            ap_ev = types.ModuleType("apscheduler.events")
            ap_ev.EVENT_JOB_ERROR = "job_error"
            ap_sched = types.ModuleType("apscheduler.schedulers")
            ap_async = types.ModuleType("apscheduler.schedulers.asyncio")
            ap_async.AsyncIOScheduler = _FakeScheduler
            ap_trig = types.ModuleType("apscheduler.triggers")
            ap_cron = types.ModuleType("apscheduler.triggers.cron")
            ap_cron.CronTrigger = lambda *a, **k: ("cron", a, k)
            stub_mods.update({
                "apscheduler": ap,
                "apscheduler.events": ap_ev,
                "apscheduler.schedulers": ap_sched,
                "apscheduler.schedulers.asyncio": ap_async,
                "apscheduler.triggers": ap_trig,
                "apscheduler.triggers.cron": ap_cron,
            })

        try:
            import requests  # noqa: F401
        except ImportError:
            req = types.ModuleType("requests")
            req.RequestException = type("RequestException", (Exception,), {})
            req.exceptions = types.SimpleNamespace(RequestException=req.RequestException)
            req.Session = object
            req.sessions = types.SimpleNamespace(Session=object)
            stub_mods["requests"] = req

        if stub_mods:
            self._stack.enter_context(patch.dict(sys.modules, stub_mods))

        import app.login_service as ls
        import app.scheduling as sched

        self.ls = ls
        self.sched = sched
        self.pushes: list[tuple[str, str, str, str]] = []
        self.next_date_ret = {"value": "2026-06-20"}

        def _fake_push(user_id, event, title, body):
            self.pushes.append((user_id, event, title, body))
            return {"event": event, "subscribed": True, "results": {"test": True}}

        import app.notifier as notifier_mod
        self.notifier = notifier_mod
        self._stack.enter_context(patch.object(notifier_mod, "push", side_effect=_fake_push))
        self._stack.enter_context(patch.object(notifier_mod, "skip_reason", return_value=None))
        self._stack.enter_context(
            patch.object(notifier_mod, "was_accepted", side_effect=lambda r: any((r or {}).get("results", {}).values()))
        )
        self._stack.enter_context(
            patch.object(sched.grab_runner, "next_target_date", side_effect=lambda uid, route, **k: self.next_date_ret["value"])
        )
        self._stack.enter_context(
            patch.object(sched.whitelist_store, "all_user_ids", return_value=[UID])
        )
        self._stack.enter_context(
            patch.object(sched.rs, "list_routes", return_value=[{"name": "R1", "enabled": True}])
        )
        self.addCleanup(lambda: ls.forget_state(UID))
        ls.forget_state(UID)

    def _reset_state(self, **overrides) -> None:
        self.ls.forget_state(UID)
        if overrides:
            self.ls._state_set(UID, **overrides)

    def _run_renotify(self, now: datetime) -> int:
        before = len(self.pushes)
        self.sched._login_renotify_all(now=now)
        return len(self.pushes) - before

    def test_renotify_due_pure(self) -> None:
        now = datetime(2026, 6, 15, 10, 0, 0)
        h = lambda hrs: now - timedelta(hours=hrs)  # noqa: E731
        self.assertFalse(self.sched._renotify_due(h(1), h(1), now))
        self.assertTrue(self.sched._renotify_due(h(25), h(25), now))
        self.assertFalse(self.sched._renotify_due(h(25), h(5), now))
        self.assertTrue(self.sched._renotify_due(h(25), h(21), now))
        self.assertTrue(self.sched._renotify_due(h(25), None, now))
        self.assertTrue(self.sched._renotify_due(None, h(25), now))
        self.assertFalse(self.sched._renotify_due(None, None, now))

    def test_first_alert_dedup(self) -> None:
        self._reset_state()
        self.ls.mark_business_failed(UID, "check_session=False")
        self.assertEqual(len(self.pushes), 1)
        self.assertEqual(self.pushes[0][1], "login")
        self.assertIn("🚨", self.pushes[0][2])
        st = self.ls.business_failed_state(UID)
        self.assertTrue(st is not None and st["failed_since"])
        self.ls.mark_business_failed(UID, "check_session=False")
        self.assertEqual(len(self.pushes), 1)

    def test_night_alert_is_sent_in_the_morning(self) -> None:
        failed_at = datetime(2026, 11, 24, 23, 30)
        morning = datetime(2026, 11, 25, 10)
        self._reset_state()
        with patch.object(self.notifier, "push", return_value={"results": {}}):
            self.ls.mark_business_failed(UID, "夜间掉线")
        state = self.ls.business_failed_state(UID)
        self.assertFalse(state["notified"])
        self.assertIsNone(state["last_notified_at"])
        self.ls._state_set(UID, business_failed_at=_iso(failed_at))
        self.assertEqual(self._run_renotify(morning), 1)
        self.assertEqual(self.ls.business_failed_state(UID)["last_notified_at"], _iso(morning))
        self.assertEqual(self._run_renotify(morning), 0)

    def test_renotify_daily_once_and_stop_on_recovery(self) -> None:
        t0 = datetime(2026, 6, 15, 9, 0, 0)
        self._reset_state(
            business_failed=True,
            business_failed_reason="check_session=False",
            business_failed_at=_iso(t0),
            notified_logout=True,
            last_logout_notified_at=_iso(t0),
        )
        self.next_date_ret["value"] = "2026-06-20"
        self.assertEqual(self._run_renotify(t0 + timedelta(hours=1)), 0)
        self.assertEqual(self._run_renotify(t0 + timedelta(hours=25)), 1)
        body = self.pushes[-1][3]
        self.assertIn("1 天", body)
        self.assertIn("2026-06-20", body)
        self.assertIn("⏰", self.pushes[-1][2])
        self.assertEqual(self._run_renotify(t0 + timedelta(hours=25, minutes=5)), 0)
        self.assertEqual(self._run_renotify(t0 + timedelta(hours=49)), 1)
        self.ls.mark_business_ok(UID)
        self.assertIsNone(self.ls.business_failed_state(UID))
        self.assertEqual(self._run_renotify(t0 + timedelta(hours=73)), 0)

    def test_no_next_grab_date_branch(self) -> None:
        t0 = datetime(2026, 6, 15, 9, 0, 0)
        self._reset_state(
            business_failed=True,
            business_failed_reason="x",
            business_failed_at=_iso(t0),
            notified_logout=True,
            last_logout_notified_at=_iso(t0),
        )
        self.next_date_ret["value"] = None
        self.assertEqual(self._run_renotify(t0 + timedelta(hours=25)), 1)
        self.assertIn("没有启用中的临近抢票任务", self.pushes[-1][3])
        self.ls.mark_business_ok(UID)

    def test_restart_no_same_day_duplicate(self) -> None:
        t_restart = datetime(2026, 6, 16, 8, 0, 0)
        self.ls.forget_state(UID)
        self.ls.mark_business_failed_silent(UID, "startup self-check")
        self.assertIsNotNone(self.ls.business_failed_state(UID))
        self.ls._state_set(UID, business_failed_at=_iso(t_restart), last_logout_notified_at=_iso(t_restart))
        self.assertEqual(self._run_renotify(t_restart + timedelta(hours=3)), 0)
        self.assertEqual(self._run_renotify(t_restart + timedelta(hours=25)), 1)
        self.ls.mark_business_ok(UID)

    def test_public_url_link_appended_to_all_five_login_expired_notices(self) -> None:
        from app import config as cfg
        from app import grab_runner

        self.assertEqual(cfg.normalize_public_url("https://train.example.com:8443/"), "https://train.example.com:8443")
        self.assertEqual(cfg.normalize_public_url("http://192.168.1.2:12306///"), "http://192.168.1.2:12306")
        self.assertEqual(cfg.normalize_public_url("javascript:alert(1)"), "")
        self.assertEqual(cfg.normalize_public_url("ftp://example.com"), "")
        self.assertEqual(cfg.normalize_public_url("https://a.com\n[bad](x)"), "")

        # 未配置 APP_PUBLIC_URL 时不附多余空行
        with patch.object(cfg, "APP_PUBLIC_URL", ""):
            self.assertEqual(self.notifier.web_ui_link_suffix(), "")
            self._reset_state()
            self.ls.mark_business_failed(UID, "check_session=False")
            self.assertFalse(self.pushes[-1][3].endswith("\n"))
            self.assertNotIn("打开京津通重新登录", self.pushes[-1][3])

        # 配置 APP_PUBLIC_URL 后 5 处登录失效推送全部附直达 Markdown 链接
        expected_link = "\n[打开京津通重新登录](https://train.example.com:8443)"
        with tempfile.TemporaryDirectory() as tmpdir, \
                patch.object(cfg, "APP_PUBLIC_URL", "https://train.example.com:8443/"), \
                patch.object(cfg, "RUNTIME_USERS_DIR", Path(tmpdir) / "runtime"), \
                patch.object(cfg, "USERS_DIR", Path(tmpdir) / "users"):
            # 1. 登录失效首次通知
            self.pushes.clear()
            self._reset_state()
            self.ls.mark_business_failed(UID, "check_session=False")
            self.assertTrue(self.pushes[-1][3].endswith(expected_link))

            # 2. 每日 10:00 复推
            self.pushes.clear()
            t0 = datetime(2026, 6, 15, 9, 0, 0)
            self._reset_state(
                business_failed=True,
                business_failed_reason="check_session=False",
                business_failed_at=_iso(t0),
                notified_logout=True,
                last_logout_notified_at=_iso(t0),
            )
            self.assertEqual(self._run_renotify(t0 + timedelta(hours=25)), 1)
            self.assertTrue(self.pushes[-1][3].endswith(expected_link))

            # 3. 启动自检失效通知
            self.pushes.clear()
            self._reset_state()
            cookie_file = cfg.user_session_cookies_file(UID)
            cookie_file.parent.mkdir(parents=True, exist_ok=True)
            cookie_file.write_text("startup-expired-cookie", encoding="utf-8")
            with patch.object(self.sched.booking_session, "is_booking_active", return_value=False), \
                    patch.object(self.ls, "authed_session", return_value=nullcontext(object())), \
                    patch.object(self.ls, "check_session_with_recovery", return_value=False):
                self.sched._startup_login_check_all()
            self.assertEqual(len(self.pushes), 1)
            self.assertTrue(self.pushes[-1][3].endswith(expected_link))

            # 4. 开售前登录失效提醒
            self.pushes.clear()
            self.sched._sale_alert_stores.pop(UID, None)
            self.addCleanup(lambda: self.sched._sale_alert_stores.pop(UID, None))
            route = {"name": "home-link", "enabled": True, "start_at": "13:00:00"}
            with patch.object(self.sched.rs, "list_routes", return_value=[route]), \
                    patch.object(self.sched.rs, "cron_for", return_value="55 12 * * *"), \
                    patch.object(self.sched.grab_runner, "scheduled_skip_reason", return_value=None), \
                    patch.object(self.sched.scheduler, "get_job", return_value=object()), \
                    patch.object(self.sched.booking_session, "is_booking_active", return_value=False), \
                    patch.object(self.ls, "check_session_live", return_value=(False, "logged_out")), \
                    patch.object(self.sched.order_history, "order_refresh_issue", return_value=None), \
                    patch.object(self.sched.grab_history, "list_in_range", return_value=[]):
                self.sched.check_sale_alerts(datetime(2026, 10, 8, 12, 15))
            self.assertEqual(len(self.pushes), 1)
            self.assertTrue(self.pushes[-1][3].endswith(expected_link))

            # 5. 开抢时登录失效提醒
            self.pushes.clear()
            grab_runner._notify_grab_result(
                UID,
                {"name": "home-link", "from": "北京南", "to": "天津", "trains": ["C2595"]},
                "2026-10-22",
                {"status": "login_required", "dry_run": False},
                1,
            )
            self.assertEqual(len(self.pushes), 1)
            self.assertTrue(self.pushes[-1][3].endswith(expected_link))

    def test_persisted_logout_notice_prevents_duplicate_on_restart_and_resets_on_new_cookie(self) -> None:
        from app import config as cfg

        with tempfile.TemporaryDirectory() as tmpdir, \
                patch.object(cfg, "RUNTIME_USERS_DIR", Path(tmpdir) / "runtime"):
            cookie_file = cfg.user_session_cookies_file(UID)
            cookie_file.parent.mkdir(parents=True, exist_ok=True)
            secret_cookie = "# Netscape HTTP Cookie File\n.12306.cn\tTRUE\t/\tFALSE\t0\tuamtk\tSECRET_COOKIE_PLAINTEXT_999\n"
            cookie_file.write_text(secret_cookie, encoding="utf-8")
            expected_sig = hashlib.sha256(cookie_file.read_bytes()).hexdigest()

            # 首次掉线推送并持久化摘要（绝不含明文 Cookie）
            self.pushes.clear()
            self._reset_state()
            self.assertTrue(self.ls.mark_business_failed(UID, "check_session=False"))
            self.assertEqual(len(self.pushes), 1)

            state_file = cfg.user_logout_notice_file(UID)
            self.assertTrue(state_file.exists())
            raw_text = state_file.read_text(encoding="utf-8")
            self.assertNotIn("SECRET_COOKIE_PLAINTEXT_999", raw_text)
            self.assertNotIn("uamtk", raw_text)
            saved = json.loads(raw_text)
            self.assertEqual(saved["cookie_sig"], expected_sig)
            self.assertTrue(saved["notified"])
            self.assertTrue(saved["failed_since"])
            self.assertTrue(saved["last_notified_at"])

            # 清空全部进程内存态（模拟容器重启/热重载）→ 启动自检仍标记未登录但 0 次重复推 Server 酱
            self.ls.forget_state(UID)
            self.pushes.clear()
            with patch.object(self.sched.booking_session, "is_booking_active", return_value=False), \
                    patch.object(self.ls, "authed_session", return_value=nullcontext(object())), \
                    patch.object(self.ls, "check_session_with_recovery", return_value=False):
                self.sched._startup_login_check_all()

            self.assertEqual(len(self.pushes), 0)
            self.assertFalse(self.ls.is_logged_in(UID))
            st = self.ls.business_failed_state(UID)
            self.assertIsNotNone(st)
            self.assertTrue(st["notified"])
            self.assertEqual(st["failed_since"], saved["failed_since"])
            self.assertEqual(st["last_notified_at"], saved["last_notified_at"])

            # 更换新 Cookie 文件后再重启并掉线 → 摘要变化，正常恢复推送
            cookie_file.write_text("# Netscape HTTP Cookie File\n.12306.cn\tTRUE\t/\tFALSE\t0\tuamtk\tNEW_SESSION_COOKIE_888\n", encoding="utf-8")
            new_sig = hashlib.sha256(cookie_file.read_bytes()).hexdigest()
            self.ls.forget_state(UID)
            self.pushes.clear()
            with patch.object(self.sched.booking_session, "is_booking_active", return_value=False), \
                    patch.object(self.ls, "authed_session", return_value=nullcontext(object())), \
                    patch.object(self.ls, "check_session_with_recovery", return_value=False):
                self.sched._startup_login_check_all()

            self.assertEqual(len(self.pushes), 1)
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["cookie_sig"], new_sig)

            # mark_business_ok 清理持久化状态文件
            self.ls.mark_business_ok(UID)
            self.assertFalse(state_file.exists())

            # logout 也清理持久化状态文件
            self.ls.mark_business_failed(UID, "again", confirmed=True)
            self.assertTrue(state_file.exists())
            self.ls.logout(UID)
            self.assertFalse(state_file.exists())

    def test_startup_login_check_skips_active_booking_user(self) -> None:
        from app import config as cfg

        with tempfile.TemporaryDirectory() as tmpdir, \
                patch.object(cfg, "RUNTIME_USERS_DIR", Path(tmpdir) / "runtime"):
            cookie_file = cfg.user_session_cookies_file(UID)
            cookie_file.parent.mkdir(parents=True, exist_ok=True)
            cookie_file.write_text("active-booking-cookie", encoding="utf-8")

            self.pushes.clear()
            with patch.object(self.sched.booking_session, "is_booking_active", return_value=True), \
                    patch.object(self.ls, "authed_session", side_effect=AssertionError("抢票进行中不得触发启动自检")) as sess_mock:
                self.sched._startup_login_check_all()
            sess_mock.assert_not_called()
            self.assertEqual(len(self.pushes), 0)


if __name__ == "__main__":
    unittest.main()
