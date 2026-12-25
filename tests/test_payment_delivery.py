"""付款提醒时序、真实通知回执以及转候补前的订单保护；全部离线。"""
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from app import config, notifier, order_history, payment_reminder


class Clock(datetime):
    current = datetime(2026, 10, 18, 16, 0, 44)

    @classmethod
    def now(cls, tz=None):
        return cls.current


ACCEPTED = {"results": {"serverchan": True}}
REJECTED = {"results": {"serverchan": False}}


class PaymentTimingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.uid = "payment-test"
        payment_reminder._stores.pop(self.uid, None)
        self.addCleanup(lambda: payment_reminder._stores.pop(self.uid, None))
        self.patch = patch.object(config, "user_pending_payment_file", return_value=Path(self.temp.name) / "pending.json")
        self.patch.start()
        self.addCleanup(self.patch.stop)
        clock_patch = patch.object(payment_reminder, "datetime", Clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        Clock.current = datetime(2026, 10, 18, 16, 0, 44)
        self.args = dict(user_id=self.uid, order_id="ORDER1", source="grab", route_name="work",
                         train_no="C2594", from_station="滨海", to_station="北京南",
                         target_date="2026-11-01", departure_time="20:17", seat_label="二等座", passenger="测试")

    def tick_at(self, minute, second=0, pending=True):
        Clock.current = datetime(2026, 10, 18, 16, minute, second)
        payment_reminder.tick(self.uid, {"ORDER1"} if pending else set())

    def test_first_reminder_arrives_in_four_minutes_then_every_five(self):
        payment_reminder.add(**self.args)
        with patch.object(notifier, "push", return_value=ACCEPTED) as push:
            self.tick_at(3)
            push.assert_not_called()
            self.tick_at(4)
            push.assert_called_once()
            self.tick_at(5)
            push.assert_called_once()
            self.tick_at(9)
            self.assertEqual(push.call_count, 2)
            self.assertNotIn("30 分钟", push.call_args.args[3])

    def test_rejected_reminder_retries_in_one_minute_without_counting_success(self):
        payment_reminder.add(**self.args)
        with patch.object(notifier, "push", side_effect=[REJECTED, ACCEPTED]) as push:
            self.tick_at(4)
            self.assertEqual(payment_reminder.list_items(self.uid)[0]["remind_count"], 0)
            self.tick_at(4, 30)
            push.assert_called_once()
            self.tick_at(5)
            self.assertEqual(push.call_count, 2)
            self.assertEqual(payment_reminder.list_items(self.uid)[0]["remind_count"], 1)

    def test_failed_initial_notice_retries_earlier(self):
        payment_reminder.add(**self.args, initial_notified=False)
        with patch.object(notifier, "push", return_value=ACCEPTED) as push:
            self.tick_at(2)
            push.assert_called_once()

    def test_candidate_payment_notice_does_not_claim_a_ticket_is_secured(self):
        item = payment_reminder.add(**(self.args | {"source": "candidate"}))
        title, body = payment_reminder._format_body(item, 3)
        self.assertIn("候补订单待支付", title)
        self.assertNotIn("已抢到", body)

    def test_paid_or_cancelled_order_stops_reminders(self):
        payment_reminder.add(**self.args)
        with patch.object(notifier, "push") as push:
            self.tick_at(4, pending=False)
            self.tick_at(5, pending=False)
        push.assert_not_called()
        self.assertEqual(payment_reminder.list_items(self.uid), [])

    def test_still_pending_order_is_not_dropped_at_an_assumed_deadline(self):
        payment_reminder.add(**self.args)
        with patch.object(notifier, "push", return_value=ACCEPTED) as push:
            self.tick_at(40)
        push.assert_called_once()
        self.assertEqual(len(payment_reminder.list_items(self.uid)), 1)

    def test_duplicate_registration_keeps_original_countdown(self):
        first = payment_reminder.add(**self.args)
        Clock.current += timedelta(minutes=2)
        second = payment_reminder.add(**self.args)
        self.assertEqual(first["added_at"], second["added_at"])
        self.assertEqual(first["next_remind_at"], second["next_remind_at"])

    def test_legacy_fifteen_minute_reminder_is_brought_forward_once(self):
        item = payment_reminder.add(**self.args)
        item.pop("schedule_version")
        item["next_remind_at"] = "2026-10-18T16:15:44"
        payment_reminder._write(self.uid, {"items": [item]})
        with patch.object(notifier, "push", return_value=REJECTED) as push:
            self.tick_at(4)
            self.tick_at(4, 30)
        push.assert_called_once()


class NotificationReceiptTests(unittest.TestCase):
    def send_reply(self, reply):
        raw = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        with patch.object(notifier.urllib.request, "urlopen", return_value=io.BytesIO(raw)):
            return notifier._serverchan_send({"serverchan_key": "test-key"}, "测试", "内容")

    def test_only_explicit_service_acceptance_counts_as_sent(self):
        self.assertTrue(self.send_reply({"code": 0, "data": {"errno": 0}}))
        for reply in ({"code": 400, "message": "额度不足"}, {"code": False}, {"code": "0"},
                      {"code": 0, "data": {"errno": 2}}, {"code": 0, "data": {"error": "FAIL"}},
                      {}, [], b"<html>error</html>"):
            with self.subTest(reply=reply):
                self.assertFalse(self.send_reply(reply))

    def test_http_error_log_does_not_leak_send_key(self):
        secret = "SCT-test-private-key"
        error = HTTPError("https://sctapi.ftqq.com/" + secret + ".send", 429, "quota", {}, None)
        with patch.object(notifier.urllib.request, "urlopen", side_effect=error), self.assertLogs("train.notify") as logs:
            self.assertFalse(notifier._serverchan_send({"serverchan_key": secret}, "测试", "内容"))
        self.assertNotIn(secret, "\n".join(logs.output))


class CandidateOrderCheckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        data_patch = patch.object(config, "USERS_DIR", Path(self.temp.name))
        data_patch.start()
        self.addCleanup(data_patch.stop)
        self.route = {"trains": ["C2595"], "from": "北京南", "to": "滨海", "passengers": ["测试"]}
        self.target = (datetime.now().date() + timedelta(days=7)).isoformat()
        self.ticket = {"date": self.target, "train_code": "C2595", "from_station": "北京南",
                       "to_station": "滨海", "passenger_name": "测试", "status": "已支付"}

    def check(self, tickets=None, **extra):
        # 此文件的每次调用是独立案例；订单连续消失和恢复由 test_trip_guard.py 覆盖。
        (config.user_data_dir("test") / "trip_guard.json").unlink(missing_ok=True)
        reply = {"tickets": tickets or [], "from_cache": False, "partial": False, "warnings": [], **extra}
        with patch.object(order_history, "query_history", return_value=reply) as query:
            result = order_history.candidate_block_reason("test", self.route, self.target)
        self.assertTrue(query.call_args.kwargs["force"])
        self.assertTrue(query.call_args.kwargs["include_pending"])
        return result

    def test_existing_paid_ticket_or_active_candidate_blocks_submission(self):
        for ticket in (self.ticket, self.ticket | {"is_candidate": True, "candidate_stage": "waiting"},
                       self.ticket | {"is_candidate": True, "candidate_stage": "payment"}):
            self.assertIsNotNone(self.check([ticket]))

    def test_other_passenger_refunded_ticket_and_ended_candidate_do_not_block(self):
        for ticket in (self.ticket | {"passenger_name": "另一人"}, self.ticket | {"status": "已退票"},
                       self.ticket | {"is_candidate": True, "candidate_stage": "processed", "candidate_outcome": "ended", "status": "候补·已撤销"}):
            self.assertIsNone(self.check([ticket]))

    def test_failed_or_partial_refresh_cannot_trigger_candidate(self):
        self.assertIsNotNone(self.check(partial=True))
        self.assertIsNotNone(self.check(from_cache=True))
        self.assertIsNotNone(self.check([self.ticket | {"to_station": None}]))
        with patch.object(order_history, "query_history", side_effect=OSError("offline")):
            self.assertIsNotNone(order_history.candidate_block_reason("test", self.route, self.target))

    def test_only_active_payments_receive_extra_minute_refreshes(self):
        from app import whitelist_store
        users = ["payment-active", "payment-idle", "payment-candidate"]
        for uid in users:
            order_history._user_states.pop(uid, None)
            order_history._state_for(uid).cold_start_done = True
            self.addCleanup(lambda uid=uid: order_history._user_states.pop(uid, None))
        order_history.watch_payments("payment-candidate")
        with patch.object(whitelist_store, "all_user_ids", return_value=users), \
                patch.object(payment_reminder, "list_items", side_effect=lambda uid: [self.ticket] if uid == "payment-active" else []), \
                patch.object(order_history, "auto_refresh_one", return_value="ok") as refresh:
            order_history.auto_refresh_all(pending_only=True)
        self.assertEqual([c.args[0] for c in refresh.call_args_list], ["payment-active", "payment-candidate"])


if __name__ == "__main__":
    unittest.main()
