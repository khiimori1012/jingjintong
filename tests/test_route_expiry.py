"""app/route_expiry.py 单元测试：覆盖阈值触发、幂等去重、发送失败不落盘、跳过通知、多用户隔离与异常容错。"""
from __future__ import annotations

import tempfile
import unittest
from contextlib import ExitStack
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from app import config as cfg
from app import notifier, route_expiry
from app import routes_store as rs
from app import whitelist_store


class _FrozenDate(date):
    _today = date(2026, 12, 23)

    @classmethod
    def today(cls) -> date:
        return cls._today


class RouteExpiryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.users_dir = self.data_dir / "users"
        self.users_dir.mkdir(parents=True, exist_ok=True)

        self._stack = ExitStack()
        self._stack.enter_context(patch.object(cfg, "DATA_DIR", self.data_dir))
        self._stack.enter_context(patch.object(cfg, "USERS_DIR", self.users_dir))
        self._stack.enter_context(patch.dict(route_expiry._stores, {}, clear=True))
        _FrozenDate._today = date(2026, 12, 23)
        self._stack.enter_context(patch.object(route_expiry, "date", _FrozenDate))

    def tearDown(self) -> None:
        self._stack.close()
        self._tmp.cleanup()

    def _route(
        self,
        name: str = "commute",
        *,
        expires_at: str | None = None,
        enabled: bool = True,
        trains: list[str] | None = None,
    ) -> dict:
        return {
            "name": name,
            "from": "北京南",
            "to": "天津",
            "trains": trains if trains is not None else ["C2011", "C2013"],
            "expires_at": expires_at,
            "enabled": enabled,
        }

    def test_thresholds_7_3_1_and_deduplication(self) -> None:
        uid = "u-expiry-1"
        exp = (_FrozenDate.today() + timedelta(days=7)).isoformat()
        routes = [self._route("home", expires_at=exp)]
        sent_calls: list[tuple[str, str, str, str]] = []

        def fake_push(u: str, event: str, title: str, body: str) -> dict:
            sent_calls.append((u, event, title, body))
            return {"serverchan": True}

        with patch.object(rs, "list_routes", return_value=routes), \
                patch.object(notifier, "push", side_effect=fake_push), \
                patch.object(notifier, "was_accepted", return_value=True), \
                patch.object(notifier, "skip_reason", return_value=None):
            # 第 1 次（剩 7 天）：触发 7 天阈值
            route_expiry.check_for_user(uid)
            self.assertEqual(len(sent_calls), 1)
            self.assertEqual(sent_calls[0][1], "route_expiring")
            self.assertIn("剩 7 天", sent_calls[0][2])
            self.assertIn("还有 7 天", sent_calls[0][3])

            # 同一天重复跑：已记录 notified，不重复推
            route_expiry.check_for_user(uid)
            self.assertEqual(len(sent_calls), 1)

            # 推进到剩 5 天：7 天阈值已发，3 天阈值未到，不发
            _FrozenDate._today = date(2026, 12, 25)
            route_expiry.check_for_user(uid)
            self.assertEqual(len(sent_calls), 1)

            # 推进到剩 3 天：触发 3 天阈值
            _FrozenDate._today = date(2026, 12, 27)
            route_expiry.check_for_user(uid)
            self.assertEqual(len(sent_calls), 2)
            self.assertIn("剩 3 天", sent_calls[1][2])

            # 推进到剩 1 天：触发 1 天阈值
            _FrozenDate._today = date(2026, 12, 29)
            route_expiry.check_for_user(uid)
            self.assertEqual(len(sent_calls), 3)
            self.assertIn("剩 1 天", sent_calls[2][2])
            self.assertIn("明天过期", sent_calls[2][3])

            # 当天（剩 0 天）：7/3/1 全部已发过，不再重发
            _FrozenDate._today = date(2026, 12, 30)
            route_expiry.check_for_user(uid)
            self.assertEqual(len(sent_calls), 3)

    def test_day_zero_urgency_text_when_not_previously_notified(self) -> None:
        uid = "u-day-zero"
        exp = _FrozenDate.today().isoformat()
        routes = [self._route("today-exp", expires_at=exp, trains=[])]
        captured: list[tuple[str, str]] = []

        with patch.object(rs, "list_routes", return_value=routes), \
                patch.object(notifier, "push", side_effect=lambda u, e, t, b: captured.append((t, b)) or {"ok": True}), \
                patch.object(notifier, "was_accepted", return_value=True), \
                patch.object(notifier, "skip_reason", return_value=None):
            route_expiry.check_for_user(uid)

        self.assertEqual(len(captured), 1)
        self.assertIn("剩 0 天", captured[0][0])
        self.assertIn("今天即过期", captured[0][1])
        self.assertIn("车次：-", captured[0][1])

    def test_ignores_disabled_past_invalid_missing_and_far_routes(self) -> None:
        uid = "u-skip-cases"
        today = _FrozenDate.today()
        routes = [
            self._route("disabled", expires_at=(today + timedelta(days=1)).isoformat(), enabled=False),
            self._route("past", expires_at=(today - timedelta(days=1)).isoformat()),
            self._route("invalid", expires_at="not-a-date"),
            self._route("no-exp", expires_at=None),
            self._route("far", expires_at=(today + timedelta(days=8)).isoformat()),
        ]
        with patch.object(rs, "list_routes", return_value=routes), \
                patch.object(notifier, "push") as push_mock:
            route_expiry.check_for_user(uid)
            push_mock.assert_not_called()

    def test_push_failure_does_not_mark_notified_so_next_run_retries(self) -> None:
        uid = "u-retry"
        exp = (_FrozenDate.today() + timedelta(days=3)).isoformat()
        routes = [self._route("retry-route", expires_at=exp)]

        with patch.object(rs, "list_routes", return_value=routes), \
                patch.object(notifier, "push", return_value={"serverchan": False}), \
                patch.object(notifier, "was_accepted", return_value=False), \
                patch.object(notifier, "skip_reason", return_value=None):
            route_expiry.check_for_user(uid)
            state = route_expiry._read(uid)
            self.assertEqual(state["notified"], {})

        # 异常抛出同样不标记已通知
        with patch.object(rs, "list_routes", return_value=routes), \
                patch.object(notifier, "push", side_effect=RuntimeError("network down")):
            route_expiry.check_for_user(uid)
            self.assertEqual(route_expiry._read(uid)["notified"], {})

        # 当用户策略主动跳过（skip_reason 非 None）时记录为已处理，避免无休止空跑
        with patch.object(rs, "list_routes", return_value=routes), \
                patch.object(notifier, "push", return_value={}), \
                patch.object(notifier, "was_accepted", return_value=False), \
                patch.object(notifier, "skip_reason", return_value="unsubscribed"):
            route_expiry.check_for_user(uid)
            self.assertEqual(len(route_expiry._read(uid)["notified"]), 1)

    def test_renewed_expires_at_triggers_fresh_notifications(self) -> None:
        uid = "u-renew"
        old_exp = (_FrozenDate.today() + timedelta(days=1)).isoformat()
        new_exp = (_FrozenDate.today() + timedelta(days=7)).isoformat()

        with patch.object(notifier, "push", return_value={"serverchan": True}) as push_mock, \
                patch.object(notifier, "was_accepted", return_value=True), \
                patch.object(notifier, "skip_reason", return_value=None):
            with patch.object(rs, "list_routes", return_value=[self._route("r1", expires_at=old_exp)]):
                route_expiry.check_for_user(uid)
            with patch.object(rs, "list_routes", return_value=[self._route("r1", expires_at=new_exp)]):
                route_expiry.check_for_user(uid)
            self.assertEqual(push_mock.call_count, 2)

    def test_check_all_isolates_user_failures(self) -> None:
        visited: list[str] = []

        def fake_check(uid: str) -> None:
            visited.append(uid)
            if uid == "u-bad":
                raise RuntimeError("corrupt state")

        with patch.object(whitelist_store, "all_user_ids", return_value=["u-bad", "u-good"]), \
                patch.object(route_expiry, "check_for_user", side_effect=fake_check):
            route_expiry.check_all()

        self.assertEqual(visited, ["u-bad", "u-good"])


if __name__ == "__main__":
    unittest.main()
