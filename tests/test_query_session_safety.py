"""查询异常不能覆盖有效登录；全部使用临时凭证和模拟响应。"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import test_login_keepalive as keepalive
from app import login_service as login


class QuerySessionSafetyTests(unittest.TestCase):
    def setUp(self):
        self.fixture = keepalive.KeepaliveTests("test_valid_login")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.f = self.fixture
        self.f.client.cfg.train_date = "2030-01-01"
        self.f.client.cfg.purpose_codes = "ADULT"
        self.f.client.cfg.perf_log = False
        self.f.post.return_value = keepalive.checked(True)

    def query(self):
        with login.authed_session("test") as client:
            self.assertTrue(login.check_session_with_recovery(client, "test"))
            return client.query_tickets("AAA", "BBB")

    def changed_cookie_reply(self, reply):
        def get(*args, **kwargs):
            self.f.client.session.cookies.set("JSESSIONID", "changed-fixture", domain="kyfw.12306.cn", path="/otn")
            return reply
        self.f.client.session.get.side_effect = get

    def test_failed_query_preserves_cookie_file_and_does_not_try_four_endpoints(self):
        cases = [
            keepalive.response(error=ValueError("HTML fixture")),
            keepalive.response(http_error=requests.HTTPError("503 fixture")),
            keepalive.response({"status": False}),
            keepalive.response({"status": True, "data": {}}),
        ]
        for reply in cases:
            with self.subTest(reply=reply):
                self.f.client.session.cookies.clear()
                self.f.client.load_cookies()
                before = self.f.path.read_bytes()
                self.f.client.session.get.reset_mock()
                self.changed_cookie_reply(reply)
                with self.assertRaises((login.RailwayResponseError, requests.HTTPError)):
                    self.query()
                self.assertEqual(self.f.path.read_bytes(), before)
                self.assertEqual(self.f.client.session.get.call_count, 1)

    def test_valid_empty_result_is_not_a_query_failure(self):
        self.f.client.session.get.return_value = keepalive.response({"status": True, "data": {"result": [], "map": {}}})
        self.assertEqual(self.query(), [])
        self.assertEqual(self.f.post.call_count, 1)
        self.assertEqual(self.f.client.session.get.call_count, 1)

    def test_changed_login_cookie_requires_new_login_check_before_saving(self):
        before = self.f.path.read_bytes()
        self.f.post.side_effect = [keepalive.checked(True), keepalive.checked(False)]
        self.changed_cookie_reply(keepalive.response({"status": True, "data": {"result": [], "map": {}}}))
        with self.assertRaises(login.RailwayResponseError):
            self.query()
        self.assertEqual(self.f.path.read_bytes(), before)
        self.assertEqual(self.f.post.call_count, 2)

    def test_verified_cookie_change_is_saved(self):
        before = self.f.path.read_bytes()
        self.changed_cookie_reply(keepalive.response({"status": True, "data": {"result": [], "map": {}}}))
        self.assertEqual(self.query(), [])
        self.assertNotEqual(self.f.path.read_bytes(), before)
        self.assertEqual(self.f.post.call_count, 2)

    def test_only_explicit_official_endpoint_change_is_followed_once(self):
        self.f.client.session.get.side_effect = [
            keepalive.response({"status": False, "c_url": "leftTicket/queryA"}),
            keepalive.response({"status": True, "data": {"result": [], "map": {}}}),
        ]
        self.assertEqual(self.query(), [])
        self.assertEqual([c.args[0].rsplit("/", 1)[-1] for c in self.f.client.session.get.call_args_list], ["queryG", "queryA"])

    def test_successful_recovery_does_not_block_the_next_recovery(self):
        with patch.object(login.time, "monotonic", side_effect=[100, 400]):
            for _ in range(2):
                self.f.post.side_effect = [
                    keepalive.checked(False), keepalive.checked(False),
                    keepalive.response({"result_code": 0, "newapptk": "fixture"}),
                    keepalive.response({"result_code": 0}), keepalive.checked(True),
                ]
                with login.authed_session("test") as client:
                    self.assertTrue(login.check_session_with_recovery(client, "test"))
        self.f.push.assert_not_called()


if __name__ == "__main__":
    unittest.main()
