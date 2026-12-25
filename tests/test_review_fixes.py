"""隔离验证扫码清理、停用用户、订单刷新、候补提交和路线校验。"""
import json
import sys
import tempfile
import unittest
from collections import deque
from contextlib import nullcontext
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException, Response
from starlette.requests import Request

from app import candidate_purchase as candidate
from app import config as cfg
from app import grab_history, grab_runner, login_service, order_history, routes_store, sale_time, scheduling, whitelist_store
from app import trip_guard
from app.routers import auth, routes
from app.store import JSONStore


def cookie_request(value):
    return Request({"type": "http", "headers": [(b"cookie", f"scan_temp_id={value}".encode())]})


def api_response(data, text=""):
    return SimpleNamespace(json=lambda: data, text=text, raise_for_status=lambda: None)


class ReviewFixTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        # 此文件单测候补接口步骤；真实订单保护另由回归测试覆盖。
        order_check = patch.object(order_history, "candidate_block_reason", return_value=None)
        order_check.start()
        self.addCleanup(order_check.stop)
        final_check = patch.object(trip_guard, "check_route", return_value={"state": "allow"})
        final_check.start()
        self.addCleanup(final_check.stop)
        data_dir = patch.object(cfg, "USERS_DIR", self.base / "users")
        data_dir.start()
        self.addCleanup(data_dir.stop)

    def test_scan_cookie_cannot_delete_outside_temporary_directory(self):
        users = self.base / "runtime" / "users"
        valid = "pending_" + "a" * 32
        (users / valid).mkdir(parents=True)
        outsider = self.base / "outside"
        outsider.mkdir()
        (outsider / "keep.txt").write_text("keep")
        with patch.object(cfg, "RUNTIME_USERS_DIR", users):
            auth.api_scan_cancel(cookie_request(f"{valid}/../../../outside"), Response())
            self.assertTrue((outsider / "keep.txt").exists())
            auth.api_scan_cancel(cookie_request(valid), Response())
            self.assertFalse((users / valid).exists())

    def test_public_scan_waits_on_page_and_releases_capacity_when_worker_exits(self):
        with patch.object(login_service, "_login_states", {}), \
                patch.object(login_service, "_anonymous_scan_workers", {}), \
                patch.object(login_service, "_anonymous_scan_starts", deque()), \
                patch.object(login_service, "_MAX_ANONYMOUS_SCANS", 1), \
                patch.object(login_service, "_MAX_SCAN_STARTS_PER_CLIENT", 2), \
                patch.object(login_service.threading, "Thread") as thread, \
                patch.object(cfg, "RUNTIME_USERS_DIR", self.base / "runtime"):
            first = auth.api_scan_start(cookie_request(""), Response())
            first_worker = thread.call_args.kwargs["target"]
            self.assertTrue(first["in_progress"])
            self.assertFalse(first["qr_ready"])
            reused = auth.api_scan_start(cookie_request(first["temp_id"]), Response())
            self.assertEqual(reused["temp_id"], first["temp_id"])
            thread.assert_called_once()
            auth.api_scan_cancel(cookie_request(first["temp_id"]), Response())
            with self.assertRaises(HTTPException) as busy:
                auth.api_scan_start(cookie_request(""), Response())
            self.assertEqual(busy.exception.status_code, 429)
            first_worker()
            second = auth.api_scan_start(cookie_request(""), Response())
            auth.api_scan_cancel(cookie_request(second["temp_id"]), Response())
            thread.call_args.kwargs["target"]()
            with self.assertRaises(HTTPException) as limited:
                auth.api_scan_start(cookie_request(""), Response())
            self.assertEqual(limited.exception.status_code, 429)
            self.assertIn("频繁", limited.exception.detail)

    def test_store_reports_invalid_data_and_keeps_original_file(self):
        path = self.base / "records.json"
        store = JSONStore(path, {"users": []})
        self.assertEqual(store.read(), {"users": []})
        bad = b'{"users": ['
        path.write_bytes(bad)
        with self.assertRaises(json.JSONDecodeError), self.assertLogs("train.store", "ERROR"):
            store.read()
        self.assertEqual(path.read_bytes(), bad)

    def test_candidate_prefers_configured_train_order(self):
        early = {"station_train_code": "G1", "from_station_telecode": "AAA", "to_station_telecode": "BBB"}
        preferred = {**early, "station_train_code": "G2"}
        client = SimpleNamespace(cfg=SimpleNamespace(), query_tickets=lambda *_: [early, preferred])
        day = date.today().isoformat()
        self.assertIs(candidate._find_target_ticket(client, day, "AAA", "BBB", ["g2", "G1"]), preferred)
        self.assertIs(candidate._find_target_ticket(client, day, "AAA", "BBB", ["G3", "G1"]), early)

    def test_disabling_and_deleting_user_remove_jobs_and_block_execution(self):
        uid = "disabled1"
        store = JSONStore(self.base / "whitelist.json", {"version": 1, "users": []})
        store.write({"version": 1, "users": [{"user_id": uid, "disabled": False, "identity_kind": "username"}]})
        job = SimpleNamespace(id=scheduling._job_id(uid, "home"), remove=Mock())
        route = {"name": "home", "start_at": "09:00:00", "enabled": True}
        with patch.object(whitelist_store, "_store", store), \
                patch.object(scheduling.scheduler, "get_jobs", return_value=[job]), \
                patch.object(scheduling.rs, "list_routes", return_value=[route]), \
                patch.object(scheduling, "_schedule_one") as schedule, \
                patch.object(grab_runner, "get_route", return_value=route), \
                patch.object(grab_runner, "_run_route_locked") as run:
            data = store.read()
            data["users"][0]["disabled"] = True
            store.write(data)
            self.assertEqual(whitelist_store.all_user_ids(), [])
            scheduling.reload_jobs(uid)
            job.remove.assert_called_once()
            schedule.assert_not_called()
            self.assertTrue(grab_runner.run_route(uid, "home")["skipped"])
            run.assert_not_called()
            with patch.object(grab_runner, "resolve_passengers", return_value=["甲"]), \
                    patch("app.train_schedule.backfill_route"), \
                    patch.object(grab_runner, "_render_config") as render:
                late = grab_runner._run_route_locked(
                    uid, route, "home", date.today(), dry_run=False, start_now=True, login_only=False,
                )
                self.assertTrue(late["skipped"])
                render.assert_not_called()

            data = store.read()
            data["users"][0]["disabled"] = False
            store.write(data)
            scheduling.reload_jobs(uid)
            schedule.assert_called_once()

            whitelist_store.delete_whitelist(uid)
            scheduling.reload_jobs(uid)
            self.assertEqual(schedule.call_count, 1)
            self.assertTrue(grab_runner.run_route(uid, "home")["skipped"])

    def test_complete_refresh_removes_missing_unpaid_order_but_keeps_history(self):
        day = date.today()
        unpaid = {"order_no": "old", "train_code": "G1", "passenger_name": "甲",
                  "date": day.isoformat(), "is_pending": True, "is_candidate": False}
        historical = {**unpaid, "order_no": "history", "is_pending": False}
        with patch.object(order_history, "_read_cache", return_value={"tickets": [unpaid, historical]}), \
                patch.object(order_history, "_write_cache") as write, \
                patch.object(order_history.login_service, "authed_session", return_value=nullcontext(object())), \
                patch.object(order_history, "_preflight_orders"), \
                patch.object(order_history, "_fetch_history_chunk", return_value=[]), \
                patch.object(order_history, "_fetch_pending", return_value=[]), \
                patch.object(order_history, "_fetch_candidate", return_value=[]), \
                patch.object(order_history.login_service, "mark_business_ok"):
            result = order_history.query_history("review-order", day, day, force=True, merge=True)
        self.assertEqual(result["tickets"], [historical])
        self.assertEqual(write.call_args.args[1]["tickets"], [historical])

    def _candidate_context(self, responses):
        def post(url, **kwargs):
            endpoint = url.rsplit("/", 1)[-1]
            return api_response(responses[endpoint])

        client = SimpleNamespace(
            cfg=SimpleNamespace(request_timeout_seconds=1),
            session=SimpleNamespace(get=Mock(), post=Mock(side_effect=post)),
        )
        return client

    def test_candidate_selects_exact_destination_among_same_train_segments(self):
        segments = [
            {"station_train_code": "C2595", "from_station_telecode": "VNP",
             "to_station_telecode": code}
            for code in ("WWP", "TJP", "TGP", "YKP")
        ]
        client = SimpleNamespace(
            cfg=SimpleNamespace(train_date=None),
            query_tickets=Mock(return_value=segments),
        )
        chosen = candidate._find_target_ticket(
            client, "2026-10-23", "VNP", "YKP", ["C2595"]
        )
        self.assertEqual(chosen["to_station_telecode"], "YKP")
        self.assertIsNone(candidate._find_target_ticket(
            client, "2026-10-23", "VNP", "ZZZ", ["C2595"]
        ))

    @staticmethod
    def _candidate_responses(day, *, passengers=None, confirm_flag=True, queue_status="1"):
        people = passengers if passengers is not None else [{
            "passenger_name": "甲", "passenger_type": "1",
            "passenger_id_type_code": "1", "passenger_id_no": "test-id",
            "allEncStr": "test-enc",
        }]
        return {
            "submitOrderRequest": {"status": True, "data": {"flag": True}},
            "getPassengerDTOs": {"status": True, "data": {"normal_passengers": people}},
            "passengerInitApi": {"status": True, "data": {
                "hbTrainList": [{"station_train_code": "G1", "train_date": day, "seat_type_code": "O"}],
                "jzdhDiffSelect": ["20", "360"], "if_check_slide_passcode": "0", "checkcode": "0",
            }},
            "confirmHB": {"status": True, "data": {"flag": confirm_flag}},
            "queryQueue": {"status": True, "data": {"flag": True, "status": queue_status}},
        }

    def test_candidate_trial_and_precheck_do_not_block_real_confirmation(self):
        candidate._attempted_keys.clear()
        day = (date.today() + timedelta(days=1)).isoformat()
        route = {"name": "home", "from": "甲站", "to": "乙站", "trains": ["G1"], "passengers": ["甲"]}
        responses = self._candidate_responses(day)
        client = self._candidate_context(responses)
        ticket = {"secret_str": "fake", "station_train_code": "G1"}
        with patch.object(candidate, "_stations_map", return_value={"甲站": "AAA", "乙站": "BBB"}), \
                patch.object(candidate.login_service, "authed_session", return_value=nullcontext(client)), \
                patch.object(candidate.login_service, "check_session_with_recovery", return_value=True), \
                patch.object(candidate.login_service, "mark_business_ok"), \
                patch.object(candidate, "_find_target_ticket", return_value=ticket), \
                patch("app.notifier.push") as push:
            self.assertEqual(candidate.try_book_for_route("review-candidate", route, day, dry_run=True)["ok"], True)
            self.assertFalse(candidate._attempted_recently("review-candidate", "home", day))
            push.assert_not_called()
            self.assertEqual(candidate.try_book_for_route("review-candidate", route, day)["ok"], True)
            self.assertEqual(candidate.try_book_for_route("review-candidate", route, day)["step"], "dedup")
        push.assert_called_once()
        self.assertEqual(push.call_args.args[1], "candidate_submitted")
        self.assertIn("待支付", push.call_args.args[2])
        self.assertEqual(sum("confirmHB" in c.args[0] for c in client.session.post.call_args_list), 1)
        confirm = next(c for c in client.session.post.call_args_list if "confirmHB" in c.args[0])
        self.assertEqual(confirm.kwargs["data"]["passengerInfo"], "1#甲#1#test-id#test-enc#0;")
        self.assertEqual(confirm.kwargs["data"]["realize_limit_time_diff"], "20")
        self.assertNotIn("REPEAT_SUBMIT_TOKEN", confirm.kwargs["data"])
        self.assertFalse(any("checkOrderInfo" in c.args[0] for c in client.session.post.call_args_list))
        self.assertEqual(candidate.try_book_for_route("review-config", {**route, "trains": []}, day)["step"], "config")
        self.assertFalse(candidate._attempted_recently("review-config", "home", day))

    def test_candidate_requires_every_selected_passenger(self):
        people = [{"passenger_name": "甲"}]
        self.assertIsNone(candidate._build_passenger_strs(people, ["甲", "乙"], "O"))
        self.assertEqual(candidate._build_passenger_strs(people, ["甲"], "O")["count"], 1)

        candidate._attempted_keys.clear()
        day = (date.today() + timedelta(days=1)).isoformat()
        route = {"name": "home", "from": "甲站", "to": "乙站", "trains": ["G1"],
                 "passengers": ["甲", "乙"]}
        client = self._candidate_context(self._candidate_responses(day, passengers=people))
        with patch.object(candidate, "_stations_map", return_value={"甲站": "AAA", "乙站": "BBB"}), \
                patch.object(candidate.login_service, "authed_session", return_value=nullcontext(client)), \
                patch.object(candidate.login_service, "check_session_with_recovery", return_value=True), \
                patch.object(candidate, "_find_target_ticket", return_value={"secret_str": "fake", "station_train_code": "G1"}):
            result = candidate.try_book_for_route("review-missing", route, day)
        self.assertEqual(result["step"], "build_passengers")
        self.assertIn("乙", result["msg"])
        self.assertFalse(any("confirmHB" in c.args[0] for c in client.session.post.call_args_list))
        self.assertFalse(candidate._attempted_recently("review-missing", "home", day))

    def test_explicit_candidate_rejection_allows_later_retry(self):
        candidate._attempted_keys.clear()
        day = (date.today() + timedelta(days=1)).isoformat()
        route = {"name": "home", "from": "甲站", "to": "乙站", "trains": ["G1"], "passengers": ["甲"]}
        client = self._candidate_context(self._candidate_responses(day, confirm_flag=False))
        with patch.object(candidate, "_stations_map", return_value={"甲站": "AAA", "乙站": "BBB"}), \
                patch.object(candidate.login_service, "authed_session", return_value=nullcontext(client)), \
                patch.object(candidate.login_service, "check_session_with_recovery", return_value=True), \
                patch.object(candidate, "_find_target_ticket", return_value={"secret_str": "fake", "station_train_code": "G1"}):
            first = candidate.try_book_for_route("review-rejected", route, day)
            second = candidate.try_book_for_route("review-rejected", route, day)
        self.assertEqual((first["step"], second["step"]), ("confirmHB", "confirmHB"))
        self.assertFalse(candidate._attempted_recently("review-rejected", "home", day))

    def test_candidate_slide_check_stops_before_confirmation(self):
        candidate._attempted_keys.clear()
        day = (date.today() + timedelta(days=1)).isoformat()
        route = {"name": "home", "from": "甲站", "to": "乙站", "trains": ["G1"], "passengers": ["甲"]}
        responses = self._candidate_responses(day)
        responses["passengerInitApi"]["data"]["if_check_slide_passcode"] = "1"
        client = self._candidate_context(responses)
        with patch.object(candidate, "_stations_map", return_value={"甲站": "AAA", "乙站": "BBB"}), \
                patch.object(candidate.login_service, "authed_session", return_value=nullcontext(client)), \
                patch.object(candidate.login_service, "check_session_with_recovery", return_value=True), \
                patch.object(candidate, "_find_target_ticket", return_value={"secret_str": "fake", "station_train_code": "G1"}):
            result = candidate.try_book_for_route("review-slide", route, day)
        self.assertEqual(result["step"], "verification")
        self.assertFalse(any("confirmHB" in c.args[0] for c in client.session.post.call_args_list))

    def test_candidate_queue_pending_is_not_reported_as_submitted_or_retried(self):
        candidate._attempted_keys.clear()
        day = (date.today() + timedelta(days=1)).isoformat()
        route = {"name": "home", "from": "甲站", "to": "乙站", "trains": ["G1"], "passengers": ["甲"]}
        client = self._candidate_context(self._candidate_responses(day, queue_status="0"))
        with patch.object(candidate, "_stations_map", return_value={"甲站": "AAA", "乙站": "BBB"}), \
                patch.object(candidate.login_service, "authed_session", return_value=nullcontext(client)), \
                patch.object(candidate.login_service, "check_session_with_recovery", return_value=True), \
                patch.object(candidate, "_find_target_ticket", return_value={"secret_str": "fake", "station_train_code": "G1"}), \
                patch.object(candidate.time, "sleep"):
            result = candidate.try_book_for_route("review-pending", route, day)
            second = candidate.try_book_for_route("review-pending", route, day)
        self.assertFalse(result["ok"])
        self.assertEqual(result["step"], "queue_uncertain")
        self.assertEqual(second["step"], "dedup")
        self.assertEqual(sum("confirmHB" in c.args[0] for c in client.session.post.call_args_list), 1)

    def test_candidate_train_mismatch_stops_before_confirmation(self):
        candidate._attempted_keys.clear()
        day = (date.today() + timedelta(days=1)).isoformat()
        route = {"name": "home", "from": "甲站", "to": "乙站", "trains": ["G1"], "passengers": ["甲"]}
        responses = self._candidate_responses(day)
        responses["passengerInitApi"]["data"]["hbTrainList"][0]["station_train_code"] = "G2"
        client = self._candidate_context(responses)
        with patch.object(candidate, "_stations_map", return_value={"甲站": "AAA", "乙站": "BBB"}), \
                patch.object(candidate.login_service, "authed_session", return_value=nullcontext(client)), \
                patch.object(candidate.login_service, "check_session_with_recovery", return_value=True), \
                patch.object(candidate, "_find_target_ticket", return_value={"secret_str": "fake", "station_train_code": "G1"}):
            result = candidate.try_book_for_route("review-mismatch", route, day)
        self.assertEqual(result["step"], "passengerInitApi")
        self.assertFalse(any("confirmHB" in c.args[0] for c in client.session.post.call_args_list))

    def test_no_sellable_seat_is_reported_as_no_matching_ticket(self):
        log_text = "12:45:01 [INFO] 查票接口 queryG: 结果 311 条\n12:45:01 [INFO] 候选 0 个\n已到 STOP_AT，任务结束"
        self.assertTrue(grab_history.parse_log(log_text)["no_matching_ticket"])
        route = {"name": "home", "from": "北京南", "to": "滨海", "trains": ["G1"],
                 "seats": ["二等座"], "use_candidate": False}
        with patch.object(grab_runner.notifier, "push") as push:
            grab_runner._notify_grab_result("review-seat", route, "2026-10-23",
                                            {"status": "failed", "no_matching_ticket": True}, 1)
        self.assertIn("未找到可买余票", push.call_args.args[2])
        self.assertEqual(sale_time.BUILTIN_SALE_TIMES["北京南"], "12:45")

    def test_invalid_route_times_and_date_never_get_saved(self):
        uid = "review-route"
        base = {"name": "home", "from": "甲站", "to": "乙站", "trains": ["G1"]}
        with patch.object(cfg, "USERS_DIR", self.base / "users"), patch.object(routes_store, "_stores", {}):
            for extra in (
                {"start_at": "99:99"},
                {"start_at": "09:00", "schedule": {"G1": "25:61"}},
                {"start_at": "09:00", "expires_at": "2026-02-30"},
            ):
                with self.subTest(extra=extra):
                    body = routes.RouteIn.model_validate({**base, **extra})
                    with self.assertRaises(HTTPException) as error:
                        routes.api_upsert_route(body, user_id=uid)
                    self.assertEqual(error.exception.status_code, 400)
                    self.assertFalse(cfg.user_routes_file(uid).exists())
            saved = routes_store.upsert_route(uid, {**base, "start_at": "09:00"})
            self.assertEqual(saved["start_at"], "09:00:00")
            self.assertEqual(routes_store.cron_for(saved), "55 8 * * *")


if __name__ == "__main__":
    unittest.main()
