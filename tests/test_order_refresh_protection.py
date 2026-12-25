"""验证真实进程之间的查单保护与未完成订单失败排队缓存双保险核验；不连接 12306，也不发送通知。"""
from collections import deque
from email.message import Message
import json
import selectors
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "vendor/12306FairTicket")]
from app import (
    booking_session,
    config,
    guarded_runner,
    login_service,
    notifier,
    order_history,
    order_query_diagnostics,
    trip_guard,
)
from app.routers import orders as order_api


class OrderRefreshProtectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.patch(config, "USERS_DIR", new=self.root)
        self.uid = "refresh-test"
        self.day = date.today()
        order_history._user_states.clear()
        self.cache = {"tickets": [{"date": self.day.isoformat(), "train_code": "G1"}],
                      "fetched_at": "2026-01-01T10:00:00", "guard_complete": True,
                      "fresh_tickets": [{"date": self.day.isoformat()}]}
        self.patch(order_history, "_read_cache", return_value=self.cache)
        self.worker = self.patch(order_history, "_query_history", return_value={
            "tickets": [], "from_cache": False, "partial": False, "warnings": [], "fetched_at": "fresh"})
        self.network = self.patch(login_service, "authed_session", side_effect=AssertionError("禁止真实网络"))
        self.patch(order_history, "_send_saved_candidate_notices")

    def patch(self, owner, name, **kwargs):
        p = patch.object(owner, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def query(self):
        return order_history.query_history(self.uid, self.day, self.day, force=True)

    def test_force_refresh_returns_old_data_without_network_or_fresh_claim(self):
        with booking_session.booking(self.uid):
            result = self.query()
        self.assertTrue(result["refresh_deferred"])
        self.assertTrue(result["from_cache"])
        self.assertFalse(result["guard_complete"])
        self.assertEqual(result["fresh_tickets"], [])
        self.assertEqual(result["fetched_at"], self.cache["fetched_at"])
        self.assertEqual(result["tickets"], self.cache["tickets"])
        self.assertIn("正在抢票", " ".join(result["warnings"]))
        self.worker.assert_not_called()
        self.network.assert_not_called()
        self.assertTrue(self.cache["guard_complete"])

    def test_cached_page_explains_pause_and_wait_for_refresh(self):
        with booking_session.booking(self.uid):
            result = order_history.cached_history(self.uid, self.day, self.day)
        self.assertIn("正在抢票", " ".join(result["warnings"]))
        result = order_history.cached_history(self.uid, self.day, self.day)
        self.assertIn("等待自动更新", " ".join(result["warnings"]))
        self.worker.assert_not_called()

    def test_page_force_refresh_uses_same_protection(self):
        self.patch(trip_guard, "checks_in_range", return_value=[])
        refresh_plans = self.patch(trip_guard, "refresh_plans")
        with booking_session.booking(self.uid):
            result = order_api.api_orders_history(self.day.isoformat(), self.day.isoformat(),
                                                 force=True, user_id=self.uid)
        self.assertTrue(result["refresh_deferred"])
        self.worker.assert_not_called()
        refresh_plans.assert_not_called()

    def test_refresh_resumes_and_bypasses_old_cache_after_booking(self):
        with booking_session.booking(self.uid):
            self.query()
        result = order_history.query_history(self.uid, self.day, self.day)
        self.assertFalse(result.get("refresh_deferred", False))
        self.worker.assert_called_once_with(self.uid, self.day, self.day,
                                            force=True, include_pending=True, merge=False)
        self.assertFalse(order_history._state_for(self.uid).refresh_deferred)

    def test_deferred_is_not_network_failure_or_order_reconciliation(self):
        path = self.root / "synthetic.cookies"
        path.touch()
        self.patch(login_service, "session_cookies_path", return_value=path)
        failed = self.patch(order_history, "_record_network_fail")
        processed = self.patch(order_history, "_process_pending_orders")
        plans = self.patch(trip_guard, "refresh_plans")
        with booking_session.booking(self.uid):
            self.assertEqual(order_history.auto_refresh_one(self.uid), "deferred")
        failed.assert_not_called()
        processed.assert_not_called()
        plans.assert_not_called()

    def test_minute_tick_refreshes_deferred_user_even_without_pending_payment(self):
        from app import payment_reminder, whitelist_store
        path = self.root / "synthetic.cookies"
        path.touch()
        self.patch(login_service, "session_cookies_path", return_value=path)
        self.patch(whitelist_store, "all_user_ids", return_value=[self.uid])
        self.patch(payment_reminder, "list_items", return_value=[])
        self.patch(order_history, "_process_pending_orders")
        self.patch(trip_guard, "refresh_plans")
        state = order_history._state_for(self.uid)
        state.cold_start_done = True
        with booking_session.booking(self.uid):
            self.query()
        counts = order_history.auto_refresh_all(pending_only=True)
        self.assertEqual(counts["ok"], 1)
        self.worker.assert_called_once()
        self.assertFalse(state.refresh_deferred)

    def test_other_account_is_unaffected(self):
        with booking_session.booking(self.uid):
            with booking_session.order_queries("another-user") as allowed:
                self.assertTrue(allowed)

    def test_inflight_order_query_finishes_before_booking_can_start(self):
        started, entered = threading.Event(), threading.Event()
        def run():
            started.set()
            with booking_session.booking(self.uid):
                entered.set()
        with booking_session.order_queries(self.uid) as allowed:
            self.assertTrue(allowed)
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            self.assertTrue(started.wait(2))
            self.assertFalse(entered.wait(.1))
        self.assertTrue(entered.wait(2))
        thread.join(2)
        self.assertFalse(thread.is_alive())

    def test_child_process_blocks_parent_refresh_and_crash_releases_lock(self):
        code = """import sys
from pathlib import Path
from app import config, booking_session
config.USERS_DIR = Path(sys.argv[1])
with booking_session.booking(sys.argv[2]):
    print('locked', flush=True)
    sys.stdin.read()
"""
        process = subprocess.Popen([sys.executable, "-c", code, str(self.root), self.uid],
                                   cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        def cleanup():
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)
        self.addCleanup(cleanup)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(5), "子进程未准备好")
        self.assertEqual(process.stdout.readline().strip(), b"locked")
        self.assertTrue(self.query()["refresh_deferred"])
        self.worker.assert_not_called()
        process.kill()
        process.wait(timeout=5)
        self.assertFalse(self.query().get("refresh_deferred", False))
        self.worker.assert_called_once()

    def test_runner_protects_wait_and_releases_after_exception(self):
        import requests
        session = requests.Session()
        self.addCleanup(session.close)
        test = self
        class Base:
            cfg = SimpleNamespace(auto_submit=True, choose_seats="1F", passenger_names=["测试人"])
            def __init__(self):
                self.client = SimpleNamespace(session=session, cfg=self.cfg)
            def run(self):
                test.assertTrue(test.query()["refresh_deferred"])
                raise RuntimeError("模拟任务退出")
        runner = guarded_runner.protected_runner(Base, self.uid, "route")()
        with self.assertRaisesRegex(RuntimeError, "模拟任务退出"):
            runner.run()
        self.worker.assert_not_called()
        self.assertFalse(self.query().get("refresh_deferred", False))

    def test_deferred_flag_clears_on_refresh_exception_and_resumes_normal_spacing(self):
        from datetime import datetime
        from app import grab_runner, payment_reminder, whitelist_store

        class Clock(datetime):
            current = datetime(2026, 12, 7, 16, 21)

            @classmethod
            def now(cls, tz=None):
                return cls.current

        path = self.root / "synthetic.cookies"
        path.touch()
        self.patch(login_service, "session_cookies_path", return_value=path)
        self.patch(whitelist_store, "all_user_ids", return_value=[self.uid])
        self.patch(payment_reminder, "list_items", return_value=[])
        self.patch(order_history, "datetime", new=Clock)
        randint_mock = self.patch(order_history.random, "randint", side_effect=lambda a, b: a + 1)
        self.patch(trip_guard, "refresh_plans")
        self.patch(trip_guard, "test_payment_recheck_due", return_value=False)
        self.patch(grab_runner, "has_active_or_imminent_route", return_value=False)
        self.patch(order_history, "_record_network_fail")
        keepalive = self.patch(order_history, "night_order_keepalive_one", return_value="ok")

        # 1. 抢票持锁期间触发后台刷新，标记 refresh_deferred=True
        with booking_session.booking(self.uid):
            self.assertEqual(order_history.auto_refresh_one(self.uid), "deferred")
        state = order_history._state_for(self.uid)
        state.cold_start_done = True
        self.assertTrue(state.refresh_deferred)

        # 2. 放锁后首次补查抛 RailwayResponseError：标记必须立即清零且记录告警
        self.worker.side_effect = login_service.RailwayResponseError("12306 仍有订单在排队，未完成订单暂无法核实")
        with self.assertLogs("train.orders", "WARNING") as capture:
            counts = order_history.auto_refresh_due()
        self.assertEqual(counts["unavailable"], 1)
        self.assertFalse(state.refresh_deferred)
        self.assertEqual(self.worker.call_count, 1)
        self.assertTrue(any("[ORDER_REFRESH_RESUMED]" in line and "恢复常规检查间隔" in line for line in capture.output))

        # 3. 紧接着下一分钟（未满 7 分钟间隔）调用 auto_refresh_due 直接跳过，不再每分钟狂查
        Clock.current = datetime(2026, 12, 7, 16, 22)
        order_history.auto_refresh_due()
        Clock.current = datetime(2026, 12, 7, 16, 27)
        order_history.auto_refresh_due()
        self.assertEqual(self.worker.call_count, 1)

        # 4. 凌晨 01:00–05:14 到达检查窗口时，因 refresh_deferred 已清零，正常进入夜间轻量查单保活（12～15 分钟）
        Clock.current = datetime(2026, 12, 8, 1, 30)
        night_counts = order_history.auto_refresh_due()
        self.assertEqual(night_counts["login_only"], 1)
        keepalive.assert_called_once_with(self.uid)
        self.assertEqual(randint_mock.call_args_list[0].args, (6, 9))
        self.assertEqual(randint_mock.call_args_list[1].args, (12, 15))
        self.assertEqual(self.worker.call_count, 1)

        # 5. 网络超时异常直接抛出 query_history 时同样清零 refresh_deferred
        with booking_session.booking(self.uid):
            self.query()
        self.assertTrue(state.refresh_deferred)
        self.worker.side_effect = requests.Timeout("simulated timeout")
        with self.assertLogs("train.orders", "WARNING"), self.assertRaises(requests.Timeout):
            order_history.query_history(self.uid, self.day, self.day)
        self.assertFalse(state.refresh_deferred)


