"""模拟 HTTP 回复验证诊断完整性和私密信息隐藏，不访问真实网络。"""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import order_diagnostics


class OfflineAdapter(requests.adapters.BaseAdapter):
    def __init__(self):
        self.calls = []
        self.replies = {}

    def send(self, request, **kwargs):
        step = urlsplit(request.url).path.rsplit("/", 1)[-1]
        self.calls.append(step)
        payload = self.replies.get(step, {"status": True, "data": {"submitStatus": True}})
        if isinstance(payload, Exception):
            raise payload
        response = requests.Response()
        response.status_code = 200
        response.url = request.url
        response.request = request
        response.encoding = "utf-8"
        response.headers["Content-Type"] = "application/json"
        response._content = (payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)).encode()
        return response

    def close(self):
        pass


class OrderDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.session = requests.Session()
        self.addCleanup(self.session.close)
        self.adapter = OfflineAdapter()
        self.session.mount("https://", self.adapter)
        self.client = SimpleNamespace(session=self.session, cfg=SimpleNamespace(
            choose_seats="1F", passenger_names=["私密姓名"]))
        self.diagnostics = order_diagnostics.install(self.client)
        self.adapter.replies["initDc"] = "var globalRepeatSubmitToken = 'private-token';"
        self.candidate = {"ticket": {"station_train_code": "G1", "date": "2026-11-20"},
                          "seat_label": "二等座", "stock": "有"}

    def post(self, step, data=None):
        group = "leftTicket" if step == "submitOrderRequest" else "confirmPassenger"
        return self.session.post("https://kyfw.12306.cn/otn/" + group + "/" + step, data=data or {})

    def test_repeated_failures_each_have_task_attempt_step_reply_and_end(self):
        self.adapter.replies["confirmSingleForQueue"] = {"status": False, "messages": [], "validateMessages": {}}
        with self.assertLogs(level="INFO") as logs:
            for _ in range(13):
                with self.diagnostics.attempt(self.candidate):
                    self.post("submitOrderRequest")
                    self.post("initDc")
                    self.post("checkOrderInfo", {"REPEAT_SUBMIT_TOKEN": "private-token"})
                    self.post("getQueueCount")
                    self.post("confirmSingleForQueue", {"REPEAT_SUBMIT_TOKEN": "private-token"})
                    self.diagnostics.result = "未成功"
        text = "\n".join(logs.output)
        self.assertEqual(text.count("[ORDER_ATTEMPT_START]"), 13)
        self.assertEqual(text.count("[ORDER_ATTEMPT_END]"), 13)
        self.assertEqual(text.count("[ORDER_REPLY]"), 65)
        self.assertEqual(text.count("[ORDER_REJECT_NO_REASON]"), 13)
        self.assertIn("下单=13", text)
        self.assertIn("最后步骤=confirmSingleForQueue", text)
        self.assertIn("具体原因=未提供", text)
        self.assertIn("耗时=", text)
        self.assertNotIn("private-token", text)
        self.assertEqual(len(self.adapter.calls), 65)

    def test_server_reason_kept_but_personal_data_and_tokens_are_hidden(self):
        secrets = ["私密姓名", "11010119900101001X", "13800000000", "private-token",
                   "private-key", "private-left-ticket", "private-login-cookie", "private-all-enc"]
        self.session.cookies.set("JSESSIONID", "private-login-cookie", domain="kyfw.12306.cn")
        self.adapter.replies["getPassengerDTOs"] = {"data": {"normal_passengers": [{
            "passenger_name": secrets[0], "passenger_id_no": secrets[1], "mobile_no": secrets[2],
            "allEncStr": secrets[-1]}]}}
        reason = "乘车人核验失败：" + " ".join(secrets)
        self.adapter.replies["checkOrderInfo"] = {"status": True, "data": {
            "submitStatus": False, "errMsg": reason, "ifShowPassCode": "Y", "isRelogin": "Y",
            "canChooseSeats": "N", "checkSeatNum": True}, "messages": [reason],
            "validateMessages": {"字段": reason}}
        with self.assertLogs(level="INFO") as logs:
            self.post("getPassengerDTOs")
            self.post("initDc")
            response = self.post("checkOrderInfo", {"REPEAT_SUBMIT_TOKEN": "private-token",
                "key_check_isChange": "private-key", "leftTicketStr": "private-left-ticket"})
        text = "\n".join(logs.output)
        for secret in secrets:
            self.assertNotIn(secret, text)
        self.assertIn("乘车人核验失败", text)
        self.assertIn('"isRelogin": "Y"', text)
        self.assertIn("要求验证码=Y", text)
        self.assertIn("购票凭证与确认页一致=True", text)
        self.assertIn('"登录会话与确认页一致": true', text)
        self.assertEqual(response.json()["data"]["errMsg"], reason)

    def test_queue_numbers_and_returned_order_presence_are_logged_without_order_id(self):
        self.adapter.replies["getQueueCount"] = {"status": True, "data": {
            "count": "138", "countT": "8", "op_2": "true", "ticket": "private-left-ticket"}}
        self.adapter.replies["queryOrderWaitTime"] = {"status": True, "data": {
            "waitTime": -1, "orderId": "PRIVATE-ORDER"}}
        with self.assertLogs(level="INFO") as logs:
            self.post("getQueueCount")
            self.post("queryOrderWaitTime")
        text = "\n".join(logs.output)
        self.assertIn('"countT": "8"', text)
        self.assertIn('"op_2": "true"', text)
        self.assertIn('"返回订单号": true', text)
        self.assertNotIn("PRIVATE-ORDER", text)
        self.assertNotIn("private-left-ticket", text)

    def test_timeout_is_logged_once_without_error_contents_or_extra_requests(self):
        error = requests.ReadTimeout("private-name private-token private-url")
        self.adapter.replies["confirmSingleForQueue"] = error
        with self.assertLogs(level="INFO") as logs:
            with self.assertRaises(requests.ReadTimeout) as raised:
                with self.diagnostics.attempt(self.candidate):
                    self.post("confirmSingleForQueue")
        text = "\n".join(logs.output)
        self.assertIs(raised.exception, error)
        self.assertIn("ORDER_NETWORK_ERROR", text)
        self.assertIn("ReadTimeout", text)
        self.assertIn("最后步骤=confirmSingleForQueue", text)
        self.assertNotIn("private-name", text)
        self.assertEqual(self.adapter.calls, ["confirmSingleForQueue"])

    def test_non_json_response_keeps_http_metadata_without_body(self):
        self.adapter.replies["confirmSingleForQueue"] = "<html>private-response-content</html>"
        with self.assertLogs(level="WARNING") as logs:
            response = self.post("confirmSingleForQueue")
        text = "\n".join(logs.output)
        self.assertIn("ORDER_REPLY_UNREADABLE", text)
        self.assertIn("HTTP=200", text)
        self.assertNotIn("private-response-content", text)
        self.assertIn("private-response-content", response.text)

    def test_diagnostics_are_installed_once(self):
        self.assertIs(order_diagnostics.install(self.client), self.diagnostics)
        self.assertEqual(len(self.session.hooks["response"]), 1)

    def test_nested_error_and_quoted_name_are_redacted_before_json_escaping(self):
        name = '私密"姓名'
        self.diagnostics.private.add(name)
        self.adapter.replies["checkOrderInfo"] = {"status": False, "validateMessages": {
            "核验": {"具体原因": name + " 核验失败；private@example.com；short-sig"}}}
        with self.assertLogs(level="WARNING") as logs:
            self.post("checkOrderInfo", {"sig": "short-sig"})
        text = "\n".join(logs.output)
        self.assertNotIn('私密\\"姓名', text)
        self.assertNotIn("private@example.com", text)
        self.assertNotIn("short-sig", text)
        self.assertIn("核验失败", text)

    def test_rejected_submission_without_reason_is_identified_even_if_http_status_true(self):
        self.adapter.replies["confirmSingleForQueue"] = {"status": True, "data": {"submitStatus": False}}
        with self.assertLogs(level="WARNING") as logs:
            self.post("confirmSingleForQueue")
        self.assertIn("ORDER_REJECT_NO_REASON", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
