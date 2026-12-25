"""离线走完购票、历史记录和候补判断，不访问 12306 或发送通知。"""

import importlib
import importlib.util
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests


ROOT = Path(__file__).resolve().parents[1]
_NO_OVERRIDE = object()
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "vendor/12306FairTicket"))

from app import candidate_history, config, grab_history, grab_runner, order_history
from app.store import JSONStore


def load_file(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OrderSubmitRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.package_temp = tempfile.TemporaryDirectory()
        cls.package_dir = Path(cls.package_temp.name) / "ticket_app"
        shutil.copytree(ROOT / "vendor/12306FairTicket/ticket_app", cls.package_dir)
        page_patch = load_file("recovery_page_patch", ROOT / "scripts/patch_order_page.py")
        submit_patch = load_file("recovery_submit_patch", ROOT / "scripts/patch_order_submit.py")
        page_patch.patch_helpers(cls.package_dir / "helpers.py")
        submit_patch.patch_runner(cls.package_dir / "runner.py")
        assert not submit_patch.patch_runner(cls.package_dir / "runner.py"), "修补必须支持重复运行"

        cls.package_name = "order_recovery_test_ticket_app"
        spec = importlib.util.spec_from_file_location(
            cls.package_name, cls.package_dir / "__init__.py",
            submodule_search_locations=[str(cls.package_dir)],
        )
        package = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = package
        spec.loader.exec_module(package)
        cls.runner_module = importlib.import_module(cls.package_name + ".runner")
        cls.config_module = importlib.import_module(cls.package_name + ".configuration")
        # 入口仍使用它自己的异常处理，只临时把绝对导入指向隔离后的程序。
        with patch.dict(sys.modules, {
            "ticket_app": package,
            "ticket_app.runner": cls.runner_module,
            "ticket_app.configuration": cls.config_module,
        }):
            cls.main_module = load_file(
                "order_recovery_test_main", ROOT / "vendor/12306FairTicket/main.py",
            )

    @classmethod
    def tearDownClass(cls):
        for name in list(sys.modules):
            if name == cls.package_name or name.startswith(cls.package_name + "."):
                del sys.modules[name]
        cls.package_temp.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.uid = "order-recovery-" + self._testMethodName
        self.target = (date.today() + timedelta(days=1)).isoformat()
        self.route = {
            "name": "recovery-test", "from": "甲站", "to": "乙站",
            "trains": ["G1", "G2"], "seats": ["二等座"],
            "passengers": ["测试乘客"], "use_candidate": True,
        }
        for field, filename in (("user_grab_history_file", "grab.json"),
                                ("user_candidate_history_file", "candidate.json")):
            path_patch = patch.object(config, field, return_value=self.base / filename)
            path_patch.start()
            self.addCleanup(path_patch.stop)
        self._clear_stores()
        self.addCleanup(self._clear_stores)

    def _clear_stores(self):
        grab_history._stores.pop(self.uid, None)
        grab_history._migrated_users.discard(self.uid)
        candidate_history._stores.pop(self.uid, None)

    @staticmethod
    def _response(payload=None, text=""):
        return SimpleNamespace(json=lambda: payload, text=text, raise_for_status=Mock())

    def _ticket_row(self, train, stock):
        row = [""] * 33
        values = {
            0: "synthetic-secret", 1: "预订", 2: "synthetic-" + train,
            3: train, 4: "AAA", 5: "BBB", 6: "AAA", 7: "BBB",
            8: "12:00", 9: "12:30", 10: "00:30", 11: "Y",
            12: "query-ticket", 13: self.target.replace("-", ""),
            15: "L", 30: stock,
        }
        for index, value in values.items():
            row[index] = value
        return "|".join(row)

    @staticmethod
    def _page(valid=True):
        value = (
            r"{leftTicketStr: 'left\x2fticket', key_check_isChange: 'a\'b', "
            r"train_location: 'L\x41', unused: undefined, nested: {value: '\u4e2d'},}"
            if valid else "{leftTicketStr: 'private-page-value', invalid: }"
        )
        return "var globalRepeatSubmitToken = 'synthetic-token';\nvar ticketInfoForPassengerForm = " + value + ";"

    def _make_runner(self, mode="success", *, dry_run=False, confirm_payload=_NO_OVERRIDE):
        module = SimpleNamespace(
            FROM_STATION="甲站", TO_STATION="乙站", TRAIN_DATE=self.target,
            PASSENGER_NAMES=["测试乘客"], SEAT_TYPES=["二等座"],
            PREFERRED_TRAINS=["G1", "G2"], AUTO_SUBMIT=not dry_run,
            MAX_RETRIES=3, ORDER_WAIT_ATTEMPTS=2, PERF_LOG=True,
            SESSION_FILE=str(self.base / "absent.cookies"),
        )
        cfg = self.config_module.AppConfig.from_module(module, self.base / "synthetic-config.py")
        runner = self.runner_module.TicketRunner(cfg)
        now = datetime.combine(date.today(), datetime.min.time()).replace(hour=12)
        runner.clock = SimpleNamespace(sync=Mock(), now=lambda: now, sleep_until=Mock())
        runner.stations = SimpleNamespace(
            load=Mock(), code=lambda name: {"甲站": "AAA", "乙站": "BBB"}[name],
        )
        init_count = 0
        check_count = 0

        def post(url, **kwargs):
            nonlocal init_count, check_count
            endpoint = url.rsplit("/", 1)[-1]
            if endpoint == "checkUser":
                return self._response({"data": {"flag": True}})
            if endpoint == "getPassengerDTOs":
                return self._response({"data": {"normal_passengers": [{
                    "passenger_name": "测试乘客", "passenger_type": "1",
                    "passenger_id_type_code": "1", "passenger_id_no": "test-id",
                    "mobile_no": "test-mobile", "allEncStr": "test-enc",
                }]}})
            if endpoint == "submitOrderRequest":
                return self._response({"status": True})
            if endpoint == "initDc":
                init_count += 1
                valid = mode != "unreadable" and not (mode == "mixed" and init_count == 2)
                return self._response(text=self._page(valid))
            if endpoint == "checkOrderInfo":
                check_count += 1
                broken = (mode == "check_json_always" or
                          (mode == "check_json_once" and check_count == 1) or
                          (mode in {"mixed_check_json", "wait_reject_then_check_json"} and check_count > 1))
                if broken:
                    response = self._response()
                    response.json = Mock(side_effect=ValueError("private-response-content"))
                    return response
                if mode == "unknown":
                    raise RuntimeError("synthetic-unexpected-error")
                return self._response({"status": True, "data": {"submitStatus": True}})
            if endpoint == "getQueueCount":
                return self._response({"status": True, "data": {"ticket": "queue-ticket"}})
            if endpoint == "confirmSingleForQueue":
                if mode == "confirm_network":
                    raise requests.Timeout("synthetic-confirm-timeout")
                if confirm_payload is not _NO_OVERRIDE:
                    return self._response(confirm_payload)
                return self._response({
                    "status": True, "data": {"submitStatus": mode not in {"mixed", "mixed_check_json"}},
                    "messages": ["订单提交失败"] if mode == "mixed" else [],
                })
            raise AssertionError("测试不允许访问其它接口: " + endpoint)

        def get(url, **kwargs):
            endpoint = url.rsplit("/", 1)[-1]
            if endpoint in {"queryG", "query", "queryA", "queryZ"}:
                stock = "无" if mode == "no_stock" else "有"
                return self._response({"status": True, "data": {
                    "result": [self._ticket_row(train, stock) for train in ("G1", "G2")],
                    "map": {"AAA": "甲站", "BBB": "乙站"},
                }})
            if endpoint == "queryOrderWaitTime":
                if mode == "wait_network":
                    raise requests.Timeout("synthetic-wait-timeout")
                data = {"waitTime": 1} if mode == "wait_timeout" else {"orderId": "TESTORDER1"}
                if mode == "wait_reject_then_check_json":
                    data = {"waitTime": -2, "msg": "没有足够的票!"}
                return self._response({"status": True, "data": data})
            raise AssertionError("测试不允许访问其它接口: " + endpoint)

        # client 的真实方法处理接口响应；所有 HTTP 均被替换，不用真实凭证。
        runner.client.session = SimpleNamespace(post=Mock(side_effect=post), get=Mock(side_effect=get))
        if mode == "logged_out":
            runner.client.ensure_login = Mock(side_effect=self.config_module.AppError("登录已失效"))
        return runner

    def _run_program(self, runner):
        with patch.object(self.main_module, "load_config", return_value=runner.cfg), \
                patch.object(self.main_module, "TicketRunner", return_value=runner), \
                patch.object(self.main_module, "configure_logging"), \
                patch.object(self.runner_module.time, "sleep"), \
                self.assertLogs(level="INFO") as logs:
            returncode = self.main_module.main(["--config", str(runner.cfg.config_path)])
        return returncode, "\n".join(logs.output)

    def _record_and_notify(self, returncode, text, *, dry_run=False, enabled=True, disabled=False, orders=None):
        route = {**self.route, "use_candidate": enabled}
        entry = grab_history.record(
            user_id=self.uid, route=route, target_date=self.target,
            started_at="2026-10-12T12:00:00", finished_at="2026-10-12T12:00:01",
            status="dry_run_ok" if dry_run and returncode == 0 else "auto",
            dry_run=dry_run, log_file=None, log_text=text,
            reason=None if returncode == 0 else f"exit_code={returncode}",
        )
        orders = orders or {"tickets": [], "partial": False, "warnings": [], "from_cache": False}
        with patch.object(order_history, "query_history", return_value=orders), \
                patch.object(grab_runner.notifier, "push") as push, \
                patch.object(grab_runner.payment_reminder, "add"), \
                patch.object(grab_runner.whitelist_store, "get_by_user_id",
                             return_value={"disabled": disabled}), \
                patch.object(grab_runner.candidate_purchase, "_submit_for_route",
                             return_value={"ok": False, "step": "query_tickets", "msg": "synthetic-no-ticket"}) as candidate:
            grab_runner._notify_grab_result(self.uid, route, self.target, entry, returncode)
        return entry, candidate, push

    @staticmethod
    def _calls(runner, endpoint):
        return [call for method in (runner.client.session.post, runner.client.session.get)
                for call in method.call_args_list if call.args[0].rsplit("/", 1)[-1] == endpoint]

    def test_javascript_confirmation_page_completes_a_real_runner_order(self):
        runner = self._make_runner()
        returncode, text = self._run_program(runner)
        entry, candidate, push = self._record_and_notify(returncode, text)
        self.assertEqual(returncode, 0)
        self.assertEqual((entry["status"], entry["order_id"]), ("success", "TESTORDER1"))
        candidate.assert_not_called()
        self.assertEqual(push.call_args.args[1], "success")
        confirm = self._calls(runner, "confirmSingleForQueue")
        self.assertEqual(len(confirm), 1)
        self.assertEqual(confirm[0].kwargs["data"]["key_check_isChange"], "a'b")
        self.assertEqual(confirm[0].kwargs["data"]["train_location"], "LA")
        self.assertEqual(self._calls(runner, "getQueueCount")[0].kwargs["data"]["leftTicket"], "left/ticket")
        self.assertEqual(len(self._calls(runner, "submitOrderRequest")), 1)

    def test_unreadable_page_stops_before_final_confirm_and_attempts_candidate_once(self):
        runner = self._make_runner("unreadable")
        returncode, text = self._run_program(runner)
        entry, candidate, _ = self._record_and_notify(returncode, text)
        self.assertEqual(returncode, 2)
        self.assertEqual(entry["status"], "error")
        self.assertTrue(entry["candidate_allowed"])
        self.assertIn("尚未发送最终购票确认", entry["reason"])
        self.assertNotIn("private-page-value", text)
        self.assertEqual(len(self._calls(runner, "queryG")), 1)
        self.assertEqual(len(self._calls(runner, "submitOrderRequest")), 1)
        self.assertEqual(self._calls(runner, "checkOrderInfo"), [])
        self.assertEqual(self._calls(runner, "confirmSingleForQueue"), [])
        candidate.assert_called_once_with(self.uid, self.route, self.target)
        saved = grab_history._read_raw(self.uid)["history"][0]
        self.assertEqual(saved["status"], "error")
        self.assertIn("candidate_attempt_id", saved)
        attempts = candidate_history._read_raw(self.uid)["attempts"]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["id"], saved["candidate_attempt_id"])

    def test_final_confirmation_or_wait_errors_stop_without_another_candidate(self):
        for mode, expected_exit, wait_calls in (("confirm_network", 2, 0),
                                                 ("wait_network", 2, 1),
                                                 ("wait_timeout", 2, 2)):
            with self.subTest(mode=mode):
                runner = self._make_runner(mode)
                returncode, text = self._run_program(runner)
                entry, candidate, _ = self._record_and_notify(returncode, text)
                self.assertEqual(returncode, expected_exit)
                self.assertEqual(entry["status"], "error")
                self.assertFalse(entry["candidate_allowed"])
                self.assertIn("核实订单", entry["reason"])
                self.assertEqual(len(self._calls(runner, "queryG")), 1)
                self.assertEqual(len(self._calls(runner, "submitOrderRequest")), 1)
                self.assertEqual(len(self._calls(runner, "confirmSingleForQueue")), 1)
                self.assertEqual(len(self._calls(runner, "queryOrderWaitTime")), wait_calls)
                candidate.assert_not_called()

    def test_explicit_rejection_allows_later_safe_failure_fallback(self):
        runner = self._make_runner("mixed")
        returncode, text = self._run_program(runner)
        entry, candidate, _ = self._record_and_notify(returncode, text)
        self.assertLess(text.index("[FINAL_CONFIRM_STARTED]"), text.index("[ORDER_PAGE_PARSE_FAILED]"))
        self.assertEqual(len(self._calls(runner, "submitOrderRequest")), 2)
        self.assertEqual(len(self._calls(runner, "confirmSingleForQueue")), 1)
        self.assertEqual(entry["status"], "error")
        self.assertTrue(entry["candidate_allowed"])
        candidate.assert_called_once()

    def test_incomplete_or_unknown_final_response_stops_without_retry_or_candidate(self):
        for payload in (
            {"status": True, "data": {}},
            {"status": True, "data": {"submitStatus": "true"}},
            {"status": True, "data": {"submitStatus": 1}},
            {"status": True, "data": None},
            {"data": {"submitStatus": True}},
            ["unexpected"],
            None,
        ):
            with self.subTest(payload=payload):
                runner = self._make_runner(confirm_payload=payload)
                returncode, text = self._run_program(runner)
                entry, candidate, _ = self._record_and_notify(returncode, text)
                self.assertEqual(returncode, 2)
                self.assertIn("[ORDER_RESULT_UNCERTAIN]", text)
                self.assertEqual(entry["status"], "error")
                self.assertFalse(entry["candidate_allowed"])
                self.assertEqual(len(self._calls(runner, "queryG")), 1)
                self.assertEqual(len(self._calls(runner, "submitOrderRequest")), 1)
                self.assertEqual(len(self._calls(runner, "confirmSingleForQueue")), 1)
                self.assertEqual(self._calls(runner, "queryOrderWaitTime"), [])
                candidate.assert_not_called()

    def test_unknown_error_and_logged_out_session_never_start_candidate(self):
        for mode, status in (("unknown", "error"), ("logged_out", "login_required")):
            with self.subTest(mode=mode):
                runner = self._make_runner(mode)
                returncode, text = self._run_program(runner)
                entry, candidate, _ = self._record_and_notify(returncode, text)
                self.assertNotEqual(returncode, 0)
                self.assertEqual(entry["status"], status)
                self.assertFalse(entry["candidate_allowed"])
                candidate.assert_not_called()

    def test_trial_with_available_tickets_never_submits_or_starts_candidate(self):
        runner = self._make_runner(dry_run=True)
        returncode, text = self._run_program(runner)
        entry, candidate, push = self._record_and_notify(returncode, text, dry_run=True)
        self.assertEqual(returncode, 0)
        self.assertEqual(entry["status"], "dry_run_ok")
        self.assertFalse(entry["candidate_allowed"])
        self.assertEqual(self._calls(runner, "submitOrderRequest"), [])
        candidate.assert_not_called()
        push.assert_not_called()

    def test_disabled_candidate_or_user_never_uses_safe_page_failure(self):
        runner = self._make_runner("unreadable")
        returncode, text = self._run_program(runner)
        for enabled, disabled in ((False, False), (True, True)):
            with self.subTest(enabled=enabled, disabled=disabled):
                entry, candidate, _ = self._record_and_notify(
                    returncode, text, enabled=enabled, disabled=disabled,
                )
                self.assertTrue(entry["candidate_allowed"])
                candidate.assert_not_called()

    def test_dry_run_record_cannot_enable_safe_failure_candidate(self):
        runner = self._make_runner("unreadable")
        returncode, text = self._run_program(runner)
        entry, candidate, push = self._record_and_notify(returncode, text, dry_run=True)
        self.assertEqual(entry["status"], "error")
        self.assertFalse(entry["candidate_allowed"])
        candidate.assert_not_called()
        push.assert_not_called()

    def test_normal_no_stock_failure_still_attempts_candidate(self):
        runner = self._make_runner("no_stock")
        returncode, text = self._run_program(runner)
        entry, candidate, _ = self._record_and_notify(returncode, text)
        self.assertEqual(returncode, 1)
        self.assertEqual(entry["status"], "failed")
        self.assertTrue(entry["no_matching_ticket"])
        self.assertEqual(len(self._calls(runner, "queryG")), runner.cfg.max_retries)
        self.assertEqual(self._calls(runner, "submitOrderRequest"), [])
        candidate.assert_called_once_with(self.uid, self.route, self.target)

    def test_same_train_wrong_or_missing_endpoints_are_never_submitted(self):
        runner = self._make_runner()
        rows = []
        for from_code, to_code, day in (("AAA", "MID", self.target), ("MID", "BBB", self.target),
                                       ("", "BBB", self.target), ("AAA", "BBB", self.target)):
            row = self._ticket_row("G1", "有").split("|")
            row[6], row[7], row[13] = from_code, to_code, day.replace("-", "")
            rows.append("|".join(row))
        tickets = runner.client._parse_tickets(rows, {"AAA": "甲站", "BBB": "乙站", "MID": "中间站"})
        runner.client.query_tickets = Mock(return_value=tickets)
        code, _ = self._run_program(runner)
        self.assertEqual(code, 0)
        calls = self._calls(runner, "submitOrderRequest")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].kwargs["data"]["query_from_station_name"], "甲站")
        self.assertEqual(calls[0].kwargs["data"]["query_to_station_name"], "乙站")
        self.assertEqual(calls[0].kwargs["data"]["train_date"], self.target)

    def test_one_bad_check_reply_recovers_without_duplicate_final_confirmation(self):
        runner = self._make_runner("check_json_once")
        code, text = self._run_program(runner)
        self.assertEqual(code, 0)
        self.assertEqual(len(self._calls(runner, "checkOrderInfo")), 2)
        self.assertEqual(len(self._calls(runner, "confirmSingleForQueue")), 1)
        self.assertNotIn("private-response-content", text)

    def test_repeated_bad_check_reply_is_bounded_then_checks_orders_for_candidate(self):
        for mode, check_calls, final_calls in (("check_json_always", 3, 0), ("mixed_check_json", 4, 1), ("wait_reject_then_check_json", 4, 1)):
            with self.subTest(mode=mode):
                runner = self._make_runner(mode)
                code, text = self._run_program(runner)
                entry, candidate, _ = self._record_and_notify(code, text)
                self.assertEqual(code, 2)
                self.assertEqual(len(self._calls(runner, "checkOrderInfo")), check_calls)
                self.assertEqual(len(self._calls(runner, "confirmSingleForQueue")), final_calls)
                self.assertTrue(entry["candidate_allowed"])
                candidate.assert_called_once()
                self.assertNotIn("private-response-content", text)

    def test_existing_or_incomplete_orders_block_safe_failure_candidate(self):
        runner = self._make_runner("unreadable")
        code, text = self._run_program(runner)
        for extra in ({"partial": True}, {"from_cache": True},
                      {"tickets": [{"is_pending": True, "order_no": "EXISTING"}]}):
            with self.subTest(extra=extra):
                orders = {"tickets": [], "partial": False, "warnings": [], "from_cache": False, **extra}
                _, candidate, push = self._record_and_notify(code, text, orders=orders)
                candidate.assert_not_called()
                self.assertIn("候补暂未提交", push.call_args.args[2])

    def test_legacy_migration_keeps_unknown_wait_result_as_error(self):
        store = JSONStore(self.base / "migration.json", {"version": 1, "history": []})
        store.write({"version": 1, "history": [
            {"status": "error", "summary": "出票等待超时，请手动到 12306 订单中心确认"},
            {"status": "error", "summary": "[ORDER_RESULT_UNCERTAIN] 已达到最大重试次数"},
            {"status": "error", "summary": "已达到最大重试次数，任务结束"},
        ]})
        grab_history._maybe_migrate_legacy_status(self.uid, store)
        self.assertEqual([entry["status"] for entry in store.read()["history"]],
                         ["error", "error", "failed"])


if __name__ == "__main__":
    unittest.main()