class _MockQueueAdapter(requests.adapters.BaseAdapter):
    def __init__(self):
        self.queue = deque()
        self.requests = []

    def add(self, step, body, status=200, **headers):
        self.queue.append((step, body, status, headers))

    def send(self, request, **kwargs):
        path = urlsplit(request.url).path
        step = path.rsplit("/", 1)[-1]
        self.requests.append({
            "method": request.method,
            "path": path,
            "step": step,
            "referer": request.headers.get("Referer"),
            "body": request.body,
        })
        if not self.queue:
            raise AssertionError(f"收到预期之外的请求：{request.method} {path}")
        expected, body, status, headers = self.queue.popleft()
        if step != expected:
            raise AssertionError(f"期待 {expected}，实际 {step}")
        if isinstance(body, Exception):
            raise body
        resp = requests.Response()
        resp.url, resp.request, resp.status_code = request.url, request, status
        set_cookies = headers.get("Set-Cookie")
        for k, v in headers.items():
            if k != "Set-Cookie":
                resp.headers[k] = v
            elif isinstance(v, str):
                resp.headers[k] = v
        if isinstance(body, dict):
            resp.headers.setdefault("Content-Type", "application/json")
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            resp.headers.setdefault("Content-Type", "text/plain; charset=utf-8")
            body = body.encode("utf-8")
        resp._content, resp._content_consumed = body, True
        msg = Message()
        if set_cookies is not None:
            items = set_cookies if isinstance(set_cookies, (list, tuple)) else [set_cookies]
            for item in items:
                msg["Set-Cookie"] = item
        resp.raw = SimpleNamespace(_original_response=SimpleNamespace(msg=msg))
        requests.cookies.extract_cookies_to_jar(resp.cookies, request, resp.raw)
        return resp

    def close(self):
        pass


