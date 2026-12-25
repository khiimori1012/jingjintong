"""离线验证短暂掉线后继续原抢票任务，禁止真实查单、通知或下单。"""
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import test_login_keepalive as keepalive
from app import grab_runner as grab, login_service as login, train_schedule


@contextmanager
def saved_login():
    fixture = keepalive.KeepaliveTests("test_valid_login")
    fixture.setUp()
    try:
        yield fixture
    finally:
        fixture.doCleanups()


class LoginRecoveryRetryTests(unittest.TestCase):
    def test_temporary_exchange_failure_can_retry_after_one_minute(self):
        cases = (
            (requests.Timeout("temporary"), "network"),
            (keepalive.response(error=ValueError("HTML")), "verification"),
        )
        for failure, reason in cases:
            with self.subTest(reason=reason), saved_login() as f:
                clock = f.patch(login.time, "monotonic", return_value=100)
                before = f.path.read_bytes()
                f.post.side_effect = [keepalive.checked(False), keepalive.checked(False), failure]
                self.assertEqual(login.check_session_live("test"), (False, reason))
                self.assertIsNone(login.business_failed_state("test"))
                self.assertEqual(f.path.read_bytes(), before)
                clock.return_value = 160
                f.post.side_effect = [
                    keepalive.checked(False), keepalive.checked(False),
                    keepalive.response({"result_code": 0, "newapptk": "test-new-token"}),
                    keepalive.response({"result_code": 0}), keepalive.checked(True),
                ]
                self.assertEqual(login.check_session_live("test"), (True, None))
                f.push.assert_not_called()

    def test_accepted_credentials_are_rechecked_without_claiming_logout(self):
        with saved_login() as f:
            clock = f.patch(login.time, "monotonic", return_value=100)
            before = f.path.read_bytes()
            f.post.side_effect = [
                keepalive.checked(False), keepalive.checked(False),
                keepalive.response({"result_code": 0, "newapptk": "test-token"}),
                keepalive.response({"result_code": 0}), keepalive.checked(False),
            ]
            self.assertEqual(login.check_session_live("test"), (False, "verification"))
            self.assertIsNone(login.business_failed_state("test"))
            self.assertEqual(f.path.read_bytes(), before)
            clock.return_value = 160
            f.post.side_effect = [keepalive.checked(True)]
            self.assertEqual(login.check_session_live("test"), (True, None))
            f.push.assert_not_called()


class Clock(datetime):
    current = datetime(2026, 11, 6, 12, 55)

    @classmethod
    def now(cls, tz=None):
        return cls.current


class PreSaleLoginRetryTests(unittest.TestCase):
    def setUp(self):
        Clock.current = datetime(2026, 11, 6, 12, 55)
        self.route = {"name": "test-home", "start_at": "13:00:00", "enabled": True,
                      "from": "北京南", "to": "滨海", "trains": ["C2595"]}
        self.patch(grab, "datetime", Clock)
        self.current_route = self.patch(grab, "get_route", return_value=self.route)
        self.check = self.patch(login, "check_session_live")
        self.sleep = self.patch(grab.time_module, "sleep", side_effect=self.advance)

    def patch(self, obj, name, *args, **kwargs):
        p = patch.object(obj, name, *args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def advance(self, seconds):
        Clock.current += timedelta(seconds=seconds)

    def test_network_recovers_and_next_check_succeeds(self):
        self.check.side_effect = [(False, "network"), (True, None)]
        self.assertEqual(grab._check_login_before_sale("test", self.route), (True, None))
        self.assertEqual(self.check.call_count, 2)
        self.sleep.assert_called_once_with(60)

    def test_wait_allows_a_fresh_scan_to_resume_the_same_task(self):
        self.check.side_effect = [(False, "logged_out"), (True, None)]
        self.assertEqual(grab._check_login_before_sale("test", self.route), (True, None))
        self.sleep.assert_called_once_with(60)

    def test_persistent_failure_is_limited_to_three_checks(self):
        self.check.return_value = (False, "network")
        self.assertEqual(grab._check_login_before_sale("test", self.route), (False, "network"))
        self.assertEqual(self.check.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)

    def test_no_saved_login_does_not_wait(self):
        self.check.return_value = (False, "no_cookies")
        self.assertEqual(grab._check_login_before_sale("test", self.route), (False, "no_cookies"))
        self.check.assert_called_once()
        self.sleep.assert_not_called()

    def test_dry_run_does_not_wait_for_retries(self):
        self.check.return_value = (False, "network")
        self.assertEqual(grab._check_login_before_sale("test", self.route, dry_run=True), (False, "network"))
        self.check.assert_called_once()
        self.sleep.assert_not_called()

    def test_disabled_or_deleted_route_stops_the_wait(self):
        for current in (None, {**self.route, "enabled": False}):
            with self.subTest(current=current):
                self.check.reset_mock()
                self.check.return_value = (False, "network")
                self.current_route.return_value = current
                self.assertEqual(grab._check_login_before_sale("test", self.route), (False, "cancelled"))
                self.check.assert_called_once()

    def test_cancellation_during_wait_never_launches_booking(self):
        self.check.return_value = (False, "network")
        self.current_route.return_value = None
        self.patch(grab, "scheduled_skip_reason", return_value=None)
        self.patch(grab, "resolve_passengers", return_value=["测试乘客"])
        launch = self.patch(grab.subprocess, "run")
        result = grab._run_route_locked("test", self.route, self.route["name"], Clock.current.date(),
                                        dry_run=False, start_now=False, login_only=False)
        self.assertTrue(result["skipped"])
        launch.assert_not_called()

    def test_retry_wait_keeps_thirty_seconds_before_sale(self):
        Clock.current = datetime(2026, 11, 6, 12, 59)
        self.check.side_effect = [(False, "network"), (True, None)]
        self.assertEqual(grab._check_login_before_sale("test", self.route), (True, None))
        self.sleep.assert_called_once_with(30)

    def test_near_or_after_sale_does_not_delay_the_task(self):
        self.check.return_value = (False, "network")
        for now in (datetime(2026, 11, 6, 12, 59, 45), datetime(2026, 11, 6, 13, 1)):
            with self.subTest(now=now):
                Clock.current = now
                self.assertEqual(grab._check_login_before_sale("test", self.route), (False, "network"))
        self.assertEqual(self.check.call_count, 2)
        self.sleep.assert_not_called()

    def test_recovery_continues_original_task_and_starts_booking_only_once(self):
        self.check.side_effect = [(False, "network"), (True, None)]
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.patch(grab, "scheduled_skip_reason", return_value=None)
        self.patch(grab, "resolve_passengers", return_value=["测试乘客"])
        self.patch(grab.cfg, "user_log_dir", return_value=Path(temp.name) / "logs")
        self.patch(train_schedule, "backfill_route")
        self.patch(grab.whitelist_store, "get_by_user_id", return_value={"identity_kind": "username"})
        self.patch(grab, "_render_config", return_value=Path(temp.name) / "test-config.py")
        self.patch(grab.trip_guard, "check_route", return_value={"state": "allow"})
        record = self.patch(grab.grab_history, "record", return_value={"status": "success"})
        self.patch(grab, "_notify_grab_result")
        launch = self.patch(grab.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="模拟完成"))
        result = grab._run_route_locked("test", self.route, self.route["name"], Clock.current.date(),
                                        dry_run=False, start_now=False, login_only=False)
        self.assertTrue(result["ok"])
        launch.assert_called_once()
        record.assert_called_once()


if __name__ == "__main__":
    unittest.main()
