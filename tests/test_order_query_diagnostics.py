"""通过真实的 requests 会话和模拟铁路回复验证查单失败后的即时检查。"""
from collections import deque
from contextlib import nullcontext
from datetime import date
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import login_service, order_history as orders, order_query_diagnostics


class RailwayReplies(requests.adapters.BaseAdapter):
    def __init__(self):
        self.queue = deque()
        self.calls = []
        self.paths = []

    def add(self, step, body, status=200, **headers):
        self.queue.append((step, body, status, headers))

    def send(self, request, **kwargs):
        path = urlsplit(request.url).path
        step = path.rsplit("/", 1)[-1]
        self.calls.append((step, request.headers.get("Cookie", "")))
        self.paths.append(path)
        expected, body, status, headers = self.queue.popleft()
        if step != expected:
            raise AssertionError(f"期待 {expected}，实际 {step}")
        if isinstance(body, Exception):
            raise body
        response = requests.Response()
        response.url, response.request, response.status_code = request.url, request, status
        set_cookies = headers.get("Set-Cookie")
        for k, v in headers.items():
            if k != "Set-Cookie":
                response.headers[k] = v
            elif isinstance(v, str):
                response.headers[k] = v
        if isinstance(body, dict):
            response.headers.setdefault("Content-Type", "application/json")
            body = json.dumps(body, ensure_ascii=False).encode()
        response._content, response._content_consumed = body, True
        message = Message()
        if set_cookies is not None:
            items = set_cookies if isinstance(set_cookies, (list, tuple)) else [set_cookies]
            for item in items:
                message["Set-Cookie"] = item
        response.raw = SimpleNamespace(_original_response=SimpleNamespace(msg=message))
        requests.cookies.extract_cookies_to_jar(response.cookies, request, response.raw)
        return response

    def close(self):
        pass


class OrderQueryDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "session.cookies"
        self.session = requests.Session()
        self.addCleanup(self.session.close)
        self.session.trust_env = False
        self.rail = RailwayReplies()
        self.session.mount("https://", self.rail)
        self.session.mount("http://", self.rail)
        self.session.cookies.set("JSESSIONID", "old-private", domain="kyfw.12306.cn", path="/otn")
        self.session.cookies.set("uamtk", "saved-private", domain="kyfw.12306.cn", path="/")
        self.client = login_service.SessionClient(
            SimpleNamespace(session_file=self.path, request_timeout_seconds=1), session=self.session)
        self.day = date.today()
        self.uid = "order-query-test"
        self.addCleanup(login_service.forget_state, self.uid)
        self.addCleanup(orders._user_states.pop, self.uid, None)
        self.patch(login_service, "_client", return_value=self.client)
        self.patch(login_service, "session_cookies_path", return_value=self.path)
        self.notice = self.patch(login_service, "send_logout_notice")
        self.patch(orders.booking_session, "order_queries", side_effect=lambda uid: nullcontext(True))
        self.patch(orders, "_read_cache", return_value={})
        self.patch(orders, "_write_cache")
        self.patch(orders.grab_history, "list_in_range", return_value=[])

    def patch(self, obj, name, **kwargs):
        p = patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def preflight(self):
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}},
                      **{"Set-Cookie": "tk=preflight-private; Path=/otn"})

    def diagnostic(self, capture):
        lines = [line.split("查单失败诊断 ", 1)[1] for line in capture.output if "[ORDER_QUERY_FAILURE]" in line]
        self.assertEqual(len(lines), 1)
        self.assertFalse(self.rail.queue)
        return json.loads(lines[0])

    def test_login_redirect_records_reply_and_probes_with_changed_cookie_before_unwinding(self):
        self.preflight()
        self.rail.add("queryMyOrder", b"", 302, Location="/otn/resources/login.html?tk=query-private",
                      **{"Set-Cookie": "JSESSIONID=order-private; Path=/otn"})
        self.rail.add("login.html", '<html><input type="password">私密姓名</html>'.encode(),
                      **{"Content-Type": "text/html; charset=utf-8"})
        self.rail.add("checkUser", {"status": True, "data": {"flag": False}},
                      **{"Set-Cookie": "JSESSIONID=probe-private; Path=/otn"})
        self.rail.add("uamtk", {"result_code": 1})
        with self.assertLogs("train.orders", "WARNING") as capture, self.assertRaises(login_service.LoginRequiredError):
            orders.query_history(self.uid, self.day, self.day, force=True, include_pending=False)
        detail = self.diagnostic(capture)
        self.assertEqual(detail["HTTP"], 200)
        self.assertEqual(detail["回复"], "登录网页")
        self.assertEqual(detail["跳转经过"], [{"HTTP": 302, "目标": "登录页"}])
        self.assertEqual(detail["跳转到登录页"], "是")
        self.assertEqual(detail["本次请求前累计凭证变化"], ["tk"])
        self.assertEqual(detail["本次请求凭证变化"], ["JSESSIONID"])
        self.assertEqual(detail["本次请求清除的登录凭证"], "无")
        self.assertEqual(detail["回复设置过的登录凭证"], ["JSESSIONID"])
        self.assertEqual(detail["即时登录复查"], "未登录")
        self.assertEqual(detail["复查凭证变化"], ["JSESSIONID"])
        self.assertEqual([s for s, _ in self.rail.calls], ["checkUser", "queryMyOrder", "login.html", "checkUser", "uamtk"])
        self.assertNotIn("/otn/queryOrder/init", self.rail.paths)
        self.assertIn("JSESSIONID=order-private", self.rail.calls[-2][1])
        self.assertIn("uamtk=saved-private", self.rail.calls[-1][1])
        self.assertEqual(self.session.cookies.get("JSESSIONID"), "old-private")
        self.notice.assert_called_once()
        self.assertIn("old-private", self.path.read_text())
        self.assertNotIn("order-private", self.path.read_text())
        self.assertNotIn("private", str(capture.output))
        self.assertNotIn("私密姓名", str(capture.output))

    def redirect_order_query(self):
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        self.rail.add("queryMyOrder", b"", 302, Location="/otn/login/init?ticket=private",
                      **{"Set-Cookie": "uamtk=anonymous-private; Path=/"})
        self.rail.add("init", b"<html>login</html>")
        self.rail.add("checkUser", {"status": True, "data": {"flag": False}})

    def accept_saved_login(self):
        self.rail.add("uamtk", {"result_code": 0, "newapptk": "exchange-private"})
        self.rail.add("uamauthclient", {"result_code": 0},
                      **{"Set-Cookie": "tk=recovered-private; Path=/otn"})
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})

    def query(self):
        return orders.query_history(self.uid, self.day, self.day, force=True, include_pending=False)

    def test_order_query_redirect_recovers_immediately_then_reads_real_orders(self):
        self.redirect_order_query()
        self.accept_saved_login()
        self.rail.add("queryMyOrder", {"status": True, "data": {"orders": []}})
        with self.assertLogs("train.orders", "WARNING") as capture:
            result = self.query()
        detail = self.diagnostic(capture)
        self.assertEqual(detail["跳转到登录页"], "是")
        self.assertEqual(detail["本次请求凭证变化"], ["uamtk"])
        self.assertEqual(detail["即时登录复查"], "未登录")
        self.assertEqual([s for s, _ in self.rail.calls], ["checkUser", "queryMyOrder", "init", "checkUser", "uamtk",
                                                          "uamauthclient", "checkUser", "queryMyOrder"])
        self.assertNotIn("/otn/queryOrder/init", self.rail.paths)
        self.assertIn("uamtk=saved-private", self.rail.calls[4][1])
        self.assertIn("tk=recovered-private", self.rail.calls[-1][1])
        self.assertFalse(result["from_cache"])
        self.assertFalse(result["partial"])
        self.assertNotIn("anonymous-private", self.path.read_text())
        self.assertNotIn("private", str(capture.output))
        self.notice.assert_not_called()

    def test_second_redirect_after_recovery_stops_without_another_exchange(self):
        self.redirect_order_query()
        self.accept_saved_login()
        self.rail.add("queryMyOrder", b"", 302, Location="/otn/login/init")
        self.rail.add("init", b"<html>login</html>")
        self.rail.add("checkUser", {"status": True, "data": {"flag": False}})
        with self.assertRaises(login_service.RailwayResponseError):
            self.query()
        self.assertFalse(self.rail.queue)
        self.assertEqual([s for s, _ in self.rail.calls].count("uamtk"), 1)
        self.assertNotIn("/otn/queryOrder/init", self.rail.paths)
        self.assertIsNone(login_service.business_failed_state(self.uid))
        self.notice.assert_not_called()

    def test_preflight_recovery_counts_towards_the_same_order_read(self):
        self.client.save_cookies()
        for _ in range(2):
            self.rail.add("checkUser", {"status": True, "data": {"flag": False}})
        self.accept_saved_login()
        self.rail.add("queryMyOrder", b"", 302, Location="/otn/resources/login.html")
        self.rail.add("login.html", b"<html>login</html>")
        self.rail.add("checkUser", {"status": True, "data": {"flag": False}})
        with self.assertRaises(login_service.RailwayResponseError):
            self.query()
        self.assertFalse(self.rail.queue)
        self.assertEqual([s for s, _ in self.rail.calls].count("uamtk"), 1)
        self.assertNotIn("/otn/queryOrder/init", self.rail.paths)
        self.notice.assert_not_called()

    def test_explicit_login_message_retries_only_that_order_query(self):
        self.preflight()
        self.rail.add("queryMyOrder", {"status": False, "messages": ["用户未登录"]})
        self.rail.add("checkUser", {"status": True, "data": {"flag": False}})
        self.accept_saved_login()
        self.rail.add("queryMyOrder", {"status": True, "data": {}})
        self.assertFalse(self.query()["from_cache"])
        self.assertFalse(self.rail.queue)
        calls = [s for s, _ in self.rail.calls]
        self.assertEqual(calls.count("init"), 0)
        self.assertEqual(calls.count("queryMyOrder"), 2)
        self.assertNotIn("/otn/queryOrder/init", self.rail.paths)
        self.notice.assert_not_called()

    def test_late_candidate_refusal_preserves_ordinary_result_and_login_warning(self):
        self.preflight()
        for step in ("queryMyOrder", "queryMyOrderNoComplete"):
            self.rail.add(step, {"status": True, "data": {}})
        self.rail.add("queryQueue", b"", 302, Location="/otn/resources/login.html")
        self.rail.add("login.html", b"<html>login</html>")
        self.rail.add("checkUser", {"status": True, "data": {"flag": False}})
        self.rail.add("uamtk", {"result_code": 3, "result_message": "用户未登录"})
        result = orders.query_history(self.uid, self.day, self.day, force=True)
        self.assertFalse(self.rail.queue)
        self.assertTrue(result["partial"])
        self.assertFalse(result["guard_complete"])
        self.assertIn("扫码", result["warnings"][0])
        self.assertIsNotNone(login_service.business_failed_state(self.uid))
        self.notice.assert_called_once()

    def test_temporary_error_restoring_after_redirect_leaves_saved_login_untouched(self):
        self.redirect_order_query()
        self.rail.add("uamtk", requests.Timeout("private"))
        with self.assertRaises(requests.Timeout):
            self.query()
        self.assertFalse(self.rail.queue)
        self.assertIn("saved-private", self.path.read_text())
        self.assertNotIn("anonymous-private", self.path.read_text())
        self.assertIsNone(login_service.business_failed_state(self.uid))
        self.notice.assert_not_called()

    def test_maintenance_during_exchange_is_unknown_and_can_retry_next_time(self):
        self.redirect_order_query()
        self.rail.add("uamtk", {"result_code": 1, "result_message": "系统维护，请稍后再试"})
        with self.assertRaises(login_service.RailwayResponseError):
            self.query()
        self.assertIsNone(login_service.business_failed_state(self.uid))
        self.redirect_order_query()
        self.accept_saved_login()
        self.rail.add("queryMyOrder", {"status": True, "data": {}})
        self.assertFalse(self.query()["from_cache"])
        self.assertFalse(self.rail.queue)
        self.notice.assert_not_called()

    def test_after_refusal_a_positive_login_check_does_not_restart_recovery(self):
        login_service.mark_business_ok(self.uid)
        self.redirect_order_query()
        self.rail.add("uamtk", {"result_code": 3, "result_message": "用户未登录"})
        with self.assertRaises(login_service.LoginRequiredError):
            self.query()
        self.assertIsNotNone(login_service.business_failed_state(self.uid))
        self.assertIsNone(login_service._state_for(self.uid)["last_session_verified_at"])
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        self.assertEqual(login_service.check_session_live(self.uid), (False, "verification"))
        self.assertIsNotNone(login_service.business_failed_state(self.uid))
        self.assertIsNone(login_service._state_for(self.uid)["last_session_verified_at"])
        self.redirect_order_query()
        with self.assertRaises(login_service.LoginRequiredError):
            self.query()
        self.assertFalse(self.rail.queue)
        self.assertEqual([s for s, _ in self.rail.calls].count("uamtk"), 1)

    def test_night_checks_alternate_and_incomplete_account_reply_is_unknown(self):
        self.client.save_cookies()
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        self.rail.add("conf", {"status": True, "data": {"is_login": "Y"}})
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        self.rail.add("conf", {"status": True, "data": {}},
                      **{"Set-Cookie": "tk=ambiguous-private; Path=/otn"})
        for expected in ("ok", "ok", "ok", "unavailable"):
            self.assertEqual(orders.keepalive_only_one(self.uid), expected)
        self.assertEqual([s for s, _ in self.rail.calls], ["checkUser", "conf"] * 2)
        self.assertNotIn("ambiguous-private", self.path.read_text())
        self.assertIsNone(login_service.business_failed_state(self.uid))
        orders._write_cache.assert_not_called()
        self.notice.assert_not_called()

    def test_signed_out_account_check_recovers_with_original_login_and_rechecks_account(self):
        self.client.save_cookies()
        for _ in range(2):
            self.rail.add("conf", {"status": True, "data": {"is_login": "N"}},
                          **{"Set-Cookie": "uamtk=anonymous-private; Path=/"})
        self.rail.add("uamtk", {"result_code": 0, "newapptk": "exchange-private"})
        self.rail.add("uamauthclient", {"result_code": 0})
        self.rail.add("conf", {"status": True, "data": {"is_login": "Y"}})
        self.assertEqual(login_service.check_session_live(self.uid, account_status=True), (True, None))
        self.assertFalse(self.rail.queue)
        self.assertIn("uamtk=saved-private", self.rail.calls[2][1])
        self.assertNotIn("anonymous-private", self.path.read_text())
        self.notice.assert_not_called()

    def test_reply_types_and_safe_railway_message(self):
        examples = [
            (200, b"", "text/plain", "空正文", []),
            (503, b"Bad Gateway token=abcdef", "text/plain", "非 JSON 正文", ["Bad Gateway"]),
            (200, b'{"incomplete":', "application/json", "无效的 JSON", []),
            (200, {"status": False, "messages": ["系统繁忙，请稍后再试 张某 13812345678 tk=abcdef"]},
             "application/json", "JSON", ["系统繁忙", "请稍后再试"]),
            (200, {"status": False, "data": {"msg": "订单服务升级中，请稍后查询"}},
             "application/json", "JSON", ["订单服务升级中，请稍后查询"]),
            (200, b"<html><script>location.href='/otn/login/init'</script></html>", "text/html", "网页", []),
        ]
        for status, body, mime, kind, notices in examples:
            with self.subTest(kind=kind):
                self.rail.add("queryMyOrder", body, status, **{"Content-Type": mime})
                self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
                with self.assertLogs("train.orders", "WARNING") as capture, self.assertRaises(
                        (login_service.RailwayResponseError, requests.HTTPError)):
                    orders.query_guard_orders(self.client, self.day, self.day)
                detail = self.diagnostic(capture)
                self.assertEqual((detail["HTTP"], detail["回复"]), (status, kind))
                self.assertEqual(detail.get("铁路提示摘录", []), notices)
                self.assertEqual(detail["跳转到登录页"], "否")
                self.assertEqual(detail["本次请求凭证变化"], "无")
                self.assertEqual(detail["即时登录复查"], "在线")
                if kind == "网页":
                    self.assertTrue(detail["网页要求跳转登录"])
                for private in ("张某", "13812345678", "abcdef"):
                    self.assertNotIn(private, str(detail))

    def test_timeout_after_a_successful_page_does_not_reuse_that_response(self):
        self.rail.add("queryMyOrder", {"status": True, "data": {"orders": [{}] * orders._MAX_PAGE_SIZE}})
        self.rail.add("queryMyOrder", requests.Timeout("private-order-timeout"))
        self.rail.add("checkUser", requests.ConnectionError("private-probe-timeout"))
        with self.assertLogs("train.orders", "WARNING") as capture, self.assertRaises(requests.Timeout):
            orders.query_guard_orders(self.client, self.day, self.day)
        detail = self.diagnostic(capture)
        self.assertNotIn("HTTP", detail)
        self.assertEqual(detail["跳转到登录页"], "未知")
        self.assertEqual(detail["即时登录复查"], "无法确认（ConnectionError）")
        self.assertNotIn("private", str(detail))

    def test_candidate_failure_is_checked_once_and_preserves_the_last_verified_file(self):
        self.preflight()
        for step in ("queryMyOrder", "queryMyOrderNoComplete"):
            self.rail.add(step, {"status": True, "data": {}})
        self.rail.add("queryQueue", {"status": False}, **{"Set-Cookie": "JSESSIONID=rejected-private; Path=/otn"})
        self.rail.add("checkUser", {"status": True, "data": {"flag": False}})
        with self.assertLogs("train.orders", "WARNING") as capture:
            result = orders.query_history(self.uid, self.day, self.day, force=True)
        self.assertTrue(result["partial"])
        self.assertEqual(self.diagnostic(capture)["即时登录复查"], "未登录")
        self.assertIn("old-private", self.path.read_text())
        self.assertNotIn("rejected-private", self.path.read_text())

    def test_success_adds_no_login_request(self):
        self.preflight()
        self.rail.add("queryMyOrder", {"status": True, "data": {}})
        with self.assertNoLogs("train.orders", "WARNING"):
            orders.query_history(self.uid, self.day, self.day, force=True, include_pending=False)
        self.assertEqual([s for s, _ in self.rail.calls], ["checkUser", "queryMyOrder"])
        self.assertNotIn("/otn/queryOrder/init", self.rail.paths)

    def test_open_order_page_redirect_does_not_recover_or_interrupt(self):
        self.rail.add("init", b"", 302, Location="/otn/login/init?ticket=private")
        self.rail.add("init", b"<html>login</html>")
        self.rail.add("init", b"", 302, Location="/otn/resources/login.html")
        self.rail.add("queryMyOrder", {"status": True, "data": {"orders": []}})
        with self.assertNoLogs("train.orders", "WARNING"):
            with order_query_diagnostics.observe(self.client, self.uid):
                reply = order_query_diagnostics.open_order_page(
                    self.client, "https://kyfw.12306.cn/otn/queryOrder/init", timeout=1,
                )
                self.assertEqual(reply.status_code, 200)
                raw_redirect = order_query_diagnostics.open_order_page(
                    self.client, "https://kyfw.12306.cn/otn/queryOrder/init", timeout=1, allow_redirects=False,
                )
                self.assertEqual(raw_redirect.status_code, 302)
                order_reply = order_query_diagnostics.post(
                    self.client, "https://kyfw.12306.cn/otn/queryOrder/queryMyOrder", timeout=1,
                )
                self.assertEqual(order_reply.json()["status"], True)
        self.assertFalse(self.rail.queue)
        self.assertEqual([s for s, _ in self.rail.calls].count("uamtk"), 0)
        self.assertIsNone(login_service.business_failed_state(self.uid))
        self.notice.assert_not_called()

    def test_cleared_cookie_is_recorded_as_sanitized_name_in_failure_log(self):
        self.assertEqual(order_query_diagnostics._cleared_cookies(None, {}), "未知")
        self.assertEqual(order_query_diagnostics._cleared_cookies({}, {}), "无")
        self.assertEqual(
            order_query_diagnostics._cleared_cookies(
                {("kyfw.12306.cn", "/otn", "tk"): "val"},
                {("kyfw.12306.cn", "/otn", "tk"): ""},
            ),
            ["tk"],
        )
        self.session.cookies.set("tk", "tk-secret-private", domain="kyfw.12306.cn", path="/otn")
        self.rail.add(
            "queryMyOrder",
            {"status": False, "messages": ["系统繁忙 张三 tk-secret-private"]},
            **{"Set-Cookie": [
                "tk=; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/otn",
                "JSESSIONID=new-anon-private; Path=/otn",
            ]},
        )
        self.rail.add("checkUser", {"status": True, "data": {"flag": False}})
        with self.assertLogs("train.orders", "WARNING") as capture, self.assertRaises(login_service.RailwayResponseError):
            orders.query_guard_orders(self.client, self.day, self.day)
        detail = self.diagnostic(capture)
        self.assertEqual(detail["本次请求清除的登录凭证"], ["tk"])
        self.assertEqual(detail["本次请求凭证变化"], ["JSESSIONID", "tk"])
        self.assertEqual(detail["即时登录复查"], "未登录")
        raw_log = str(capture.output)
        for secret in ("tk-secret-private", "new-anon-private", "old-private", "saved-private", "张三"):
            self.assertNotIn(secret, raw_log)

    def test_pending_order_cache_dto_is_sanitized_in_failure_log_and_still_blocked(self):
        self.preflight()
        self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
        self.rail.add(
            "queryMyOrderNoComplete",
            {
                "status": True,
                "httpstatus": 200,
                "data": {
                    "to_page": "cache",
                    "orderDBList": [],
                    "orderCacheDTOList": [{"passengerName": "李四"}],
                    "orderCacheDTO": {
                        "requestId": "6991234567890123456",
                        "userId": "9988776655",
                        "status": 4,
                        "waitTime": -2,
                        "waitCount": 0,
                        "queueOffset": 15,
                        "ticketCount": 1,
                        "sequence_no": "E123456789",
                        "stationTrainCode": "C2206",
                        "fromStationName": "天津",
                        "toStationName": "北京南",
                        "array_passser_name_page": ["王五"],
                        "tickets": [{
                            "passengerName": "王五",
                            "passengerIdNo": "110101199001011234",
                            "mobile_no": "13800138000",
                            "seatName": "05车02F号",
                        }],
                        "message": {
                            "code": "0",
                            "message": "没有足够的票! 王五 13800138000 C2206 E123456789",
                        },
                    },
                },
            },
        )
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        with self.assertLogs("train.orders", "WARNING") as capture, \
                self.assertRaisesRegex(login_service.RailwayResponseError, "仍有订单在排队"):
            orders.query_history(self.uid, self.day, self.day, force=True)
        detail = self.diagnostic(capture)
        self.assertEqual(detail["订单返回页型"], "cache")
        self.assertEqual(detail["未完成订单条数"], 0)
        self.assertEqual(detail["缓存订单列表条数"], 1)
        summary = detail["排队缓存摘要"]
        self.assertEqual(summary["状态码"], 4)
        self.assertEqual(summary["排队错误码"], "0")
        self.assertEqual(summary["排队提示摘录"], ["没有足够的票"])
        self.assertIs(summary["含订单号"], True)
        self.assertEqual(summary["排队计数"], {"waitTime": -2, "waitCount": 0, "queueOffset": 15, "ticketCount": 1})
        self.assertEqual(summary["字段名列表"], sorted(summary["字段名列表"]))
        self.assertIn("waitTime", summary["字段名列表"])
        self.assertIn("status", summary["字段名列表"])
        self.assertNotIn("/otn/queryOrder/initNoCompleteQueueApi", self.rail.paths)
        raw_log = str(capture.output)
        for secret in (
            "王五", "李四", "110101199001011234", "13800138000", "C2206",
            "天津", "北京南", "05车02F号", "E123456789", "6991234567890123456",
            "9988776655", "old-private", "saved-private", "preflight-private",
        ):
            self.assertNotIn(secret, raw_log)

    def test_init_no_complete_queue_api_failure_diagnostic_sanitizes_pii_and_records_summary(self):
        self.preflight()
        self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
        self.rail.add(
            "queryMyOrderNoComplete",
            {
                "status": True,
                "httpstatus": 200,
                "data": {
                    "to_page": "cache",
                    "orderCacheDTO": {
                        "requestId": "6991234567890123456",
                        "userId": "9988776655",
                        "status": 3,
                        "waitTime": -2,
                        "waitCount": 0,
                        "ticketCount": 1,
                        "stationTrainCode": "C2595",
                        "fromStationName": "北京南",
                        "toStationName": "滨海",
                        "array_passser_name_page": ["张三"],
                        "tickets": [{
                            "passengerName": "张三",
                            "passengerIdNo": "110101199001011234",
                            "mobile_no": "13800138000",
                        }],
                        "message": {
                            "code": "0",
                            "message": "没有足够的票! 张三 C2595 13800138000",
                        },
                    },
                },
            },
        )
        self.rail.add(
            "initNoCompleteQueueApi",
            {
                "status": True,
                "httpstatus": 200,
                "data": {
                    "current_page": "queue",
                    "errorMsgInfo": "排队中! 张三 110101199001011234 C2595 北京南 滨海 13800138000 E123456789",
                    "sequence_no": "E123456789",
                },
            },
        )
        self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
        with self.assertLogs("train.orders", "WARNING") as capture, \
                self.assertRaisesRegex(login_service.RailwayResponseError, "^12306 仍有订单在排队，未完成订单暂无法核实$"):
            orders.query_history(self.uid, self.day, self.day, force=True)
        detail = self.diagnostic(capture)
        self.assertEqual(detail["最近的查单接口"], "/otn/queryOrder/initNoCompleteQueueApi")
        self.assertEqual(detail["排队页状态"], "queue")
        self.assertEqual(detail["排队页提示摘录"], ["排队中"])
        self.assertIs(detail["排队页含订单号"], True)
        raw_log = str(capture.output)
        for secret in (
            "张三", "110101199001011234", "13800138000", "C2595", "北京南", "滨海",
            "E123456789", "6991234567890123456", "9988776655",
            "old-private", "saved-private", "preflight-private",
        ):
            self.assertNotIn(secret, raw_log)

    def test_confirmed_failed_order_cache_info_log_has_zero_pii(self):
        self.preflight()
        self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
        self.rail.add(
            "queryMyOrderNoComplete",
            {
                "status": True,
                "httpstatus": 200,
                "data": {
                    "to_page": "cache",
                    "orderCacheDTO": {
                        "requestId": "6991234567890123456",
                        "userId": "9988776655",
                        "status": 3,
                        "waitTime": -2,
                        "waitCount": 0,
                        "ticketCount": 1,
                        "stationTrainCode": "C2595",
                        "fromStationName": "北京南",
                        "toStationName": "滨海",
                        "array_passser_name_page": ["张三"],
                        "tickets": [{
                            "passengerName": "张三",
                            "passengerIdNo": "110101199001011234",
                            "mobile_no": "13800138000",
                        }],
                        "message": {
                            "code": "0",
                            "message": "没有足够的票! 张三 110101199001011234 C2595 北京南 滨海 13800138000",
                        },
                    },
                },
            },
        )
        self.rail.add(
            "initNoCompleteQueueApi",
            {
                "status": True,
                "httpstatus": 200,
                "data": {
                    "current_page": "fail",
                    "errorMsgInfo": "没有足够的票! 张三 C2595 E123456789",
                },
            },
        )
        self.rail.add("queryQueue", {"status": True, "data": {"flag": True, "status": 2}})
        self.rail.add("queryUnHonourHOrder", {"status": True, "data": {"list": []}})
        self.rail.add("queryProcessedHOrder", {"status": True, "data": {"list": []}})
        with self.assertLogs("train.orders", "INFO") as capture:
            result = orders.query_history(self.uid, self.day, self.day, force=True)
        self.assertFalse(self.rail.queue)
        self.assertEqual(result["tickets"], [])
        self.assertFalse(result["partial"])
        self.assertTrue(result["guard_complete"])
        self.assertFalse(any("[ORDER_QUERY_FAILURE]" in line for line in capture.output))
        info_lines = [line for line in capture.output if "current_page=fail" in line]
        self.assertEqual(len(info_lines), 1)
        self.assertIn("status=3", info_lines[0])
        self.assertIn("waitTime=-2", info_lines[0])
        self.assertIn("没有足够的票", info_lines[0])
        raw_log = "\n".join(capture.output)
        for secret in (
            "张三", "110101199001011234", "13800138000", "C2595", "北京南", "滨海",
            "E123456789", "6991234567890123456", "9988776655",
            "old-private", "saved-private", "preflight-private",
        ):
            self.assertNotIn(secret, raw_log)

    def test_order_cache_summary_handles_queue_page_and_shared_order_no_helper(self):
        self.assertFalse(order_query_diagnostics.has_order_number("not-a-dict"))
        self.assertFalse(order_query_diagnostics.has_order_number({}))
        self.assertFalse(order_query_diagnostics.has_order_number({"sequence_no": None, "orderNo": "", "orderId": "   "}))
        for unsafe_val in ("E123456789", "0", 0, 123, True, False, ["E123456789"], {"id": "E123456789"}, [], {}):
            with self.subTest(unsafe_val=unsafe_val):
                self.assertTrue(order_query_diagnostics.has_order_number({"sequence_no": unsafe_val}))

        out_queue = order_query_diagnostics._order_cache_summary({
            "current_page": "queue",
            "errorMsgInfo": "出票失败，乘客张三，车次C2595，单号E123456789",
            "orderNo": ["E123456789"],
        })
        self.assertEqual(out_queue["排队页状态"], "queue")
        self.assertEqual(out_queue["排队页提示摘录"], ["出票失败"])
        self.assertIs(out_queue["排队页含订单号"], True)
        dumped = json.dumps(out_queue, ensure_ascii=False)
        for secret in ("张三", "C2595", "E123456789"):
            self.assertNotIn(secret, dumped)

        for public_page in ("fail", "queue", "db", "cache"):
            with self.subTest(public_page=public_page):
                self.assertEqual(
                    order_query_diagnostics._order_cache_summary({"current_page": public_page})["排队页状态"],
                    public_page,
                )
                self.assertEqual(
                    order_query_diagnostics._order_cache_summary({"to_page": public_page})["订单返回页型"],
                    public_page,
                )

        for unsafe_page in (
            "张三/E123456789", "E123456789", "13800138000", "11010119900101123X",
            "C2595", "sample_user", "unknown_status", 123, "",
        ):
            with self.subTest(unsafe_page=unsafe_page):
                out_cp = order_query_diagnostics._order_cache_summary({"current_page": unsafe_page})
                self.assertEqual(out_cp["排队页状态"], "其他")
                self.assertIs(out_cp["排队页含订单号"], False)
                out_tp = order_query_diagnostics._order_cache_summary({"to_page": unsafe_page})
                self.assertEqual(out_tp["订单返回页型"], "其他")
                dumped = json.dumps([out_cp, out_tp], ensure_ascii=False)
                for secret in ("E123456789", "13800138000", "11010119900101123X", "C2595", "sample_user", "unknown_status"):
                    self.assertNotIn(secret, dumped)

    def test_queue_and_to_page_non_public_tokens_never_leak_into_failure_logs(self):
        for unsafe_page in ("C2595", "sample_user", "E123456789", "13800138000"):
            with self.subTest(current_page=unsafe_page):
                self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
                self.rail.add("queryMyOrderNoComplete", {
                    "status": True,
                    "httpstatus": 200,
                    "data": {
                        "to_page": "cache",
                        "orderCacheDTO": {"status": 3, "waitTime": -2, "waitCount": 0, "message": "出票失败"},
                    },
                })
                self.rail.add("initNoCompleteQueueApi", {
                    "status": True,
                    "httpstatus": 200,
                    "data": {"current_page": unsafe_page, "errorMsgInfo": f"出票失败 {unsafe_page}"},
                })
                self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
                with self.assertLogs("train.orders", "WARNING") as capture, \
                        self.assertRaises(login_service.RailwayResponseError):
                    orders.query_guard_orders(self.client, self.day, self.day)
                detail = self.diagnostic(capture)
                self.assertEqual(detail["排队页状态"], "其他")
                self.assertNotIn(unsafe_page, str(capture.output))

            with self.subTest(to_page=unsafe_page):
                self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
                self.rail.add("queryMyOrderNoComplete", {
                    "status": True,
                    "httpstatus": 200,
                    "data": {
                        "to_page": unsafe_page,
                        "orderCacheDTO": {"status": 4, "waitTime": 30, "message": "排队中"},
                    },
                })
                self.rail.add("checkUser", {"status": True, "data": {"flag": True}})
                with self.assertLogs("train.orders", "WARNING") as capture, \
                        self.assertRaises(login_service.RailwayResponseError):
                    orders.query_guard_orders(self.client, self.day, self.day)
                detail = self.diagnostic(capture)
                self.assertEqual(detail["订单返回页型"], "其他")
                self.assertNotIn(unsafe_page, str(capture.output))

    def test_guard_query_queue_login_redirect_logs_diagnostic_and_raises_login_required(self):
        self.rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": []}})
        self.rail.add("queryMyOrderNoComplete", {
            "status": True,
            "httpstatus": 200,
            "data": {
                "to_page": "cache",
                "orderCacheDTO": {"status": 3, "waitTime": -2, "waitCount": 0, "message": "没有足够的票!"},
            },
        })
        self.rail.add("initNoCompleteQueueApi", b"", 302, Location="/otn/resources/login.html")
        self.rail.add("login.html", b"<html><input type='password'></html>", **{"Content-Type": "text/html"})
        self.rail.add("checkUser", {"status": True, "data": {"flag": False}})
        with self.assertLogs("train.orders", "WARNING") as capture, \
                self.assertRaises(login_service.LoginRequiredError):
            orders.query_guard_orders(self.client, self.day, self.day)
        detail = self.diagnostic(capture)
        self.assertEqual(detail["最近的查单接口"], "/otn/queryOrder/initNoCompleteQueueApi")
        self.assertEqual(detail["跳转到登录页"], "是")
        self.assertEqual(detail["即时登录复查"], "未登录")

    def test_order_cache_summary_strict_whitelist_rejects_unsafe_values(self):
        many_keys = {f"field_{i:02d}": "secret" for i in range(35)}
        data = {
            "to_page": "张三/E123456789",
            "orderDBList": "not-a-list",
            "orderCacheDTO": {
                **many_keys,
                "中文隐私键": "张三",
                "a" * 40: "超长键",
                "status": "13800138000",
                "waitTime": True,
                "waitCount": "13800138000",
                "queueOffset": "-5",
                "sequence_no": "",
                "message": {"code": "E123456789", "message": "出票失败，乘客张三，单号E123456789"},
            },
        }
        out = order_query_diagnostics._order_cache_summary(data)
        self.assertEqual(out["订单返回页型"], "其他")
        self.assertNotIn("未完成订单条数", out)
        summary = out["排队缓存摘要"]
        self.assertEqual(len(summary["字段名列表"]), 30)
        self.assertNotIn("中文隐私键", summary["字段名列表"])
        self.assertNotIn("状态码", summary)
        self.assertNotIn("排队错误码", summary)
        self.assertEqual(summary["排队提示摘录"], ["出票失败"])
        self.assertIs(summary["含订单号"], False)
        self.assertEqual(summary["排队计数"], {"queueOffset": -5})
        dumped = json.dumps(out, ensure_ascii=False)
        for secret in ("张三", "E123456789", "13800138000", "secret", "超长键"):
            self.assertNotIn(secret, dumped)