class FailedOrderCacheTwoGateTests(unittest.TestCase):
    BLOCK_REGEX = r"^12306 仍有订单在排队，未完成订单暂无法核实$"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.patch(config, "USERS_DIR", new=self.root / "users")
        self.patch(config, "RUNTIME_USERS_DIR", new=self.root / "runtime")
        self.uid = "cache-two-gate-user"
        self.day = date.today()
        self.target = (self.day + timedelta(days=5)).isoformat()
        self.route = {
            "name": "home-1",
            "mode": "holiday",
            "direction": "home",
            "from": "北京南",
            "to": "滨海",
            "trains": ["C2595"],
            "seats": ["二等座"],
            "passengers": ["张三"],
            "enabled": True,
        }
        order_history._user_states.pop(self.uid, None)
        self.addCleanup(order_history._user_states.pop, self.uid, None)
        self.addCleanup(login_service.forget_state, self.uid)
        self.cookie_path = self.root / "runtime" / self.uid / "session.cookies"
        self.cookie_path.parent.mkdir(parents=True, exist_ok=True)
        self.cookie_path.touch()
        self.session = requests.Session()
        self.addCleanup(self.session.close)
        self.session.trust_env = False
        self.rail = _MockQueueAdapter()
        self.session.mount("https://", self.rail)
        self.session.mount("http://", self.rail)
        self.session.cookies.set("JSESSIONID", "old-private", domain="kyfw.12306.cn", path="/otn")
        self.session.cookies.set("uamtk", "saved-private", domain="kyfw.12306.cn", path="/")
        self.client = login_service.SessionClient(
            SimpleNamespace(session_file=self.cookie_path, request_timeout_seconds=2),
            session=self.session,
        )
        self.client.save_cookies()
        self.patch(login_service, "_client", return_value=self.client)
        self.patch(login_service, "session_cookies_path", return_value=self.cookie_path)
        self.patch(login_service, "send_logout_notice")
        self.patch(notifier, "push", return_value={"allowed": True, "subscribed": True, "results": {}})
        self.patch(order_history, "_send_saved_candidate_notices")
        self.patch(order_history, "_process_pending_orders")

    def patch(self, owner, name, **kwargs):
        p = patch.object(owner, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def _realistic_failed_cache(self, **dto_overrides):
        dto = {
            "array_passser_name_page": ["张三"],
            "fromStationCode": "VNP",
            "fromStationName": "北京南",
            "message": {"code": "0", "message": "没有足够的票!"},
            "modifyTime": 1796964345000,
            "number": 1,
            "queueName": "Q_NORMAL",
            "queueOffset": 0,
            "requestId": "6991234567890123456",
            "requestTime": 1796964340000,
            "startTime": 1798173900000,
            "startTimeString": "2026-12-25 12:45",
            "stationTrainCode": "C2595",
            "status": 3,
            "ticketCount": 1,
            "tickets": [{
                "passengerName": "张三",
                "passengerIdNo": "110101199001011234",
                "mobile_no": "13800138000",
            }],
            "toStationCode": "FKP",
            "toStationName": "滨海",
            "tourFlag": "dc",
            "trainDate": "2026-12-25",
            "userId": "9988776655",
            "waitCount": 0,
            "waitTime": -2,
        }
        dto.update(dto_overrides)
        return {
            "status": True,
            "httpstatus": 200,
            "messages": [],
            "data": {"to_page": "cache", "orderCacheDTO": dto},
        }

    def _queue_page_ok(self, current_page="fail", **extra):
        data = {"current_page": current_page, "errorMsgInfo": "没有足够的票!"}
        data.update(extra)
        return {"status": True, "httpstatus": 200, "messages": [], "data": data}

    def _enqueue_full_refresh(self, pending_body, queue_body=None, *, chunks=2):
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        for _ in range(chunks):
            self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
        self.rail.add("queryMyOrderNoComplete", pending_body)
        if queue_body is not None:
            self.rail.add("initNoCompleteQueueApi", queue_body)
            if isinstance(queue_body, dict) and (queue_body.get("data") or {}).get("current_page") == "fail":
                self.rail.add("queryQueue", {"status": True, "data": {"flag": True, "status": 2}})
                self.rail.add("queryUnHonourHOrder", {"status": True, "data": {"list": []}})
                self.rail.add("queryProcessedHOrder", {"status": True, "data": {"list": []}})

    def _reset_rail(self):
        self.rail.queue.clear()
        self.rail.requests.clear()

    def test_ac1_confirmed_failed_order_cache_allows_empty_pending_and_variants(self):
        # 1. 2026-12-11 真实结构（夹带模拟隐私与无关字典键，确认 INFO 日志 0 泄露且不串入无关备注）
        self.rail.add("queryMyOrderNoComplete", self._realistic_failed_cache(
            message={
                "code": "0",
                "message": "没有足够的票! 张三 C2595 13800138000",
                "extra_pub": "排队中 E123456789",
            },
        ))
        self.rail.add("initNoCompleteQueueApi", self._queue_page_ok(
            current_page="fail",
            errorMsgInfo="没有足够的票! 张三 110101199001011234",
        ))
        with self.assertLogs("train.orders", "INFO") as capture:
            rows = order_history._fetch_pending(self.client)
        self.assertEqual(rows, [])
        self.assertFalse(self.rail.queue)
        self.assertEqual([r["path"] for r in self.rail.requests], [
            "/otn/queryOrder/queryMyOrderNoComplete",
            "/otn/queryOrder/initNoCompleteQueueApi",
        ])
        queue_req = self.rail.requests[1]
        self.assertEqual(queue_req["method"], "POST")
        self.assertEqual(queue_req["referer"], "https://kyfw.12306.cn/otn/view/train_order.html")
        self.assertIn(queue_req["body"], (None, b"", ""))
        self.assertEqual(len(capture.output), 1)
        log_line = capture.output[0]
        self.assertIn("status=3", log_line)
        self.assertIn("waitTime=-2", log_line)
        self.assertIn("current_page=fail", log_line)
        self.assertIn("没有足够的票", log_line)
        self.assertNotIn("排队中", log_line)
        for secret in (
            "张三", "110101199001011234", "13800138000", "C2595",
            "北京南", "滨海", "6991234567890123456", "9988776655", "E123456789",
        ):
            self.assertNotIn(secret, log_line)

        # 2. 其他合法等价变体：waitTime=-3、数字字符串、"0"、缺省/None waitCount、空列表、纯字符串/多键 message、无 errorMsgInfo、一致的嵌套缓存
        variants = [
            ("waitTime=-3", {"waitTime": -3}, {"current_page": "fail"}),
            ("string_numbers_neg2", {"status": " 3 ", "waitTime": " -2 ", "waitCount": " 0 "}, {"current_page": "fail"}),
            ("string_numbers_neg3", {"status": "3", "waitTime": "-3", "waitCount": None}, {"current_page": "fail"}),
            ("waitCount_absent", {"waitCount": "__DROP__"}, {"current_page": "fail"}),
            ("str_message", {"message": "没有足够的票!"}, {"current_page": "fail"}),
            ("msg_key", {"message": {"msg": "余票不足"}}, {"current_page": "fail"}),
            ("errMsg_key", {"message": {"errMsg": "出票失败"}}, {"current_page": "fail"}),
            ("errorMsg_key", {"message": {"errorMsg": "订单已取消"}}, {"current_page": "fail"}),
            ("blank_order_no_scalars", {"sequence_no": None, "order_no": "", "orderId": "   "}, {"current_page": "fail"}),
            ("consistent_nested_empty", {}, {"current_page": "fail", "orderCacheDTO": {}}),
            ("consistent_nested_failed", {}, {"current_page": "fail", "orderCacheDTO": {"status": 3, "waitTime": -2, "waitCount": 0}}),
        ]
        for label, overrides, queue_data in variants:
            with self.subTest(variant=label):
                self._reset_rail()
                payload = self._realistic_failed_cache()
                dto = payload["data"]["orderCacheDTO"]
                for k, v in overrides.items():
                    if v == "__DROP__":
                        dto.pop(k, None)
                    else:
                        dto[k] = v
                payload["data"]["orderDBList"] = []
                payload["data"]["orderCacheDTOList"] = []
                self.rail.add("queryMyOrderNoComplete", payload)
                self.rail.add("initNoCompleteQueueApi", {"status": True, "httpstatus": 200, "data": queue_data})
                with self.assertLogs("train.orders", "INFO"):
                    self.assertEqual(order_history._fetch_pending(self.client), [])
                self.assertEqual(len(self.rail.requests), 2)

    def test_ac1_auto_refresh_recovers_fail_streak_and_trip_guard_allows_candidate_and_grab(self):
        # 1. auto_refresh_one：清零 fail_streak，且 guard_complete=True
        state = order_history._state_for(self.uid)
        state.network_state.update(fail_streak=2, notified=False, last_reason="12306 仍有订单在排队")
        self._enqueue_full_refresh(
            self._realistic_failed_cache(),
            self._queue_page_ok("fail"),
            chunks=2,
        )
        with patch.object(trip_guard, "refresh_plans"):
            outcome = order_history.auto_refresh_one(self.uid)
        self.assertEqual(outcome, "ok")
        self.assertFalse(self.rail.queue)
        self.assertEqual(state.network_state["fail_streak"], 0)
        self.assertFalse(state.network_state["notified"])
        self.assertEqual(state.network_state["last_reason"], "")
        saved_cache = order_history._read_cache(self.uid)
        self.assertTrue(saved_cache["guard_complete"])
        self.assertFalse(saved_cache["partial"])

        # 2. trip_guard.check_route（走 query_history 路径）与 candidate_block_reason 均放行
        self._reset_rail()
        self._enqueue_full_refresh(self._realistic_failed_cache(), self._queue_page_ok("fail"), chunks=1)
        decision = trip_guard.check_route(self.uid, self.route, self.target)
        self.assertEqual(decision["state"], "allow")
        self.assertEqual(decision["code"], "clear")
        self.assertFalse(self.rail.queue)

        self._reset_rail()
        self._enqueue_full_refresh(self._realistic_failed_cache(), self._queue_page_ok("fail"), chunks=1)
        self.assertIsNone(order_history.candidate_block_reason(self.uid, self.route, self.target))
        self.assertFalse(self.rail.queue)

        # 3. trip_guard.check_route（复用 client 的 query_guard_orders 路径）同样放行
        self._reset_rail()
        self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
        self.rail.add("queryMyOrderNoComplete", self._realistic_failed_cache())
        self.rail.add("initNoCompleteQueueApi", self._queue_page_ok("fail"))
        self.rail.add("queryQueue", {"status": True, "data": {"flag": True, "status": 2}})
        self.rail.add("queryUnHonourHOrder", {"status": True, "data": {"list": []}})
        self.rail.add("queryProcessedHOrder", {"status": True, "data": {"list": []}})
        guard_decision = trip_guard.check_route(self.uid, self.route, self.target, client=self.client)
        self.assertEqual(guard_decision["state"], "allow")
        self.assertEqual(guard_decision["code"], "clear")
        self.assertFalse(self.rail.queue)

    def test_ac2_gate_a_fail_closed_matrix_makes_zero_queue_api_calls(self):
        cases = []
        # 3. orderCacheDTO 缺失、空 dict 或非 dict
        cases.append(("missing_cache_dto", {"to_page": "cache"}))
        for bad_dto in (None, {}, "bad", [], 123):
            cases.append((f"bad_cache_dto_{type(bad_dto).__name__}", {"to_page": "cache", "orderCacheDTO": bad_dto}))

        # 4. status 非 3（含 bool / float / 非法字符串）
        for bad_status in (0, 1, 2, 4, -3, None, True, False, 3.0, "3.0", "+3", "03", "abc", ""):
            p = self._realistic_failed_cache(status=bad_status)["data"]
            cases.append((f"bad_status_{bad_status!r}", p))

        # 5. waitTime 非 -2/-3（含 -1 出票成功、-100/-4 处理中、>=0 排队中、bool/float）
        for bad_wt in (-1, -100, -4, 0, 1, 180, None, False, True, -2.0, -3.0, "-2.0", "-0", "abc", ""):
            p = self._realistic_failed_cache(waitTime=bad_wt)["data"]
            cases.append((f"bad_waitTime_{bad_wt!r}", p))

        # 6. waitCount 非 0（含 >0、<0、bool/float/非法字符串/空串）
        for bad_wc in (1, 2000, -1, True, False, 0.0, "1", "-1", "-0", "0.0", "abc", "", [], {}):
            p = self._realistic_failed_cache(waitCount=bad_wc)["data"]
            cases.append((f"bad_waitCount_{bad_wc!r}", p))

        # 7. _ORDER_NO_KEYS 任意一个键含非空标量、敏感假值或容器（非空与空容器均 fail-closed）
        for key in order_query_diagnostics._ORDER_NO_KEYS:
            for val in ("E123456789", ["E123456789"], {"id": "E123456789"}, 0, False, True, [], {}):
                p = self._realistic_failed_cache(**{key: val})["data"]
                cases.append((f"dto_order_key_{key}_{val!r}", p))
        top_order = self._realistic_failed_cache()["data"]
        top_order["sequence_no"] = "E123456789"
        cases.append(("top_data_sequence_no", top_order))

        # 8. orderDBList / orderCacheDTOList 非空或畸形
        for list_key in ("orderDBList", "orderCacheDTOList"):
            for bad_list in ([{"sequence_no": "E123456789"}], [{}], "bad", [123], {}, False):
                p = self._realistic_failed_cache()["data"]
                p[list_key] = bad_list
                cases.append((f"{list_key}_{bad_list!r}", p))

        # 9. message 缺失、空串、空字典或无有效文本
        p_no_msg = self._realistic_failed_cache()["data"]
        p_no_msg["orderCacheDTO"].pop("message", None)
        cases.append(("message_missing", p_no_msg))
        for bad_msg in (
            None, "", "   \t", {}, {"code": "0"}, {"code": "0", "message": ""},
            {"message": "   "}, {"message": 123}, {"message": {"message": "出票失败"}},
            {"msg": None}, {"errMsg": False},
            {"errorMsg": ["x"]}, ["没有足够的票!"], 123, True,
        ):
            p = self._realistic_failed_cache(message=bad_msg)["data"]
            cases.append((f"bad_message_{bad_msg!r}", p))

        for name, data_obj in cases:
            with self.subTest(case=name):
                self._reset_rail()
                self.rail.add("queryMyOrderNoComplete", {"status": True, "httpstatus": 200, "data": data_obj})
                with self.assertRaisesRegex(login_service.RailwayResponseError, self.BLOCK_REGEX):
                    order_history._fetch_pending(self.client)
                self.assertEqual([r["path"] for r in self.rail.requests], [
                    "/otn/queryOrder/queryMyOrderNoComplete",
                ])

    def test_ac2_gate_b_fail_closed_matrix_blocks_all_non_fail_or_error_responses(self):
        queue_cases = [
            # 1. 真实排队（即使 orderCacheDTO 带 status=3, waitTime=-2）
            ("real_queue", self._queue_page_ok("queue"), 200),
            # 2. 缺 current_page 或未知/畸形值
            ("missing_current_page", {"status": True, "httpstatus": 200, "data": {}}, 200),
            ("current_page_db", self._queue_page_ok("db"), 200),
            ("current_page_upper", self._queue_page_ok("FAIL"), 200),
            ("current_page_space", self._queue_page_ok("fail "), 200),
            ("current_page_empty", self._queue_page_ok(""), 200),
            ("current_page_none", self._queue_page_ok(None), 200),
            ("current_page_bool", self._queue_page_ok(True), 200),
            # 3. 服务端错误 / 空 data / 非 dict / HTTP 异常 / 非 JSON / 网络异常
            ("status_false", {"status": False, "messages": ["系统繁忙"]}, 200),
            ("empty_data_omitted", {"status": True, "httpstatus": 200, "messages": []}, 200),
            ("data_not_dict", {"status": True, "httpstatus": 200, "data": []}, 200),
            ("http_500", b"Internal Server Error", 500),
            ("http_404", b"Not Found", 404),
            ("http_302_valid_fail_json", self._queue_page_ok("fail"), 302),
            ("http_304_valid_fail_json", self._queue_page_ok("fail"), 304),
            ("http_404_valid_fail_json", self._queue_page_ok("fail"), 404),
            ("http_500_valid_fail_json", self._queue_page_ok("fail"), 500),
            ("http_502_valid_fail_json", self._queue_page_ok("fail"), 502),
            ("non_json", b"<html>maintenance</html>", 200),
            ("timeout", requests.Timeout("queue timeout"), 200),
            ("conn_error", requests.ConnectionError("queue reset"), 200),
            ("os_error", OSError("network unreachable"), 200),
            # 4. 顶层含订单号、非空/畸形订单列表或嵌套缓存冲突/畸形
            ("queue_nested_cache_order_no", self._queue_page_ok("fail", orderCacheDTO={"sequence_no": "E123456789"}), 200),
            ("queue_nested_cache_non_dict", self._queue_page_ok("fail", orderCacheDTO="bad"), 200),
            ("queue_nested_cache_list", self._queue_page_ok("fail", orderCacheDTO=[]), 200),
            ("queue_nested_cache_active_status", self._queue_page_ok("fail", orderCacheDTO={"status": 1}), 200),
            ("queue_nested_cache_active_wait_time", self._queue_page_ok("fail", orderCacheDTO={"waitTime": 60}), 200),
            ("queue_nested_cache_success_wait_time", self._queue_page_ok("fail", orderCacheDTO={"waitTime": -1}), 200),
            ("queue_nested_cache_active_wait_count", self._queue_page_ok("fail", orderCacheDTO={"waitCount": 2}), 200),
            ("queue_orderDBList_nonempty", self._queue_page_ok("fail", orderDBList=[{"sequence_no": "E1"}]), 200),
            ("queue_orderDBList_bad", self._queue_page_ok("fail", orderDBList="bad"), 200),
            ("queue_orderDBList_bad_item", self._queue_page_ok("fail", orderDBList=[123]), 200),
            ("queue_orderCacheDTOList_nonempty", self._queue_page_ok("fail", orderCacheDTOList=[{}]), 200),
            ("queue_orderCacheDTOList_bad", self._queue_page_ok("fail", orderCacheDTOList="bad"), 200),
        ]
        for key in order_query_diagnostics._ORDER_NO_KEYS:
            for val in ("E123456789", ["E123456789"], {"id": "E123456789"}, 0, False, [], {}):
                queue_cases.append((f"queue_order_key_{key}_{val!r}", self._queue_page_ok("fail", **{key: val}), 200))

        for name, q_body, q_status in queue_cases:
            with self.subTest(case=name):
                self._reset_rail()
                self.rail.add("queryMyOrderNoComplete", self._realistic_failed_cache())
                self.rail.add("initNoCompleteQueueApi", q_body, status=q_status)
                with self.assertRaisesRegex(login_service.RailwayResponseError, self.BLOCK_REGEX):
                    order_history._fetch_pending(self.client)
                self.assertEqual([r["path"] for r in self.rail.requests], [
                    "/otn/queryOrder/queryMyOrderNoComplete",
                    "/otn/queryOrder/initNoCompleteQueueApi",
                ])

        # 5. 重定向到非官方来源、协议降级或非预期路径但返回 200 fail JSON → 必须全部 fail-closed 拦截
        off_origin_redirects = [
            ("evil_host", "https://evil.example/otn/queryOrder/initNoCompleteQueueApi", "initNoCompleteQueueApi"),
            ("http_downgrade", "http://kyfw.12306.cn/otn/queryOrder/initNoCompleteQueueApi", "initNoCompleteQueueApi"),
            ("wrong_path", "https://kyfw.12306.cn/otn/queryOrder/other", "other"),
        ]
        for label, target_url, final_step in off_origin_redirects:
            with self.subTest(redirect=label):
                self._reset_rail()
                self.rail.add("queryMyOrderNoComplete", self._realistic_failed_cache())
                self.rail.add("initNoCompleteQueueApi", b"", 302, Location=target_url)
                self.rail.add(final_step, self._queue_page_ok("fail"), 200)
                with self.assertRaisesRegex(login_service.RailwayResponseError, self.BLOCK_REGEX):
                    order_history._fetch_pending(self.client)
                self.assertFalse(self.rail.queue)

    def test_ac2_login_required_error_passes_through_never_swallowed(self):
        # 1. initNoCompleteQueueApi 返回 302 登录页且换票被拒 → 原样抛 LoginRequiredError
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
        self.rail.add("queryMyOrderNoComplete", self._realistic_failed_cache())
        self.rail.add("initNoCompleteQueueApi", b"", 302, Location="/otn/resources/login.html")
        self.rail.add("login.html", b"<html><input type='password'></html>", **{"Content-Type": "text/html"})
        self.rail.add("checkUser", {"status": True, "data": {"flag": False}})
        self.rail.add("uamtk", {"result_code": 3, "result_message": "用户未登录"})
        with self.assertLogs("train.orders", "WARNING"), self.assertRaises(login_service.LoginRequiredError):
            order_history.query_history(self.uid, self.day, self.day, force=True)
        self.assertFalse(self.rail.queue)
        self.assertIsNotNone(login_service.business_failed_state(self.uid))

        # 2. initNoCompleteQueueApi 返回 JSON 未登录提示且换票被拒 → 原样抛 LoginRequiredError
        login_service.forget_state(self.uid)
        self._reset_rail()
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
        self.rail.add("queryMyOrderNoComplete", self._realistic_failed_cache())
        self.rail.add("initNoCompleteQueueApi", {"status": False, "messages": ["用户未登录"]})
        self.rail.add("checkUser", {"status": True, "data": {"flag": False}})
        self.rail.add("uamtk", {"result_code": 3, "result_message": "用户未登录"})
        with self.assertLogs("train.orders", "WARNING"), self.assertRaises(login_service.LoginRequiredError):
            order_history.query_history(self.uid, self.day, self.day, force=True)
        self.assertFalse(self.rail.queue)

        # 3. 无账号场景（query_guard_orders user_id=None 与独立 _fetch_pending）遇 302 / 200 登录页 / JSON 未登录均须抛 LoginRequiredError
        guard_login_cases = [
            ("302_login_page", [
                ("initNoCompleteQueueApi", b"", 302, {"Location": "/otn/resources/login.html"}),
                ("login.html", b"<html><input type='password'></html>", 200, {"Content-Type": "text/html"}),
            ]),
            ("200_login_html", [
                ("initNoCompleteQueueApi", b"<html><input type='password'></html>", 200, {"Content-Type": "text/html"}),
            ]),
            ("200_json_unauth", [
                ("initNoCompleteQueueApi", {"status": False, "messages": ["用户未登录"]}, 200, {}),
            ]),
        ]
        for label, steps in guard_login_cases:
            with self.subTest(guard_no_uid=label):
                self._reset_rail()
                self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
                self.rail.add("queryMyOrderNoComplete", self._realistic_failed_cache())
                for step_name, body, status, hdrs in steps:
                    self.rail.add(step_name, body, status, **hdrs)
                self.rail.add("checkUser", {"status": True, "data": {"flag": False}})
                with self.assertLogs("train.orders", "WARNING") as capture, \
                        self.assertRaises(login_service.LoginRequiredError):
                    order_history.query_guard_orders(self.client, self.day, self.day)
                self.assertFalse(self.rail.queue)
                self.assertTrue(any("[ORDER_QUERY_FAILURE]" in line for line in capture.output))

            with self.subTest(standalone_fetch=label):
                self._reset_rail()
                self.rail.add("queryMyOrderNoComplete", self._realistic_failed_cache())
                for step_name, body, status, hdrs in steps:
                    self.rail.add(step_name, body, status, **hdrs)
                with self.assertRaises(login_service.LoginRequiredError):
                    order_history._fetch_pending(self.client)
                self.assertFalse(self.rail.queue)

        # 4. 直接在 _fetch_pending 内部抛出 LoginRequiredError → 绝不被吞成 RailwayResponseError
        self._reset_rail()
        self.rail.add("queryMyOrderNoComplete", self._realistic_failed_cache())
        self.rail.add("initNoCompleteQueueApi", login_service.LoginRequiredError("session expired"))
        with self.assertRaises(login_service.LoginRequiredError):
            order_history._fetch_pending(self.client)

        # 5. 有账号时首次 302 恢复后第二次仍跳登录页 → 保持 RailwayResponseError、uamtk 仅换票 1 次且不标业务失效
        login_service.forget_state(self.uid)
        self._reset_rail()
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
        self.rail.add("queryMyOrderNoComplete", self._realistic_failed_cache())
        self.rail.add("initNoCompleteQueueApi", b"", 302, Location="/otn/resources/login.html")
        self.rail.add("login.html", b"<html>login</html>", **{"Content-Type": "text/html"})
        self.rail.add("checkUser", {"status": True, "data": {"flag": False}})
        self.rail.add("uamtk", {"result_code": 0, "newapptk": "exchange-private"})
        self.rail.add("uamauthclient", {"result_code": 0}, **{"Set-Cookie": "tk=recovered-private; Path=/otn"})
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        self.rail.add("initNoCompleteQueueApi", b"", 302, Location="/otn/resources/login.html")
        self.rail.add("login.html", b"<html>login</html>", **{"Content-Type": "text/html"})
        self.rail.add("checkUser", {"status": True, "data": {"flag": False}})
        with self.assertLogs("train.orders", "WARNING"), \
                self.assertRaisesRegex(login_service.RailwayResponseError, self.BLOCK_REGEX):
            order_history.query_history(self.uid, self.day, self.day, force=True)
        self.assertFalse(self.rail.queue)
        self.assertEqual([r["step"] for r in self.rail.requests].count("uamtk"), 1)
        self.assertIsNone(login_service.business_failed_state(self.uid))

        # 6. initNoCompleteQueueApi 302 但本地 uamtk 可恢复 → 自动换票重试一次后正常放行
        login_service.forget_state(self.uid)
        self._reset_rail()
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
        self.rail.add("queryMyOrderNoComplete", self._realistic_failed_cache())
        self.rail.add("initNoCompleteQueueApi", b"", 302, Location="/otn/resources/login.html")
        self.rail.add("login.html", b"<html>login</html>", **{"Content-Type": "text/html"})
        self.rail.add("checkUser", {"status": True, "data": {"flag": False}})
        self.rail.add("uamtk", {"result_code": 0, "newapptk": "exchange-private"})
        self.rail.add("uamauthclient", {"result_code": 0}, **{"Set-Cookie": "tk=recovered-private; Path=/otn"})
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        self.rail.add("initNoCompleteQueueApi", self._queue_page_ok("fail"))
        self.rail.add("queryQueue", {"status": True, "data": {"flag": True, "status": 2}})
        self.rail.add("queryUnHonourHOrder", {"status": True, "data": {"list": []}})
        self.rail.add("queryProcessedHOrder", {"status": True, "data": {"list": []}})
        with self.assertLogs("train.orders", "WARNING"):
            recovered = order_history.query_history(self.uid, self.day, self.day, force=True)
        self.assertFalse(self.rail.queue)
        self.assertTrue(recovered["guard_complete"])
        self.assertEqual(recovered["tickets"], [])

    def test_ac2_trip_guard_strictly_blocks_when_queue_page_says_queue(self):
        # 1. query_history 路径：current_page="queue" 必须严格拦截 trip_guard 与 candidate_block_reason
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
        self.rail.add("queryMyOrderNoComplete", self._realistic_failed_cache())
        self.rail.add("initNoCompleteQueueApi", self._queue_page_ok("queue"))
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        with self.assertLogs("train.orders", "WARNING"):
            decision = trip_guard.check_route(self.uid, self.route, self.target)
        self.assertEqual(decision["state"], "hold")
        self.assertEqual(decision["code"], "check_failed")
        self.assertFalse(self.rail.queue)

        self._reset_rail()
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
        self.rail.add("queryMyOrderNoComplete", self._realistic_failed_cache())
        self.rail.add("initNoCompleteQueueApi", self._queue_page_ok("queue"))
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        with self.assertLogs("train.orders", "WARNING"):
            block_reason = order_history.candidate_block_reason(self.uid, self.route, self.target)
        self.assertTrue(block_reason)
        self.assertFalse(self.rail.queue)

        # 2. client=self.client（query_guard_orders 路径）同样严格拦截
        self._reset_rail()
        self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
        self.rail.add("queryMyOrderNoComplete", self._realistic_failed_cache())
        self.rail.add("initNoCompleteQueueApi", self._queue_page_ok("queue"))
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        with self.assertLogs("train.orders", "WARNING"):
            guard_decision = trip_guard.check_route(self.uid, self.route, self.target, client=self.client)
        self.assertEqual(guard_decision["state"], "hold")
        self.assertEqual(guard_decision["code"], "check_failed")
        self.assertFalse(self.rail.queue)


if __name__ == "__main__":
    unittest.main()
