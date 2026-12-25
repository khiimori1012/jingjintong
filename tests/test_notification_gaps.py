"""关键抢票提醒：开售前、漏跑、候补状态与重启后的待支付订单。"""
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app import config as cfg
from app import grab_runner, order_history, scheduling
from app import payment_reminder, notifier, notify_config


class SaleAlertTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.uid = "notice-test"
        scheduling._sale_alert_stores.pop(self.uid, None)
        self.addCleanup(lambda: scheduling._sale_alert_stores.pop(self.uid, None))
        order_history._user_states.pop(self.uid, None)
        self.addCleanup(lambda: order_history._user_states.pop(self.uid, None))
        path = Path(self.temp.name) / "sale_alert_state.json"
        self.path_patch = patch.object(cfg, "user_sale_alert_file", return_value=path)
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)
        policy = patch.object(notifier, "skip_reason", return_value=None)
        self.policy = policy.start()
        self.addCleanup(policy.stop)
        self.route = {"name": "home-test", "enabled": True, "start_at": "13:00:00"}

    def test_pre_sale_alert_is_grouped_and_sent_once(self):
        now = datetime(2026, 10, 8, 12, 15)
        with patch.object(scheduling.whitelist_store, "all_user_ids", return_value=[self.uid]), \
                patch.object(scheduling.rs, "list_routes", return_value=[self.route]), \
                patch.object(scheduling.rs, "cron_for", return_value="55 12 * * *"), \
                patch.object(scheduling.grab_runner, "scheduled_skip_reason", return_value=None), \
                patch.object(scheduling.scheduler, "get_job", return_value=None), \
                patch.object(scheduling.login_service, "check_session_live", return_value=(False, "logged_out")) as login, \
                patch.object(scheduling.grab_history, "list_in_range", return_value=[]), \
                patch.object(notifier, "push", return_value={"results": {"serverchan": True}}) as push:
            scheduling.check_sale_alerts(now)
            scheduling.check_sale_alerts(now + timedelta(minutes=5))
        login.assert_called_once_with(self.uid)
        push.assert_called_once()
        self.assertEqual(push.call_args.args[1], "error")
        self.assertIn("未找到定时安排", push.call_args.args[3])
        self.assertIn("登录已失效", push.call_args.args[3])

    def test_missing_run_alert_waits_for_grace_and_ignores_running_job(self):
        sale_day = date(2026, 10, 8)
        with patch.object(scheduling.whitelist_store, "all_user_ids", return_value=[self.uid]), \
                patch.object(scheduling.rs, "list_routes", return_value=[self.route]), \
                patch.object(scheduling.rs, "cron_for", return_value="55 12 * * *"), \
                patch.object(scheduling.grab_runner, "scheduled_skip_reason", return_value=None), \
                patch.object(scheduling.grab_runner, "is_route_running", side_effect=[True, False, False]), \
                patch.object(scheduling.grab_history, "list_in_range", return_value=[]), \
                patch.object(notifier, "push", return_value={"results": {"serverchan": True}}) as push:
            scheduling.check_sale_alerts(datetime.combine(sale_day, datetime.min.time()).replace(hour=12, minute=50), missed_only=True)
            scheduling.check_sale_alerts(datetime.combine(sale_day, datetime.min.time()).replace(hour=12, minute=58), missed_only=True)
            scheduling.check_sale_alerts(datetime.combine(sale_day, datetime.min.time()).replace(hour=13, minute=5), missed_only=True)
            scheduling.check_sale_alerts(datetime.combine(sale_day, datetime.min.time()).replace(hour=13, minute=10), missed_only=True)
            scheduling.check_sale_alerts(datetime.combine(sale_day, datetime.min.time()).replace(hour=13, minute=15), missed_only=True)
        push.assert_called_once()
        self.assertIn("未执行", push.call_args.args[2])

    def test_completed_or_skipped_route_has_no_missing_alert(self):
        now = datetime(2026, 10, 8, 13, 10)
        scheduling._sale_alert_store(self.uid).write({
            "planned": ["2026-10-08::home-test"], "checked": [], "missed": [],
        })
        with patch.object(scheduling.whitelist_store, "all_user_ids", return_value=[self.uid]), \
                patch.object(scheduling.rs, "list_routes", return_value=[self.route]), \
                patch.object(scheduling.rs, "cron_for", return_value="55 12 * * *"), \
                patch.object(scheduling.grab_runner, "scheduled_skip_reason",
                             side_effect=lambda uid, route, target, sale_day:
                             None if sale_day == now.date() else "手动跳过"), \
                patch.object(scheduling.grab_runner, "is_route_running", return_value=False), \
                patch.object(scheduling.grab_history, "list_in_range", return_value=[{"route_name": "home-test"}]), \
                patch.object(notifier, "push", return_value={"results": {"serverchan": True}}) as push:
            scheduling.check_sale_alerts(now, missed_only=True)
        push.assert_not_called()

    def test_previously_planned_but_disabled_route_warns_once(self):
        scheduling._sale_alert_store(self.uid).write({
            "planned": ["2026-10-08::home-test"], "checked": [], "missed": [],
        })
        disabled = {**self.route, "enabled": False}
        with patch.object(scheduling.whitelist_store, "all_user_ids", return_value=[self.uid]), \
                patch.object(scheduling.rs, "list_routes", return_value=[disabled]), \
                patch.object(scheduling.rs, "cron_for", return_value="55 12 * * *"), \
                patch.object(scheduling.grab_runner, "scheduled_skip_reason", return_value=None), \
                patch.object(scheduling.login_service, "check_session_live") as login, \
                patch.object(notifier, "push", return_value={"results": {"serverchan": True}}) as push:
            scheduling.check_sale_alerts(datetime(2026, 10, 8, 12, 15))
        login.assert_not_called()
        push.assert_called_once()
        self.assertIn("任务已停用", push.call_args.args[3])

    def test_restart_catches_yesterday_but_does_not_invent_old_plans(self):
        now = datetime(2026, 10, 9, 0, 10)
        with patch.object(scheduling.whitelist_store, "all_user_ids", return_value=[self.uid]), \
                patch.object(scheduling.rs, "list_routes", return_value=[self.route]), \
                patch.object(scheduling.rs, "cron_for", return_value="55 12 * * *"), \
                patch.object(scheduling.grab_runner, "scheduled_skip_reason", return_value=None), \
                patch.object(scheduling.grab_history, "list_in_range", return_value=[]), \
                patch.object(notifier, "push", return_value={"results": {"serverchan": True}}) as push:
            scheduling.check_sale_alerts(now, missed_only=True)
            push.assert_not_called()
            scheduling._sale_alert_store(self.uid).write({
                "planned": ["2026-10-08::home-test"], "checked": [], "missed": [],
            })
            scheduling.check_sale_alerts(now, missed_only=True)
            scheduling.check_sale_alerts(now, missed_only=True)
        push.assert_called_once()
        self.assertIn("计划抢票未执行", push.call_args.args[2])

    def test_calendar_skip_is_never_treated_as_missed(self):
        route = {**self.route, "mode": "oneshot", "expires_at": "2026-10-22"}
        with patch.object(grab_runner.calendar_overrides, "get_for", return_value="skip"):
            self.assertIn("手动跳过", grab_runner.scheduled_skip_reason(
                self.uid, route, date(2026, 10, 22), date(2026, 10, 8)))
        with patch.object(grab_runner.calendar_overrides, "get_for", return_value="force"):
            self.assertIsNone(grab_runner.scheduled_skip_reason(
                self.uid, route, date(2026, 10, 22), date(2026, 10, 8)))

    def test_holiday_and_commute_dates_keep_the_booking_rules(self):
        target, sale_day = date(2026, 10, 22), date(2026, 10, 8)
        with patch.object(grab_runner.calendar_overrides, "get_for", return_value=None), \
                patch.object(grab_runner.holiday, "classify", return_value="outbound"):
            self.assertIsNone(grab_runner.scheduled_skip_reason(
                self.uid, {**self.route, "mode": "holiday", "direction": "home"}, target, sale_day))
            self.assertIsNotNone(grab_runner.scheduled_skip_reason(
                self.uid, {**self.route, "mode": "holiday", "direction": "work"}, target, sale_day))
        with patch.object(grab_runner.calendar_overrides, "get_for", return_value=None), \
                patch.object(grab_runner.holiday, "is_workday", return_value=False):
            self.assertIsNotNone(grab_runner.scheduled_skip_reason(
                self.uid, {**self.route, "mode": "daily"}, target, sale_day))


    def watch(self, *, logged_in=False):
        def stub(obj, name, **kwargs):
            p = patch.object(obj, name, **kwargs)
            result = p.start()
            self.addCleanup(p.stop)
            return result
        stub(scheduling.whitelist_store, "all_user_ids", return_value=[self.uid])
        stub(scheduling.rs, "list_routes", return_value=[self.route])
        stub(scheduling.rs, "cron_for", return_value="55 12 * * *")
        stub(scheduling.grab_runner, "scheduled_skip_reason", return_value=None)
        stub(scheduling.grab_runner, "is_route_running", return_value=False)
        stub(scheduling.grab_history, "list_in_range", return_value=[])
        stub(scheduling.scheduler, "get_job", return_value=object())
        login = stub(scheduling.login_service, "check_session_live",
                     return_value=(True, None) if logged_in else (False, "logged_out"))
        push = stub(notifier, "push", return_value={"results": {"serverchan": True}})
        return login, push

    def test_checks_and_warns_once_in_each_of_three_windows(self):
        login, push = self.watch()
        for hour, minute in [(11, 55), (12, 0), (12, 40), (12, 45), (12, 50), (12, 51)]:
            scheduling.check_sale_alerts(datetime(2026, 10, 8, hour, minute))
        self.assertEqual(login.call_count, 3)
        self.assertEqual(push.call_count, 3)

    def test_later_dropout_is_detected_after_a_healthy_early_check(self):
        login, push = self.watch(logged_in=True)
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 11, 55))
        push.assert_not_called()
        login.return_value = (False, "logged_out")
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 12, 40))
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 12, 50))
        self.assertEqual(push.call_count, 2)

    def test_notification_failure_is_retried_until_accepted(self):
        login, push = self.watch()
        push.side_effect = [{"results": {"serverchan": False}}, {"results": {"serverchan": True}}]
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 11, 55))
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 12, 0))
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 12, 5))
        self.assertEqual(push.call_count, 2)
        self.assertEqual(login.call_count, 2)

    def test_accepted_window_survives_restart_without_duplicate_notice(self):
        login, push = self.watch()
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 11, 55))
        scheduling._sale_alert_stores.pop(self.uid)
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 12, 0))
        self.assertEqual(push.call_count, 1)
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 12, 40))
        self.assertEqual(push.call_count, 2)

    def test_old_one_hour_check_does_not_disable_the_last_two_checks(self):
        scheduling._sale_alert_store(self.uid).write({
            "planned": ["2026-10-08::home-test"],
            "checked": ["2026-10-08::home-test"], "missed": [],
        })
        login, push = self.watch()
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 11, 55))
        login.assert_not_called()
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 12, 40))
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 12, 50))
        self.assertEqual(login.call_count, 2)
        self.assertEqual(push.call_count, 2)

    def test_unsubscribed_notice_is_not_retried(self):
        _, push = self.watch()
        self.policy.return_value = "not_subscribed"
        push.return_value = {"subscribed": False, "results": {}}
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 11, 55))
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 12, 0))
        push.assert_called_once()

    def test_failed_missing_run_notice_is_retried_without_replaying_booking(self):
        login, push = self.watch()
        push.side_effect = [{"results": {"serverchan": False}}, {"results": {"serverchan": True}}]
        with patch.object(scheduling, "run_route") as booking:
            for hour, minute in [(12, 50), (13, 5), (13, 10), (13, 15)]:
                scheduling.check_sale_alerts(datetime(2026, 10, 8, hour, minute), missed_only=True)
        self.assertEqual(push.call_count, 2)
        login.assert_not_called()
        booking.assert_not_called()

    def test_order_refresh_issue_is_read_only_and_thresholded(self):
        ghost_uid = "never-created-order-state"
        order_history._user_states.pop(ghost_uid, None)
        self.assertIsNone(order_history.order_refresh_issue(ghost_uid))
        self.assertNotIn(ghost_uid, order_history._user_states)

        with patch.object(notifier, "push"):
            order_history._record_network_fail(self.uid, "排队中1")
            self.assertIsNone(order_history.order_refresh_issue(self.uid))
            order_history._record_network_fail(self.uid, "排队中2")
            self.assertIsNone(order_history.order_refresh_issue(self.uid))
            order_history._record_network_fail(self.uid, "12306 仍有订单在排队，未完成订单暂无法核实")
            issue = order_history.order_refresh_issue(self.uid)
        self.assertIsNotNone(issue)
        self.assertIn("已连续失败 3 次", issue)
        self.assertIn("12306 仍有订单在排队，未完成订单暂无法核实", issue)

        order_history._record_network_ok(self.uid)
        self.assertIsNone(order_history.order_refresh_issue(self.uid))
        self.assertEqual(order_history._state_for(self.uid).network_state["last_reason"], "")

    def test_pre_sale_alert_warns_on_repeated_order_refresh_failures_and_clears_on_recovery(self):
        _, push = self.watch(logged_in=True)
        with patch.object(notifier, "push"):
            order_history._record_network_fail(self.uid, "首次失败")
            order_history._record_network_fail(self.uid, "二次失败")
        # 连败 < 3 次，开售前 60 分钟不推告警
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 11, 55))
        push.assert_not_called()

        # 连败达到 3 次，开售前 15 分钟推送且同窗口去重
        with patch.object(notifier, "push"):
            order_history._record_network_fail(self.uid, "12306 仍有订单在排队，未完成订单暂无法核实")
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 12, 40))
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 12, 45))
        push.assert_called_once()
        self.assertEqual(push.call_args.args[1], "error")
        self.assertEqual(push.call_args.args[2], "🚨 开售前需要处理")
        self.assertIn("后台订单核对已连续失败 3 次", push.call_args.args[3])
        self.assertIn("12306 仍有订单在排队，未完成订单暂无法核实", push.call_args.args[3])

        # 查单恢复成功后，开售前 5 分钟不再误报
        order_history._record_network_ok(self.uid)
        scheduling.check_sale_alerts(datetime(2026, 10, 8, 12, 50))
        push.assert_called_once()


class OrderNoticeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        cache = patch.object(cfg, "user_orders_cache_file", return_value=Path(temp.name) / "orders.json")
        cache.start()
        self.addCleanup(cache.stop)
        policy = patch.object(notifier, 'skip_reason', return_value=None)
        policy.start()
        self.addCleanup(policy.stop)
        self.uid = "order-notice-test"
        order_history._user_states.pop(self.uid, None)
        self.addCleanup(lambda: order_history._user_states.pop(self.uid, None))

    def test_restart_recovers_tool_order_without_an_existing_payment_reminder(self):
        ticket = {"order_no": "order-1", "is_pending": True, "is_candidate": False,
                  "train_code": "G1", "date": "2026-10-22"}
        with patch.object(order_history.grab_history, "submitted_order_ids", return_value={"order-1"}), \
                patch.object(payment_reminder, "list_items", return_value=[]), \
                patch.object(payment_reminder, "add") as add, \
                patch.object(payment_reminder, "tick") as tick, \
                patch.object(notifier, "push") as push:
            order_history._process_pending_orders(self.uid, [ticket])
            order_history._process_pending_orders(self.uid, [ticket])
        push.assert_called_once()
        self.assertEqual(push.call_args.args[1], "payment_pending")
        add.assert_called_once()
        self.assertEqual(tick.call_count, 2)

    def test_restart_does_not_reset_existing_payment_countdown(self):
        ticket = {"order_no": "known", "is_pending": True, "is_candidate": False}
        with patch.object(payment_reminder, "list_items", return_value=[{"source": "grab", "order_id": "known"}]), \
                patch.object(payment_reminder, "add") as add, \
                patch.object(payment_reminder, "tick") as tick, \
                patch.object(notifier, "push") as push:
            order_history._process_pending_orders(self.uid, [ticket])
        add.assert_not_called()
        push.assert_not_called()
        tick.assert_called_once_with(self.uid, {"known"}, pending_candidate_ids=set())

    def test_only_confirmed_candidate_transition_notifies(self):
        base = {"order_no": "candidate-1", "is_candidate": True,
                "date": "2026-10-22", "train_code": "G1"}
        waiting = base | {"candidate_stage": "waiting"}
        fulfilled = base | {"candidate_stage": "processed", "candidate_outcome": "fulfilled",
                            "status": "候补·已兑现"}
        ended = base | {"candidate_stage": "processed", "candidate_outcome": "ended",
                        "status": "候补·已退单"}
        with patch.object(order_history.candidate_history, "submitted_order_ids", return_value={"candidate-1"}), \
                patch.object(notifier, "push", return_value={"results": {"serverchan": True}}) as push:
            order_history._process_candidate_changes(self.uid, [waiting], [fulfilled])
            self.assertEqual(push.call_args.args[1], "candidate_success")
            push.reset_mock()
            order_history._process_candidate_changes(self.uid, [waiting], [ended])
            self.assertEqual(push.call_args.args[1], "candidate_ended")
            push.reset_mock()
            order_history._process_candidate_changes(self.uid, [fulfilled], [fulfilled])
            push.assert_not_called()

    def test_existing_candidate_status_fields_still_notify(self):
        base = {"order_no": "candidate-old", "is_candidate": True,
                "date": "2026-10-22", "train_code": "G1"}
        waiting = base | {"status": "候补·排队中"}
        fulfilled = base | {"status": "候补·已兑现"}
        with patch.object(order_history.candidate_history, "submitted_order_ids", return_value={"candidate-old"}), \
                patch.object(notifier, "push") as push:
            order_history._process_candidate_changes(self.uid, [waiting], [fulfilled])
        self.assertEqual(push.call_args.args[1], "candidate_success")

    def test_processed_candidate_outcome_uses_official_status(self):
        base = {"reserve_no": "candidate-1", "_candidate_stage": "processed",
                "status_code": "07", "status_name": "兑现成功",
                "needs": [{"train_date": "2026-10-22", "board_train_code": "G1",
                           "batch_status": "1"}],
                "passengers": [{"passenger_name": "测试乘客"}]}
        self.assertEqual(order_history._normalize_candidate([base])[0]["candidate_outcome"], "fulfilled")
        ended = {**base, "status_code": "08", "status_name": "已退单"}
        self.assertEqual(order_history._normalize_candidate([ended])[0]["candidate_outcome"], "ended")


class SubscriptionTests(unittest.TestCase):
    def test_existing_full_subscription_includes_candidate_ended(self):
        with tempfile.TemporaryDirectory() as temp:
            uid = "subscription-test"
            notify_config._stores.pop(uid, None)
            path = Path(temp) / "notify_config.json"
            old_events = notify_config._LEGACY_V05 | notify_config._V06_NEW | notify_config._V07_NEW
            with patch.object(cfg, "user_notify_config_file", return_value=path):
                notify_config._store_for(uid).write({"serverchan_key": "dummy", "events": list(old_events)})
                self.assertIn("candidate_ended", notify_config.get(uid)["events"])
                self.assertIn("train_update", notify_config.get(uid)["events"])
                notify_config._stores.pop(uid, None)


if __name__ == "__main__":
    unittest.main()
