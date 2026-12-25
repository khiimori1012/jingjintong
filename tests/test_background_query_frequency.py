"""后台减少查询，付款和真实抢票仍及时核对；禁止真实联网。"""
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from app import order_history as orders, payment_reminder, whitelist_store, train_query, grab_runner
import test_trip_guard as guard_tests


class Clock(datetime):
    current = datetime(2026, 11, 12, 12, 0)

    @classmethod
    def now(cls, tz=None):
        return cls.current


class BackgroundFrequencyTests(unittest.TestCase):
    def setUp(self):
        Clock.current = datetime(2026, 11, 12, 12, 0)
        orders._user_states.clear()
        self.addCleanup(orders._user_states.clear)
        self.patch(orders, "datetime", Clock)
        self.users = self.patch(whitelist_store, "all_user_ids", return_value=["test"])
        self.refresh = self.patch(orders, "auto_refresh_one", return_value="ok")
        self.notices = self.patch(orders, "_send_saved_candidate_notices")
        self.payments = self.patch(payment_reminder, "list_items", return_value=[])
        self.random = self.patch(__import__("random"), "randint", side_effect=[6, 9, 7, 8, 6, 9])
        orders._state_for("test").cold_start_done = True

    def patch(self, owner, name, *args, **kwargs):
        p = patch.object(owner, name, *args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def at(self, minute):
        Clock.current = datetime(2026, 11, 12, 12, minute)
        return orders.auto_refresh_due()

    def test_idle_account_uses_random_spacing_instead_of_every_fifth_minute(self):
        self.at(0)
        self.at(1)
        self.at(5)
        self.assertEqual(self.refresh.call_count, 1)
        self.at(6)
        self.assertEqual(self.refresh.call_count, 2)
        self.at(10)
        self.at(14)
        self.assertEqual(self.refresh.call_count, 2)
        self.at(15)
        self.assertEqual(self.refresh.call_count, 3)

    def test_accounts_get_independent_next_check_times(self):
        self.users.return_value = ["test", "other"]
        orders._state_for("other").cold_start_done = True
        self.at(0)
        self.refresh.reset_mock()
        self.at(6)
        self.refresh.assert_called_once_with("test")

    def test_pending_payment_still_checks_every_minute(self):
        self.at(0)
        self.payments.return_value = [{"order_id": "fixture"}]
        self.at(1)
        self.at(2)
        self.assertEqual(self.refresh.call_count, 3)

    def test_recent_submission_ignores_the_normal_wait(self):
        self.at(0)
        orders._state_for("test").payment_watch_until = Clock.current + timedelta(minutes=5)
        self.at(1)
        self.assertEqual(self.refresh.call_count, 2)

    def test_failed_initial_login_check_does_not_repeat_every_minute(self):
        orders._state_for("test").cold_start_done = False
        self.refresh.return_value = "login_required"
        self.at(0)
        self.at(1)
        self.at(2)
        self.assertEqual(self.refresh.call_count, 1)

    def test_refresh_deferred_by_booking_runs_at_the_next_minute(self):
        self.at(0)
        orders._state_for("test").refresh_deferred = True
        self.at(1)
        self.assertEqual(self.refresh.call_count, 2)


class BackgroundCalendarTests(unittest.TestCase):
    def setUp(self):
        self.f = guard_tests.TripGuardTests("test_actual_date_timetable_is_used_not_saved_schedule")
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.mock(grab_runner, "scheduled_skip_reason", return_value=None)
        self.query = self.f.mock(train_query, "list_trains", return_value={"trains": [
            {"train_no": "G1", "from_station": "北京南", "to_station": "天津", "from_time": "18:40", "to_time": "19:10", "duration": "00:30"}]})

    def test_calendar_uses_existing_orders_without_querying_timetables(self):
        guard_tests.guard.refresh_plans(self.f.uid, self.f.fresh([self.f.ticket]))
        self.query.assert_not_called()
        saved = guard_tests.guard.snapshot(self.f.uid)["checks"][f"{self.f.target}::{self.f.route['name']}"]
        self.assertEqual(saved["state"], "hold")
        self.assertEqual(saved["code"], "schedule_unknown")
        # 日常全局延迟预检记录不在日历聚合接口中暴露，避免在日历上刷出「开抢前核对时刻」
        self.assertEqual(guard_tests.guard.checks_in_range(self.f.uid, self.f.target, self.f.target), [])

    def test_real_booking_still_queries_and_stops_a_conflicting_trip(self):
        self.assertEqual(self.f.check([self.f.ticket])["code"], "near_departure")
        self.query.assert_called_once()


if __name__ == "__main__":
    unittest.main()
