"""用真正购票步骤验证开抢前核对一次及提交保护，所有网络均隔离。"""
import sys
import unittest
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "vendor/12306FairTicket")]
import test_order_submit_recovery as recovery_fixtures
import test_review_workflows as candidate_fixtures
from app import calendar_overrides, config, grab_history, guarded_runner, login_service, trip_guard, routes_store, whitelist_store, order_history, candidate_purchase


class GuardedOrderFlowTests(unittest.TestCase):
    setUpClass = classmethod(recovery_fixtures.OrderSubmitRecoveryTests.setUpClass.__func__)
    tearDownClass = classmethod(recovery_fixtures.OrderSubmitRecoveryTests.tearDownClass.__func__)
    _clear_stores = recovery_fixtures.OrderSubmitRecoveryTests._clear_stores
    _make_runner = recovery_fixtures.OrderSubmitRecoveryTests._make_runner
    _ticket_row = recovery_fixtures.OrderSubmitRecoveryTests._ticket_row
    _response = staticmethod(recovery_fixtures.OrderSubmitRecoveryTests._response)
    _page = staticmethod(recovery_fixtures.OrderSubmitRecoveryTests._page)
    _calls = staticmethod(recovery_fixtures.OrderSubmitRecoveryTests._calls)
    _run_program = recovery_fixtures.OrderSubmitRecoveryTests._run_program

    def setUp(self):
        recovery_fixtures.OrderSubmitRecoveryTests.setUp(self)
        for owner, attr, kwargs in (
            (config, "USERS_DIR", {"new": self.base / "users"}),
            (routes_store, "get_route", {"return_value": self.route}),
            (whitelist_store, "get_by_user_id", {"return_value": {"identity_kind": "username"}}),
            (calendar_overrides, "get_for", {"return_value": None}),
        ):
            p = patch.object(owner, attr, **kwargs)
            p.start()
            self.addCleanup(p.stop)

    def fresh(self, tickets=None):
        return {"tickets": tickets or [], "from_cache": False, "partial": False, "warnings": []}

    def protected(self, mode="success", *, mock_saved_login=True, **kwargs):
        runner = self._make_runner(mode, **kwargs)
        runner.client.session.hooks = {"response": []}
        runner.client.session.send = Mock(side_effect=AssertionError("测试只允许模拟请求"))
        runner.__class__ = guarded_runner.protected_runner(type(runner), self.uid, self.route["name"])
        if mock_saved_login:
            runner._ensure_saved_login = runner.client.ensure_login
        return runner

    def existing(self):
        return {"date": self.target, "train_code": "G1", "from_station": "甲站", "to_station": "乙站",
                "passenger_name": "测试乘客", "order_no": "MANUAL", "status": "已出票"}

    def test_background_login_uses_existing_session_without_starting_scan(self):
        for failure, status in ((None, "login_required"), (requests.Timeout(), "error")):
            with self.subTest(status=status):
                runner = self.protected(mock_saved_login=False)
                runner.client.session.cookies = Mock()
                original_login = runner.client.ensure_login = Mock()
                with patch.object(login_service, "session_cookies_path", return_value=SimpleNamespace(exists=lambda: True)), \
                        patch.object(login_service.SessionClient, "load_cookies"), \
                        patch.object(login_service, "check_session_with_recovery",
                                     side_effect=failure, return_value=False) as check:
                    rc, log = self._run_program(runner)
                self.assertNotEqual(rc, 0)
                self.assertEqual(grab_history.parse_log(log)["outcome"], status)
                self.assertIs(check.call_args.args[0].session, runner.client.session)
                original_login.assert_not_called()
                self.assertEqual(self._calls(runner, "submitOrderRequest"), [])

    def test_existing_ticket_stops_before_initial_order_request(self):
        runner = self.protected()
        with patch.object(order_history, "query_guard_orders", return_value=self.fresh([self.existing()])):
            rc, log = self._run_program(runner)
        self.assertNotEqual(rc, 0)
        self.assertIn("TRIP_GUARD_SKIP", log)
        self.assertEqual(len(self._calls(runner, "submitOrderRequest")), 0)
        self.assertEqual(len(self._calls(runner, "confirmSingleForQueue")), 0)

    def test_order_check_runs_once_before_waiting_and_never_during_submission(self):
        runner = self.protected()
        events = []
        post = runner.client.session.post.side_effect

        def request(url, **kwargs):
            events.append(url.rsplit("/", 1)[-1])
            return post(url, **kwargs)

        def check(*args):
            events.append("preflight")
            return self.fresh()

        runner.client.session.post.side_effect = request
        with patch.object(order_history, "query_guard_orders", side_effect=check) as query, \
                patch.object(runner, "_wait_for_query_start", side_effect=lambda _: events.append("wait")):
            rc, log = self._run_program(runner)
        self.assertEqual(rc, 0, log)
        query.assert_called_once()
        self.assertLess(events.index("preflight"), events.index("wait"))
        self.assertLess(events.index("wait"), events.index("submitOrderRequest"))
        self.assertEqual(len(self._calls(runner, "submitOrderRequest")), 1)
        self.assertEqual(len(self._calls(runner, "confirmSingleForQueue")), 1)

    def test_daily_test_records_exact_order_from_successful_receipt(self):
        self.route.update(name=trip_guard.TEST_PAYMENT_ROUTE, mode="daily", to="北京南")
        self.route["from"] = "天津"
        runner = self.protected()
        runner.cfg.from_station = "天津"
        runner.cfg.to_station = "北京南"
        runner.stations.code = {"天津": "AAA", "北京南": "BBB"}.__getitem__
        deadline = datetime.now().replace(microsecond=0) + timedelta(minutes=41)
        get = runner.client.session.get.side_effect

        def reply(url, **kwargs):
            if url.endswith("/queryOrderWaitTime"):
                return self._response({"status": True, "data": {
                    "orderId": "TESTORDER1", "pay_end_time": deadline.isoformat(),
                }})
            return get(url, **kwargs)

        runner.client.session.get.side_effect = reply
        with patch.object(order_history, "query_guard_orders", return_value=self.fresh()) as query:
            rc, log = self._run_program(runner)
        self.assertEqual(rc, 0, log)
        query.assert_called_once()
        state = trip_guard.snapshot(self.uid)
        self.assertEqual(state["pending_submission"]["order_no"], "TESTORDER1")
        saved = state["test_payment_orders"]["TESTORDER1"]
        self.assertEqual((saved["target"], saved["trains"], saved["recheck_at"]),
                         (self.target, ["G1"], deadline.isoformat()))

    def test_thirteen_empty_rejections_do_not_repeat_order_queries(self):
        runner = self.protected(confirm_payload={
            "validateMessagesShowId": "_validatorMessage", "status": False,
            "httpstatus": 200, "messages": [], "validateMessages": {},
        })
        runner.cfg.max_retries = 13
        runner.cfg.only_preferred_trains = True
        runner.cfg.preferred_trains = ["G1"]
        runner.preferred_order = {"G1": 0}
        self.route["trains"] = ["G1"]
        with patch.object(order_history, "query_guard_orders", return_value=self.fresh()) as query:
            rc, log = self._run_program(runner)
        self.assertNotEqual(rc, 0)
        query.assert_called_once()
        self.assertEqual(len(self._calls(runner, "confirmSingleForQueue")), 13)
        self.assertNotIn("pending_submission", trip_guard.snapshot(self.uid))

    def test_manual_skip_during_wait_stops_submission_without_querying_again(self):
        runner = self.protected()
        with patch.object(order_history, "query_guard_orders", return_value=self.fresh()) as query, \
                patch.object(runner, "_wait_for_query_start", side_effect=lambda _: setattr(calendar_overrides.get_for, "return_value", "skip")):
            rc, log = self._run_program(runner)
        self.assertNotEqual(rc, 0)
        query.assert_called_once()
        self.assertIn("TRIP_GUARD_SKIP", log)
        self.assertEqual(len(self._calls(runner, "submitOrderRequest")), 0)

    def test_no_conflict_completes_once_but_next_task_waits_for_official_result(self):
        runner = self.protected()
        with patch.object(order_history, "query_guard_orders", return_value=self.fresh()):
            rc, log = self._run_program(runner)
            next_runner = self.protected()
            next_rc, next_log = self._run_program(next_runner)
        self.assertEqual(rc, 0, log)
        self.assertEqual(len(self._calls(runner, "confirmSingleForQueue")), 1)
        self.assertNotEqual(next_rc, 0)
        self.assertIn("TRIP_GUARD_HOLD", next_log)
        self.assertEqual(len(self._calls(next_runner, "submitOrderRequest")), 0)

    def test_network_loss_after_final_confirmation_never_releases_protection(self):
        runner = self.protected("confirm_network")
        with patch.object(order_history, "query_guard_orders", return_value=self.fresh()):
            rc, log = self._run_program(runner)
        self.assertNotEqual(rc, 0)
        self.assertIn("ORDER_RESULT_UNCERTAIN", log)
        self.assertIn("pending_submission", trip_guard.snapshot(self.uid))

    def test_explicit_queue_rejection_releases_protection(self):
        for ok in (True, False):
            with self.subTest(ok=ok):
                runner = self.protected()
                with patch.object(order_history, "query_guard_orders", return_value=self.fresh()), \
                        patch.object(runner.client, "query_order_wait_time", return_value=(ok, {"msg": "没有足够的票!"})):
                    self._run_program(runner)
                self.assertGreater(len(self._calls(runner, "confirmSingleForQueue")), 0)
                self.assertNotIn("pending_submission", trip_guard.snapshot(self.uid))

    def test_returned_order_number_keeps_protection_despite_failure_message(self):
        runner = self.protected()
        with patch.object(order_history, "query_guard_orders", return_value=self.fresh()), \
                patch.object(runner.client, "query_order_wait_time", return_value=(True, {
                    "orderId": "SYNTHETIC-ORDER", "msg": "没有足够的票!",
                })):
            rc, log = self._run_program(runner)
        self.assertEqual(rc, 0, log)
        self.assertIn("pending_submission", trip_guard.snapshot(self.uid))

    def test_wait_query_network_loss_keeps_protection(self):
        runner = self.protected("wait_network")
        with patch.object(order_history, "query_guard_orders", return_value=self.fresh()):
            rc, log = self._run_program(runner)
        self.assertNotEqual(rc, 0)
        self.assertIn("ORDER_RESULT_UNCERTAIN", log)
        self.assertIn("pending_submission", trip_guard.snapshot(self.uid))

    def test_early_stop_waits_for_opening_and_triggers_candidate_on_sold_out(self):
        runner = self.protected("no_stock")
        runner.cfg.max_retries = 50
        runner.cfg.only_preferred_trains = True
        runner.cfg.preferred_trains = ["G1"]
        runner.preferred_order = {"G1": 0}
        self.route["trains"] = ["G1"]
        self.route["use_candidate"] = True

        base_now = datetime(2026, 12, 2, 12, 45, 0)
        # 前两轮返回未起售 '*'，随后时间推进超过 15 秒并连续返回 '无'。
        stock_seq = ["*", "*", "无", "无", "无", "无"]
        time_offsets = [0, 1, 16, 17, 18, 19, 20, 21]
        query_idx = {"n": 0}
        clock_idx = {"n": 0}

        def fake_now():
            i = min(clock_idx["n"], len(time_offsets) - 1)
            return base_now + timedelta(seconds=time_offsets[i])

        def fake_get(url, **kwargs):
            idx = query_idx["n"]
            query_idx["n"] += 1
            clock_idx["n"] = idx
            stock = stock_seq[min(idx, len(stock_seq) - 1)]
            row = self._ticket_row("G1", stock).split("|")
            if stock == "*":
                row[1] = "12点45分起售"
                row[11] = "N"
            return self._response({"status": True, "data": {
                "result": ["|".join(row)],
                "map": {"AAA": "甲站", "BBB": "乙站"},
            }})

        runner.clock = SimpleNamespace(sync=Mock(), now=fake_now, sleep_until=Mock())
        runner.client.session.get.side_effect = fake_get
        with patch.object(order_history, "query_guard_orders", return_value=self.fresh()):
            rc, log = self._run_program(runner)
        self.assertEqual(rc, 1)
        self.assertIn("[EARLY_STOP_FOR_CANDIDATE]", log)
        # 2 轮未起售 '*' + 3 轮连续 '无' = 5 轮即提前结束，绝不刷满 50 轮。
        self.assertEqual(len(self._calls(runner, "queryG")), 5)
        parsed = grab_history.parse_log(log)
        self.assertEqual(parsed["outcome"], "failed")

    def test_early_stop_on_first_shortage_after_three_seconds_with_stale_stock(self):
        runner = self.protected(confirm_payload={
            "status": True,
            "data": {"submitStatus": False, "errMsg": "余票不足！"},
        })
        runner.cfg.max_retries = 20
        runner.cfg.only_preferred_trains = True
        runner.cfg.preferred_trains = ["G1"]
        runner.preferred_order = {"G1": 0}
        self.route["trains"] = ["G1"]
        self.route["use_candidate"] = True

        base_now = datetime(2026, 12, 2, 12, 45, 0)
        step = {"t": 0}

        def advance_now():
            return base_now + timedelta(seconds=step["t"])

        orig_post = runner.client.session.post.side_effect

        def post_and_tick(url, **kwargs):
            if url.endswith("/confirmSingleForQueue"):
                step["t"] += 10
            return orig_post(url, **kwargs)

        runner.clock = SimpleNamespace(sync=Mock(), now=advance_now, sleep_until=Mock())
        runner.client.session.post.side_effect = post_and_tick
        with patch.object(order_history, "query_guard_orders", return_value=self.fresh()):
            rc, log = self._run_program(runner)
        self.assertEqual(rc, 1)
        self.assertIn("[EARLY_STOP_FOR_CANDIDATE]", log)
        self.assertEqual(len(self._calls(runner, "queryG")), 1)
        self.assertEqual(len(self._calls(runner, "confirmSingleForQueue")), 1)
        self.assertEqual(grab_history.parse_log(log)["outcome"], "failed")

    def test_full_queue_then_wait_rejection_tries_both_trains_once(self):
        runner = self.protected()
        start = datetime(2026, 12, 25, 12, 45)
        runner.clock = SimpleNamespace(sync=Mock(), now=lambda: start, sleep_until=Mock())
        attempts = []

        def queue_count(ticket, *_):
            train = ticket["station_train_code"]
            attempts.append(train)
            runner.clock.now = lambda: start + timedelta(seconds=4)
            return True, {"op_2": "true"} if train == "G1" else {"op_1": "true"}

        with patch.object(order_history, "query_guard_orders", return_value=self.fresh()), \
                patch.object(runner.client, "get_queue_count", side_effect=queue_count), \
                patch.object(runner.client, "query_order_wait_time",
                             return_value=(True, {"msg": "排队人数现已超过余票数"})) as wait:
            rc, log = self._run_program(runner)
        self.assertEqual(rc, 1, log)
        self.assertEqual(attempts, ["G1", "G2"])
        self.assertEqual(len(self._calls(runner, "confirmSingleForQueue")), 1)
        wait.assert_called_once()
        self.assertIn("[EARLY_STOP_FOR_CANDIDATE]", log)
        self.assertEqual(grab_history.parse_log(log)["outcome"], "failed")
        self.assertNotIn("pending_submission", trip_guard.snapshot(self.uid))

    def test_early_stop_disabled_when_use_candidate_is_false(self):
        runner = self.protected("no_stock")
        runner.cfg.max_retries = 6
        runner.cfg.only_preferred_trains = True
        runner.cfg.preferred_trains = ["G1"]
        runner.preferred_order = {"G1": 0}
        self.route["trains"] = ["G1"]
        self.route["use_candidate"] = False

        base_now = datetime(2026, 12, 2, 12, 45, 0)
        calls = {"n": 0}

        def fake_now():
            calls["n"] += 1
            return base_now + timedelta(seconds=calls["n"] * 5)

        runner.clock = SimpleNamespace(sync=Mock(), now=fake_now, sleep_until=Mock())
        with patch.object(order_history, "query_guard_orders", return_value=self.fresh()):
            rc, log = self._run_program(runner)
        self.assertEqual(rc, 1)
        self.assertNotIn("[EARLY_STOP_FOR_CANDIDATE]", log)
        self.assertEqual(len(self._calls(runner, "queryG")), 6)

    def _mount_guard_session(self, runner, replies):
        from collections import deque
        from email.message import Message
        from http.cookiejar import MozillaCookieJar
        from urllib.parse import urlsplit

        session_file = Path(runner.cfg.session_file)
        session_file.parent.mkdir(parents=True, exist_ok=True)
        jar = MozillaCookieJar(str(session_file))
        jar.set_cookie(requests.cookies.create_cookie("uamtk", "saved-guard-uamtk", domain="kyfw.12306.cn", path="/"))
        jar.set_cookie(requests.cookies.create_cookie("tk", "stale-guard-tk", domain="kyfw.12306.cn", path="/otn"))
        jar.save(ignore_discard=True, ignore_expires=True)

        class OfflineRail(requests.adapters.BaseAdapter):
            def __init__(self, items):
                self.queue = deque(items)
                self.calls = []

            def send(self, request, **kwargs):
                path = urlsplit(request.url).path
                step = path.rsplit("/", 1)[-1]
                self.calls.append((step, request.headers.get("Cookie", "")))
                expected, payload, status, headers = self.queue.popleft()
                if step != expected:
                    raise AssertionError(f"期待 {expected}，实际 {step}")
                resp = requests.Response()
                resp.url, resp.request, resp.status_code = request.url, request, status
                for k, v in headers.items():
                    if k != "Set-Cookie":
                        resp.headers[k] = v
                if isinstance(payload, dict):
                    resp.headers.setdefault("Content-Type", "application/json")
                    body = json.dumps(payload, ensure_ascii=False).encode()
                elif isinstance(payload, str):
                    resp.headers.setdefault("Content-Type", "text/html; charset=utf-8")
                    body = payload.encode()
                else:
                    body = payload
                resp._content, resp._content_consumed = body, True
                msg = Message()
                sc = headers.get("Set-Cookie")
                if sc:
                    for item in (sc if isinstance(sc, (list, tuple)) else [sc]):
                        msg["Set-Cookie"] = item
                resp.raw = SimpleNamespace(_original_response=SimpleNamespace(msg=msg))
                requests.cookies.extract_cookies_to_jar(resp.cookies, request, resp.raw)
                return resp

            def close(self):
                pass

        adapter = OfflineRail(replies)
        session = requests.Session()
        self.addCleanup(session.close)
        session.trust_env = False
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        runner.client.session = session
        return session_file, adapter

    def test_preflight_guard_orders_recovers_once_on_302_for_railway_client(self):
        runner = self.protected(mock_saved_login=False)
        self.assertFalse(isinstance(runner.client, login_service.SessionClient))
        self.assertFalse(hasattr(runner.client, "recovered_login"))
        login_service.forget_state(self.uid)
        self.addCleanup(login_service.forget_state, self.uid)

        passenger_reply = ("getPassengerDTOs", {"status": True, "data": {"normal_passengers": [{
            "passenger_name": "测试乘客", "passenger_type": "1",
            "passenger_id_type_code": "1", "passenger_id_no": "test-id",
            "mobile_no": "test-mobile", "allEncStr": "test-enc",
        }]}}, 200, {})
        replies = [
            # 1. _ensure_saved_login 核对在线 + 预选乘车人
            ("checkUser", {"status": True, "data": {"flag": True}}, 200, {}),
            passenger_reply,
            # 2. 开抢前 query_guard_orders -> queryMyOrder 遇到 302 跳登录页 -> 触发单次 uamtk 自愈并重试
            ("queryMyOrder", b"", 302, {"Location": "/otn/login/init", "Set-Cookie": "tk=anon-bad; Path=/otn"}),
            ("init", "<html>login</html>", 200, {}),
            ("checkUser", {"status": True, "data": {"flag": False}}, 200, {}),
            ("uamtk", {"result_code": 0, "newapptk": "guard-newapptk"}, 200, {"Set-Cookie": "uamtk=renewed-guard-uamtk; Path=/"}),
            ("uamauthclient", {"result_code": 0}, 200, {"Set-Cookie": "tk=renewed-guard-tk; Path=/otn"}),
            ("checkUser", {"status": True, "data": {"flag": True}}, 200, {}),
            ("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}}, 200, {}),
            ("queryMyOrderNoComplete", {"status": True, "httpstatus": 200, "messages": []}, 200, {}),
            ("queryQueue", {"status": True, "data": {"flag": False, "isAsync": False}}, 200, {}),
            ("queryUnHonourHOrder", {"status": True, "data": {"list": []}}, 200, {}),
            ("queryProcessedHOrder", {"status": True, "data": {"list": []}}, 200, {}),
            # 3. 核对放行后走完正常下单流程
            ("queryG", {"status": True, "data": {
                "result": [self._ticket_row("G1", "有"), self._ticket_row("G2", "有")],
                "map": {"AAA": "甲站", "BBB": "乙站"},
            }}, 200, {}),
            ("submitOrderRequest", {"status": True}, 200, {}),
            ("initDc", self._page(True), 200, {}),
            ("checkOrderInfo", {"status": True, "data": {"submitStatus": True}}, 200, {}),
            ("getQueueCount", {"status": True, "data": {"ticket": "queue-ticket"}}, 200, {}),
            ("confirmSingleForQueue", {"status": True, "data": {"submitStatus": True}, "messages": []}, 200, {}),
            ("queryOrderWaitTime", {"status": True, "data": {"orderId": "GUARDRECOVER1"}}, 200, {}),
        ]
        session_file, adapter = self._mount_guard_session(runner, replies)
        with patch.object(login_service, "session_cookies_path", return_value=session_file), \
                patch.object(login_service, "send_logout_notice") as notice_mock:
            rc, log = self._run_program(runner)

        self.assertEqual(rc, 0, log)
        self.assertFalse(adapter.queue)
        self.assertTrue(runner.client.recovered_login)
        steps = [s for s, _ in adapter.calls]
        self.assertEqual(steps.count("uamtk"), 1)
        self.assertEqual(steps.count("queryMyOrder"), 2)
        uamtk_cookie = next(ck for s, ck in adapter.calls if s == "uamtk")
        self.assertIn("uamtk=saved-guard-uamtk", uamtk_cookie)
        retry_cookie = [ck for s, ck in adapter.calls if s == "queryMyOrder"][1]
        self.assertIn("tk=renewed-guard-tk", retry_cookie)
        disk_text = session_file.read_text(encoding="utf-8")
        self.assertIn("renewed-guard-uamtk", disk_text)
        self.assertIn("renewed-guard-tk", disk_text)
        self.assertNotIn("anon-bad", disk_text)
        notice_mock.assert_not_called()

    def test_preflight_guard_orders_holds_without_loop_on_repeated_302_or_rejected_uamtk(self):
        passenger_reply = ("getPassengerDTOs", {"status": True, "data": {"normal_passengers": [{
            "passenger_name": "测试乘客", "passenger_type": "1",
            "passenger_id_type_code": "1", "passenger_id_no": "test-id",
            "mobile_no": "test-mobile", "allEncStr": "test-enc",
        }]}}, 200, {})
        cases = (
            ("repeated_302", [
                ("checkUser", {"status": True, "data": {"flag": True}}, 200, {}),
                passenger_reply,
                ("queryMyOrder", b"", 302, {"Location": "/otn/login/init"}),
                ("init", "<html>login</html>", 200, {}),
                ("checkUser", {"status": True, "data": {"flag": False}}, 200, {}),
                ("uamtk", {"result_code": 0, "newapptk": "guard-newapptk"}, 200, {}),
                ("uamauthclient", {"result_code": 0}, 200, {}),
                ("checkUser", {"status": True, "data": {"flag": True}}, 200, {}),
                ("queryMyOrder", b"", 302, {"Location": "/otn/login/init"}),
                ("init", "<html>login</html>", 200, {}),
                ("checkUser", {"status": True, "data": {"flag": False}}, 200, {}),
            ]),
            ("rejected_uamtk", [
                ("checkUser", {"status": True, "data": {"flag": True}}, 200, {}),
                passenger_reply,
                ("queryMyOrder", b"", 302, {"Location": "/otn/login/init"}),
                ("init", "<html>login</html>", 200, {}),
                ("checkUser", {"status": True, "data": {"flag": False}}, 200, {}),
                ("uamtk", {"result_code": 1, "result_message": "用户未登录"}, 200, {}),
            ]),
        )
        for name, replies in cases:
            with self.subTest(case=name):
                runner = self.protected(mock_saved_login=False)
                login_service.forget_state(self.uid)
                self.addCleanup(login_service.forget_state, self.uid)
                session_file, adapter = self._mount_guard_session(runner, replies)
                before_bytes = session_file.read_bytes()
                with patch.object(login_service, "session_cookies_path", return_value=session_file), \
                        patch.object(login_service, "send_logout_notice"):
                    rc, log = self._run_program(runner)
                self.assertNotEqual(rc, 0)
                self.assertIn("TRIP_GUARD_HOLD", log)
                self.assertFalse(adapter.queue)
                steps = [s for s, _ in adapter.calls]
                self.assertEqual(steps.count("uamtk"), 1)
                self.assertEqual(steps.count("submitOrderRequest"), 0)
                if name == "rejected_uamtk":
                    self.assertEqual(session_file.read_bytes(), before_bytes)


class CandidateFinalCheckTests(unittest.TestCase):
    setUp = candidate_fixtures.WorkflowTests.setUp
    mock = candidate_fixtures.WorkflowTests.mock
    patch = candidate_fixtures.WorkflowTests.patch
    fresh = candidate_fixtures.WorkflowTests.fresh
    candidate_client = candidate_fixtures.WorkflowTests.candidate_client

    def test_external_ticket_appearing_before_confirm_stops_candidate(self):
        self.route.update({"from": "北京南", "to": "天津"})
        client = self.candidate_client({"status": True, "data": {"flag": True}})
        candidate_purchase._stations_map.return_value = {"北京南": "AAA", "天津": "BBB"}
        ticket = {"date": self.target, "train_code": "G2", "from_station": "北京南", "to_station": "杭州东",
                  "passenger_name": "甲", "status": "已出票", "order_no": "MANUAL"}
        # 1. 标准入口 try_book_for_route 仅做 1 次完整查单（不再重复扫 60 天）即可拦截外部行程。
        order_history.query_history.return_value = self.fresh([ticket])
        result = candidate_purchase.try_book_for_route(self.uid, self.route, self.target)
        self.assertEqual(result["step"], "order_check")
        self.assertIn("固定往返", result["msg"])
        self.assertEqual(order_history.query_history.call_count, 1)
        self.assertEqual(order_history.query_guard_orders.call_count, 0)
        self.assertFalse(any(c.args[0].endswith("/confirmHB") for c in client.session.post.call_args_list))
        self.assertNotIn("pending_submission", trip_guard.snapshot(self.uid))

        # 2. 若直接调用 _submit_for_route（绕过 try_book_for_route），仍兜底执行完整 check_route / query_guard_orders。
        order_history.query_guard_orders.return_value = self.fresh([ticket])
        direct_result = candidate_purchase._submit_for_route(self.uid, self.route, self.target)
        self.assertEqual(direct_result["step"], "order_check")
        self.assertIn("固定往返", direct_result["msg"])
        self.assertEqual(order_history.query_guard_orders.call_count, 1)
        self.assertFalse(any(c.args[0].endswith("/confirmHB") for c in client.session.post.call_args_list))
        self.assertNotIn("pending_submission", trip_guard.snapshot(self.uid))

    def test_candidate_success_not_yet_visible_blocks_other_task(self):
        client = self.candidate_client({"status": True, "data": {"flag": True}})
        self.assertTrue(candidate_purchase.try_book_for_route(self.uid, self.route, self.target)["ok"])
        candidate_purchase._attempted_keys.clear()
        result = candidate_purchase.try_book_for_route(self.uid, {**self.route, "name": "other"}, self.target)
        self.assertEqual(result["step"], "order_check")
        self.assertIn("尚未核实", result["msg"])
        self.assertEqual(sum(c.args[0].endswith("/confirmHB") for c in client.session.post.call_args_list), 1)


class OrderDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.session = requests.Session()
        self.addCleanup(self.session.close)
        client = SimpleNamespace(session=self.session, cfg=SimpleNamespace(choose_seats="DF", passenger_names=["私密姓名"]))
        guarded_runner._install_order_diagnostics(client)
        guarded_runner._install_order_diagnostics(client)
        self.assertEqual(len(self.session.hooks["response"]), 1)
        self.hook = self.session.hooks["response"][0]

    def response(self, endpoint, payload=None, *, text=None, token="private-token"):
        response = requests.Response()
        response.status_code = 200
        response.url = "https://kyfw.12306.cn/otn/confirmPassenger/" + endpoint
        response._content = (text if text is not None else json.dumps(payload)).encode()
        response.encoding = "utf-8"
        response.request = requests.Request("POST", response.url, data={
            "REPEAT_SUBMIT_TOKEN": token, "passengerTicketStr": "私密姓名,私密证件", "oldPassengerStr": "私密手机号",
        }).prepare()
        return response

    def test_empty_rejection_records_token_match_without_private_data(self):
        with self.assertLogs(level="INFO") as logs:
            self.hook(self.response("initDc", text="var globalRepeatSubmitToken = 'private-token';"))
            result = self.response("confirmSingleForQueue", {"status": False, "messages": [], "validateMessages": {}})
            self.assertIs(self.hook(result), result)
        text = "\n".join(logs.output)
        self.assertIn("ORDER_REJECT_NO_REASON", text)
        self.assertIn("购票凭证与确认页一致=True", text)
        for secret in ("private-token", "私密姓名", "私密证件", "私密手机号"):
            self.assertNotIn(secret, text)

    def test_validation_requirement_is_visible(self):
        with self.assertLogs(level="INFO") as logs:
            self.hook(self.response("checkOrderInfo", {"status": True, "data": {
                "submitStatus": True, "ifShowPassCode": "Y", "canChooseSeats": "N", "isRelogin": False,
            }}))
        text = "\n".join(logs.output)
        self.assertIn("要求验证码=Y", text)
        self.assertIn("允许选座=N", text)

    def test_unreadable_diagnostic_never_changes_response_or_logs_body(self):
        response = self.response("confirmSingleForQueue", text="private-unreadable-response")
        with self.assertLogs(level="WARNING") as logs:
            self.assertIs(self.hook(response), response)
        self.assertNotIn("private-unreadable-response", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
