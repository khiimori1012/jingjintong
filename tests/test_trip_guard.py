"""已有行程保护的离线测试；不连接12306、不发通知、不使用真实账户数据。"""
import copy
import json
import select
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "vendor/12306FairTicket")]
from app import config, trip_guard as guard, order_history, grab_history, routes_store, calendar_overrides
from app import guarded_runner, grab_runner, whitelist_store


class TripGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.uid = "synthetic-trip-user"
        self.target = (date.today() + timedelta(days=14)).isoformat()
        self.route = {"name": "home", "from": "北京南", "to": "天津", "mode": "daily",
                      "trains": ["G1"], "passengers": ["测试乘客"], "enabled": True, "start_at": "12:45:00"}
        self.ticket = {"order_no": "TEST1", "date": self.target, "train_code": "G2",
                       "from_station": "北京南", "to_station": "天津", "departure_time": "18:00",
                       "duration": "00:30", "passenger_name": "测试乘客", "status": "已支付"}
        self.planned = {"date": self.target, "train_code": "G1", "from_station": "北京南",
                        "to_station": "天津", "departure_time": "18:40", "duration": "00:30"}
        self.cities = {station: city for city, names in guard.CITY_STATIONS.items() for station in names.split()}
        for key, value in (("USERS_DIR", self.base / "users"), ("RUNTIME_USERS_DIR", self.base / "runtime"),
                           ("LOG_USERS_DIR", self.base / "logs")):
            self.mock(config, key, new=value)
        self.mock(calendar_overrides, "get_for", return_value=None)
        self.mock(guard, "station_cities", return_value=self.cities)
        self.mock(routes_store, "get_route", return_value=self.route)
        self.mock(whitelist_store, "get_by_user_id", return_value={"identity_kind": "username"})
        self.mock(routes_store, "list_routes", return_value=[self.route])
        import requests
        self.mock(requests.sessions.Session, "request", side_effect=AssertionError("禁止真实网络"))

    def mock(self, owner, attr, **kwargs):
        p = patch.object(owner, attr, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def evaluate(self, tickets=None, **kwargs):
        return guard.evaluate(kwargs.get("route", self.route), kwargs.get("target", self.target),
                              [self.ticket] if tickets is None else tickets,
                              kwargs.get("journeys", [self.planned]), self.cities)

    def fresh(self, tickets=None, **kwargs):
        return {"tickets": tickets or [], "from_cache": False, "partial": False, "warnings": [], **kwargs}

    def check(self, tickets=None, **kwargs):
        return guard.check_route(self.uid, self.route, self.target, result=self.fresh(tickets, **kwargs))

    def test_no_orders_and_other_passenger_allow(self):
        self.assertEqual(self.evaluate([])["state"], "allow")
        self.assertEqual(self.evaluate([dict(self.ticket, passenger_name="家人")])["state"], "allow")

    def test_59_and_exactly_60_minutes_both_directions_skip(self):
        for clock in ("17:00", "17:01", "18:59", "19:00"):
            for origin, destination in (("北京南", "天津"), ("天津", "北京南")):
                planned = dict(self.planned, departure_time=clock, from_station=origin, to_station=destination)
                with self.subTest(clock=clock, origin=origin):
                    self.assertEqual(self.evaluate(journeys=[planned])["code"], "near_departure")

    def test_61_minutes_not_classed_as_near_departure(self):
        planned = dict(self.planned, departure_time="19:01", from_station="天津", to_station="北京南")
        self.assertNotEqual(self.evaluate(journeys=[planned])["code"], "near_departure")

    def test_morning_out_evening_return_allowed(self):
        ticket = dict(self.ticket, departure_time="08:00")
        planned = dict(self.planned, departure_time="18:00", from_station="天津", to_station="北京南")
        self.assertEqual(self.evaluate([ticket], journeys=[planned])["state"], "allow")

    def test_outside_city_skips_fixed_whole_day_both_directions(self):
        ticket = dict(self.ticket, to_station="杭州东", departure_time="10:00", duration="05:00")
        for mode in ("daily", "holiday"):
            for origin, destination in (("北京南", "天津"), ("天津", "北京南")):
                route = dict(self.route, mode=mode, **{"from": origin, "to": destination})
                self.assertEqual(self.evaluate([ticket], route=route, journeys=[])["code"], "outside_city")

    def test_outside_active_waitlist_also_skips(self):
        for stage in ("payment", "waiting"):
            ticket = dict(self.ticket, to_station="杭州东", is_candidate=True, candidate_stage=stage)
            self.assertEqual(self.evaluate([ticket])["code"], "outside_city")

    def test_temporary_connecting_trip_allowed_after_arrival(self):
        ticket = dict(self.ticket, to_station="杭州东", departure_time="10:00", duration="05:00")
        route = dict(self.route, mode="oneshot", **{"from": "杭州东", "to": "宁波"})
        planned = dict(self.planned, from_station="杭州东", to_station="宁波", departure_time="17:00")
        self.assertEqual(self.evaluate([ticket], route=route, journeys=[planned])["state"], "allow")

    def test_temporary_still_on_previous_train_is_blocked_after_60_minutes(self):
        ticket = dict(self.ticket, to_station="杭州东", departure_time="10:00", duration="05:00")
        planned = dict(self.planned, departure_time="12:00")
        self.assertEqual(self.evaluate([ticket], route=dict(self.route, mode="oneshot"), journeys=[planned])["code"], "overlap")

    def test_cross_midnight_is_not_missed(self):
        previous = (date.fromisoformat(self.target) - timedelta(days=1)).isoformat()
        ticket = dict(self.ticket, date=previous, departure_time="23:40", duration="01:00")
        self.assertEqual(self.evaluate([ticket], journeys=[dict(self.planned, departure_time="00:20")])["code"], "near_departure")

    def test_previous_day_finished_trip_does_not_stop_next_day(self):
        previous = (date.fromisoformat(self.target) - timedelta(days=1)).isoformat()
        self.assertEqual(self.evaluate([dict(self.ticket, date=previous)])["state"], "allow")

    def test_next_day_evening_ticket_does_not_stop_today(self):
        tomorrow = (date.fromisoformat(self.target) + timedelta(days=1)).isoformat()
        self.assertEqual(self.evaluate([dict(self.ticket, date=tomorrow)])["state"], "allow")

    def test_fulfilled_candidate_is_replaced_by_actual_ticket(self):
        ticket = dict(self.ticket, departure_time="08:00")
        candidate = dict(ticket, order_no="CANDIDATE", is_candidate=True, candidate_stage="processed",
                         candidate_outcome="fulfilled", status="候补·已兑现")
        guard.observe_orders(self.uid, self.fresh([candidate, ticket]))
        seen = list(guard.snapshot(self.uid)["seen"].values())
        planned = dict(self.planned, from_station="天津", to_station="北京南")
        self.assertEqual(self.evaluate(seen, journeys=[planned])["state"], "allow")
        guard.observe_orders(self.uid, self.fresh([candidate, dict(ticket, status="已退票")]))
        self.assertEqual(self.evaluate(list(guard.snapshot(self.uid)["seen"].values()))["state"], "allow")

    def test_unknown_city_is_held_not_guessed_as_outside(self):
        self.assertEqual(self.evaluate([dict(self.ticket, to_station="待核实站")])["code"], "city_unknown")

    def test_known_same_city_stations_are_not_outside(self):
        ticket = dict(self.ticket, to_station="滨海", departure_time="08:00")
        self.assertNotEqual(self.evaluate([ticket])["code"], "outside_city")
        self.assertEqual(self.evaluate([ticket])["code"], "transfer_unknown")

    def test_missing_arrival_holds_when_not_within_60_minutes(self):
        ticket = dict(self.ticket, departure_time="08:00", duration=None)
        self.assertEqual(self.evaluate([ticket])["code"], "arrival_unknown")

    def test_refund_and_explicit_ended_waitlist_do_not_block(self):
        for ticket in (dict(self.ticket, status="已退票"),
                       dict(self.ticket, is_candidate=True, candidate_stage="processed", candidate_outcome="ended", status="候补·已撤销")):
            self.assertEqual(self.evaluate([ticket])["state"], "allow")

    def test_fulfilled_candidate_without_ticket_remains_unknown(self):
        ticket = dict(self.ticket, is_candidate=True, candidate_stage="processed", candidate_outcome="fulfilled", status="候补·已兑现")
        self.assertEqual(self.evaluate([ticket])["state"], "hold")

    def test_multiple_passengers_stop_whole_task(self):
        route = dict(self.route, passengers=["家人", "测试乘客"])
        self.assertEqual(self.evaluate(route=route)["state"], "skip")

    def test_multiple_options_are_not_silently_replaced(self):
        route = dict(self.route, trains=["G1", "G3"])
        journeys = [self.planned, dict(self.planned, train_code="G3", departure_time="23:00")]
        self.assertEqual(self.evaluate(route=route, journeys=journeys)["state"], "skip")

    def test_same_train_blocks_even_missing_time(self):
        ticket = dict(self.ticket, train_code="G1", departure_time=None)
        self.assertEqual(self.evaluate([ticket], journeys=[])["code"], "same_train")

    def test_partial_cached_and_failed_queries_hold(self):
        for kwargs in ({"partial": True}, {"from_cache": True}, {"warnings": ["候补未查全"]}):
            self.assertEqual(self.check(**kwargs)["state"], "hold")
        self.mock(order_history, "query_history", side_effect=OSError("offline"))
        self.assertEqual(guard.check_route(self.uid, self.route, self.target)["code"], "check_failed")

    def test_disappearance_does_not_mean_refund_even_after_restart(self):
        ticket = dict(self.ticket, to_station="杭州东")
        self.assertEqual(self.check([ticket])["state"], "skip")
        guard._locks.clear()
        self.assertEqual(self.check()["code"], "order_missing")
        self.assertEqual(self.check([dict(ticket, status="已退票")])["state"], "allow")

    def test_old_merged_cache_cannot_prove_ticket_is_still_active(self):
        self.assertEqual(self.check([self.ticket], fresh_tickets=[])["code"], "order_missing")

    def unpaid_summary(self, **details):
        return {"order_no": self.ticket["order_no"], "date": self.target,
                "departure_time": self.ticket["departure_time"], "is_pending": True,
                "status": "待支付", **details}

    def test_paid_ticket_replaces_saved_unpaid_summary_and_still_blocks_its_train(self):
        unpaid = self.unpaid_summary()
        paid = dict(self.ticket, train_code="G1", is_pending=False)
        self.assertEqual(self.check([unpaid])["code"], "pending_payment")
        self.assertEqual(self.check()["code"], "order_missing")
        for _ in range(2):
            self.assertEqual(self.check([unpaid, paid], fresh_tickets=[paid])["code"], "same_train")
            seen = guard.snapshot(self.uid)["seen"]
            self.assertEqual(set(seen), {guard.ticket_key(paid)})
            self.assertFalse(seen[guard.ticket_key(paid)]["missing"])

    def test_unpaid_summary_survives_insufficient_payment_evidence(self):
        unpaid = self.unpaid_summary(from_station="北京南")
        paid = dict(self.ticket, is_pending=False)
        scenarios = {
            "仅有缓存": self.fresh([paid], fresh_tickets=[]),
            "查单不全": self.fresh([paid], guard_complete=False),
            "同一单还有待付记录": self.fresh([paid, dict(unpaid, passenger_name="家人")]),
            "不同订单": self.fresh([dict(paid, order_no="OTHER")]),
            "不同乘车日期": self.fresh([dict(paid, date=date.today().isoformat())]),
            "发车时间不符": self.fresh([dict(paid, departure_time="20:01")]),
            "出发站不符": self.fresh([dict(paid, from_station="北京西")]),
            "未知付款状态": self.fresh([dict(paid, status=None)]),
            "车票资料不全": self.fresh([dict(paid, train_code=None)]),
            "只能查到候补": self.fresh([dict(paid, is_candidate=True, candidate_stage="waiting")]),
            "同一订单有两名可能的乘客": self.fresh([paid, dict(paid, passenger_name="家人")]),
            "同一订单另一张票仍缺资料": self.fresh([paid, dict(paid, train_code=None, from_station=None)]),
        }
        for index, (label, result) in enumerate(scenarios.items()):
            with self.subTest(label=label):
                uid = f"{self.uid}-{index}"
                guard.observe_orders(uid, self.fresh([unpaid]))
                guard.observe_orders(uid, result)
                self.assertIn(guard.ticket_key(unpaid), guard.snapshot(uid)["seen"])

    def test_only_identified_passenger_is_reconciled_within_an_order(self):
        unpaid = self.unpaid_summary(passenger_name="测试乘客")
        family = dict(self.ticket, passenger_name="家人")
        other_order = self.unpaid_summary(order_no="OTHER")
        guard.observe_orders(self.uid, self.fresh([unpaid, other_order]))
        guard.observe_orders(self.uid, self.fresh([self.ticket, family]))
        self.assertEqual(set(guard.snapshot(self.uid)["seen"]),
                         {guard.ticket_key(row) for row in (self.ticket, family, other_order)})

    def test_two_possible_unpaid_rows_cannot_both_be_replaced_by_one_ticket(self):
        rows = [self.unpaid_summary(from_station="北京南"), self.unpaid_summary(to_station="天津")]
        guard.observe_orders(self.uid, self.fresh(rows))
        guard.observe_orders(self.uid, self.fresh([self.ticket]))
        seen = guard.snapshot(self.uid)["seen"]
        self.assertTrue(all(guard.ticket_key(row) in seen for row in rows))
        # 第二张票排除了第一条旧记录，但第二条旧记录仍可能属于任一张票。
        guard.observe_orders(self.uid, self.fresh([self.ticket, dict(self.ticket, from_station="北京西")]))
        seen = guard.snapshot(self.uid)["seen"]
        self.assertTrue(all(guard.ticket_key(row) in seen for row in rows))

    def test_paying_an_old_order_cannot_confirm_a_later_submission(self):
        guard.observe_orders(self.uid, self.fresh([self.unpaid_summary()]))
        guard.begin_confirmation(self.uid, self.route, self.target, "ordinary")
        paid = dict(self.ticket, train_code="G1")
        for _ in range(2):
            self.assertEqual(self.check([paid])["code"], "submission_unknown")
        self.assertEqual(self.check([paid, dict(paid, order_no="NEW")])["code"], "same_train")

    def test_unknown_final_submission_survives_empty_official_result(self):
        self.check()
        guard.begin_confirmation(self.uid, self.route, self.target, "ordinary")
        self.assertEqual(self.check()["code"], "submission_unknown")
        fresh_ticket = dict(self.ticket, train_code="G1", order_no="NEW")
        self.assertEqual(self.check([fresh_ticket])["code"], "same_train")
        self.assertNotIn("pending_submission", guard.snapshot(self.uid))

    def test_old_order_cannot_resolve_new_submission(self):
        old = dict(self.ticket, train_code="G1")
        guard.observe_orders(self.uid, self.fresh([old]))
        guard.begin_confirmation(self.uid, self.route, self.target, "ordinary")
        self.assertEqual(self.check([old])["code"], "submission_unknown")

    def test_other_route_same_account_is_blocked_during_unknown_submission(self):
        guard.begin_confirmation(self.uid, self.route, self.target, "ordinary")
        route = dict(self.route, name="other", passengers=["家人"])
        result = guard.check_route(self.uid, route, self.target, result=self.fresh())
        self.assertEqual(result["code"], "submission_unknown")

    def test_explicit_rejection_releases_confirmation(self):
        guard.begin_confirmation(self.uid, self.route, self.target, "candidate")
        guard.confirmation_rejected(self.uid)
        self.assertEqual(self.check()["state"], "allow")

    def test_ordinary_pending_payment_is_preserved(self):
        self.assertEqual(self.check([dict(self.ticket, is_pending=True)])["code"], "pending_payment")

    def test_manual_skip_is_not_overwritten(self):
        calendar_overrides.get_for.return_value = "skip"
        setter = self.mock(calendar_overrides, "set_override")
        self.assertEqual(self.check()["code"], "manual_skip")
        setter.assert_not_called()

    def test_actual_date_timetable_is_used_not_saved_schedule(self):
        from app import train_query
        self.route["schedule"] = {"G1": "08:00"}
        query = self.mock(train_query, "list_trains", return_value={"trains": [
            {"train_no": "G1", "from_station": "北京南", "to_station": "天津", "from_time": "18:40", "to_time": "19:10", "duration": "00:30"}]})
        self.assertEqual(self.check([self.ticket])["code"], "near_departure")
        self.assertEqual(query.call_args.args[-1], self.target)

    def test_protection_log_never_falls_back_to_candidate(self):
        for marker, expected in (("SKIP", "skipped"), ("HOLD", "paused")):
            parsed = grab_history.parse_log(f"[FINAL_CONFIRM_STARTED] 尚未发出请求\n[TRIP_GUARD_{marker}] 检测到已有行程")
            self.assertEqual(parsed["outcome"], expected)
            self.assertFalse(parsed["candidate_allowed"])

    def test_background_refresh_only_updates_checks_never_runs_or_changes_tasks(self):
        self.mock(grab_runner, "scheduled_skip_reason", return_value=None)
        run = self.mock(grab_runner, "run_route")
        save = self.mock(routes_store, "upsert_route")
        set_override = self.mock(calendar_overrides, "set_override")
        guard.refresh_plans(self.uid, self.fresh([dict(self.ticket, to_station="杭州东")]))
        checks = guard.checks_in_range(self.uid, self.target, self.target)
        self.assertEqual(checks[0]["code"], "outside_city")
        run.assert_not_called()
        save.assert_not_called()
        set_override.assert_not_called()

    def test_lock_serializes_separate_processes(self):
        source = """import sys
from pathlib import Path
from app import config, trip_guard
config.USERS_DIR = Path(sys.argv[1])
print('ready', flush=True)
with trip_guard.submission_lock(sys.argv[2]):
    print('acquired', flush=True)
"""
        with guard.submission_lock(self.uid):
            proc = subprocess.Popen([sys.executable, "-c", source, str(config.USERS_DIR), self.uid],
                                    cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
            self.assertEqual(proc.stdout.readline().strip(), "ready")
            self.assertFalse(select.select([proc.stdout], [], [], 0.15)[0])
        output, error = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, error)
        self.assertEqual(output.strip(), "acquired")

    def test_corrupt_state_cannot_be_treated_as_empty_orders(self):
        path = config.user_data_dir(self.uid) / "trip_guard.json"
        path.parent.mkdir(parents=True)
        path.write_text("broken")
        self.assertEqual(self.check()["code"], "state_unavailable")
        self.assertEqual(path.read_text(), "broken", "不能用空记录覆盖损坏的订单依据")

    def test_cached_page_exposes_reason_without_querying_or_changing_schedule(self):
        from app.routers import orders
        self.check([dict(self.ticket, to_station="杭州东")])
        query = self.mock(order_history, "query_history")
        setter = self.mock(calendar_overrides, "set_override")
        result = orders.api_orders_history(start=self.target, end=self.target, cached_only=True, user_id=self.uid)
        self.assertEqual(result["trip_checks"][0]["code"], "outside_city")
        self.assertEqual(orders.api_orders_history(start=self.target, end=self.target,
                         cached_only=True, user_id="other-user")["trip_checks"], [])
        query.assert_not_called()
        setter.assert_not_called()

    def test_deferred_schedule_checks_hidden_from_calendar_including_persisted_history(self):
        from app import train_query
        from app.routers import orders

        work_route = dict(self.route, name="work", **{"from": "天津", "to": "北京南"}, trains=["C2002"])
        routes_store.list_routes.return_value = [self.route, work_route]
        day1 = self.target
        day2 = (date.fromisoformat(self.target) + timedelta(days=1)).isoformat()
        day3 = (date.fromisoformat(self.target) + timedelta(days=2)).isoformat()

        guard._store(self.uid).write({
            "seen": {},
            "checks": {
                f"{day1}::home": {
                    "state": "hold", "code": "schedule_unknown",
                    "reason": "已有其他行程，时刻将在抢票前核对；确认无冲突才会下单。",
                    "order_no": None, "date": day1, "route_name": "home",
                    "checked_at": "2026-12-20T10:00:00",
                },
                f"{day1}::work": {
                    "state": "hold", "code": "schedule_unknown",
                    "reason": "已有其他行程，时刻将在抢票前核对；确认无冲突才会下单。",
                    "order_no": None, "date": day1, "route_name": "work",
                    "checked_at": "2026-12-20T10:00:00",
                },
                f"{day2}::home": {
                    "state": "hold", "code": "schedule_unknown",
                    "reason": "已有其他行程，时刻将在抢票前核对；确认无冲突才会下单。",
                    "order_no": None, "date": day2, "route_name": "home",
                    "checked_at": "2026-12-20T10:00:00",
                },
                f"{day2}::work": {
                    "state": "skip", "code": "outside_city",
                    "reason": "当天已有 北京南→杭州东 的车票或有效候补，已跳过当天固定往返。",
                    "order_no": "HZ1", "date": day2, "route_name": "work",
                    "checked_at": "2026-12-20T10:00:00",
                },
                f"{day3}::home": {
                    "state": "hold", "code": "schedule_unknown",
                    "reason": "尚未查全乘车当天所有备选车次的时刻，暂停抢票。",
                    "order_no": None, "date": day3, "route_name": "home",
                    "checked_at": "2026-12-20T12:44:00",
                },
            },
        })

        visible = orders.api_orders_history(start=day1, end=day3, cached_only=True, user_id=self.uid)["trip_checks"]
        self.assertEqual([(c["date"], c["route_name"], c["code"]) for c in visible], [
            (day2, "work", "outside_city"),
            (day3, "home", "schedule_unknown"),
        ])

        morning_ticket = dict(self.ticket, train_code="C2002", from_station="天津", to_station="北京南", departure_time="08:00")
        query = self.mock(train_query, "list_trains", return_value={"trains": [
            {"train_no": "G1", "from_station": "北京南", "to_station": "天津",
             "from_time": "18:30", "to_time": "19:00", "duration": "00:30"},
        ]})
        decision = guard.check_route(self.uid, self.route, day1, result=self.fresh([morning_ticket]))
        self.assertEqual(decision["state"], "allow")
        query.assert_called_once()

    def test_normalized_arrival_keeps_explicit_date_and_does_not_guess_midnight(self):
        fields = order_history._arrival_fields({"arrive_train_date_page": self.target + " 23:20", "duration": "25:30"})
        self.assertEqual(fields["arrival_at"], self.target + "T23:20")
        self.assertEqual(fields["duration"], "25:30")
        self.assertEqual(order_history._arrival_fields({"arrive_time": "00:20"}), {})

    def test_incomplete_pending_order_cannot_disappear_into_empty_success(self):
        self.mock(order_history, "_fetch_history_chunk", return_value=[])
        self.mock(order_history, "_fetch_pending", return_value=[{"sequence_no": "UNKNOWN"}])
        self.mock(order_history, "_fetch_candidate", return_value=[])
        result = order_history.query_guard_orders(object(), date.today(), date.today())
        self.assertEqual(result["tickets"], [])
        self.assertFalse(result["guard_complete"])
        check = guard.check_route(self.uid, self.route, self.target, result=result)
        self.assertEqual(check["code"], "query_incomplete")


class OrdinarySubmissionTests(unittest.TestCase):
    setUp = TripGuardTests.setUp
    mock = TripGuardTests.mock
    def make_runner(self, confirmation=None):
        class Base:
            def _book_ticket(self, candidate, passengers):
                result = self.client.confirm_single_for_queue()
                return result[0]
        cls = guarded_runner.protected_runner(Base, self.uid, "home")
        runner = cls()
        runner.cfg = SimpleNamespace(from_station="北京南", to_station="天津", passenger_names=["测试乘客"],
                                     preferred_trains=["G1"], train_date=self.target)
        runner.client = SimpleNamespace(confirm_single_for_queue=confirmation or Mock(return_value=(True, "OK")))
        runner._preflight_done = True
        return runner

    def test_pending_confirmation_blocks_submit_without_network_queries(self):
        checker = self.mock(guard, "check_route", side_effect=AssertionError("下单中禁止联网查订单"))
        guard.begin_confirmation(self.uid, self.route, self.target, "ordinary")
        confirm = Mock()
        runner = self.make_runner(confirm)
        with self.assertRaisesRegex(Exception, "TRIP_GUARD_HOLD"):
            runner._book_ticket({}, {})
        checker.assert_not_called()
        confirm.assert_not_called()
        self.assertIn("pending_submission", guard.snapshot(self.uid))

    def test_missing_preflight_blocks_submit(self):
        runner = self.make_runner()
        runner._preflight_done = False
        with self.assertRaisesRegex(Exception, "本轮尚未完成抢票前核对"):
            runner._book_ticket({}, {})
        runner.client.confirm_single_for_queue.assert_not_called()

    def test_confirmation_timeout_keeps_protection(self):
        self.mock(guard, "check_route", return_value={"state": "allow"})
        runner = self.make_runner(Mock(side_effect=TimeoutError("unknown")))
        with self.assertRaisesRegex(Exception, "ORDER_RESULT_UNCERTAIN"):
            runner._book_ticket({}, {})
        self.assertIn("pending_submission", guard.snapshot(self.uid))

    def test_explicit_confirmation_rejection_releases_protection(self):
        self.mock(guard, "check_route", return_value={"state": "allow"})
        runner = self.make_runner(Mock(return_value=(False, "拒绝")))
        self.assertFalse(runner._book_ticket({}, {}))
        self.assertNotIn("pending_submission", guard.snapshot(self.uid))


if __name__ == "__main__":
    unittest.main()
