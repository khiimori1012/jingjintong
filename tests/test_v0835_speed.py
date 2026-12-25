"""只用模拟回包验证开售查票、普通购票和候补，禁止访问真实网络。"""
from __future__ import annotations

import sys
import threading
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


def _offline_imports():
    try:
        import requests
    except ImportError:
        requests = ModuleType("requests")
        adapters = ModuleType("requests.adapters")

        class Session:
            def __init__(self):
                self.adapters, self.proxies, self.cookies = {}, {}, {}

            def mount(self, prefix, adapter):
                self.adapters[prefix] = adapter

            def send(self, *args, **kwargs):
                raise AssertionError("禁止联网")

            def close(self):
                pass

        requests.Session = Session
        requests.RequestException = OSError
        adapters.HTTPAdapter = object
        adapters.select_proxy = lambda *_: None
        return patch.dict(sys.modules, {"requests": requests, "requests.adapters": adapters})
    return nullcontext()


# 容器内沿用已加载的购票程序。裸机只替代缺少的网络库，退出后恢复导入环境。
ROOT = Path(__file__).resolve().parents[1]
with _offline_imports(), patch.object(sys, "path", [*sys.path, str(ROOT / "vendor/12306FairTicket")]):
    from app import candidate_purchase, guarded_runner, sale_query
    from ticket_app.runner import TicketRunner
    ProtectedRunner = guarded_runner.protected_runner(TicketRunner, "offline", "test")


OPEN = datetime(2026, 12, 25, 12, 45)
URL = "https://rail.example/otn/leftTicket/init"


class SaleTests(unittest.TestCase):
    def setUp(self):
        self.session = sale_query.requests.Session()
        self.session.trust_env = False
        self.session.cookies["account"] = "private"
        self.addCleanup(self.session.close)
        self.pool = sale_query.QueryNodePool(self.session, URL)
        self.pool._started = True
        self.addCleanup(self.pool.close)
        self.fast, self.slow = [
            sale_query.QueryNode(ip, ms, sale_query.requests.Session())
            for ip, ms in (("192.0.2.1", 15), ("192.0.2.2", 190))
        ]
        self.pool._nodes = [self.fast, self.slow]
        for node in self.pool._nodes:
            node.session.get = Mock(return_value=self.response(node.ip))
            node.session.close = Mock()
        self.now = OPEN
        self.clock = SimpleNamespace(now=lambda: self.now, target_start=OPEN)
        self.fallback = Mock(return_value=[])
        self.client = SimpleNamespace(
            session=self.session, query_tickets=self.fallback,
            cfg=SimpleNamespace(train_date="2026-12-31", preferred_trains=["G1"], seat_types=[]),
            _parse_tickets=lambda rows, stations: rows,
        )
        cache = patch.dict(sale_query._fast_ip_cache, clear=True)
        cache.start()
        self.addCleanup(cache.stop)
        sale_query.record_queries(self.client, self.clock, {}, self.pool)

    @staticmethod
    def response(source):
        row = dict(station_train_code="G1", from_station_telecode="A", to_station_telecode="B",
                   seats={}, can_buy=True, source=source)
        return SimpleNamespace(status_code=200, json=lambda: {"status": True, "data": {"result": [row]}})

    def query(self):
        return self.client.query_tickets("A", "B")

    def test_prepare_wait_is_bounded_by_opening(self):
        for remaining, maximum in ((5, .85), (.35, .29)):
            with self.subTest(remaining=remaining):
                warmed = threading.Event()
                with patch.object(self.pool, "wait_fastest", return_value=None) as wait, \
                        patch.object(sale_query, "_warm_connection", side_effect=lambda *_: warmed.set()):
                    sale_query.prepare_connection(self.session, URL, self.pool, remaining)
                    self.assertTrue(warmed.wait(1))
                budget = wait.call_args.kwargs["timeout"]
                self.assertGreater(budget, .8 if remaining == 5 else 0)
                self.assertLessEqual(budget, maximum)

    def test_late_binding_and_faster_replacement_are_idempotent(self):
        self.pool._nodes = []
        warmed = threading.Event()
        with patch.object(self.pool, "wait_fastest", return_value=None), \
                patch.object(sale_query, "_warm_connection", side_effect=lambda *_: warmed.set()), \
                patch.object(self.pool, "keepalive"), self.assertLogs(level="INFO") as logs:
            sale_query.prepare_connection(self.session, URL, self.pool)
            self.assertTrue(warmed.wait(1))
            self.pool._nodes = [self.slow]
            sale_query.keepalive_connection(self.session, URL, self.pool)
            self.assertEqual(self.pool._booking_ip, self.slow.ip)
            self.pool._nodes.insert(0, self.fast)
            self.query()
            adapter = self.session.adapters["https://rail.example"]
            self.assertEqual(adapter.target_ip, self.fast.ip)
            self.query()
            self.assertIs(self.session.adapters["https://rail.example"], adapter)
        self.assertEqual("\n".join(logs.output).count("主交易通道已绑定最快节点="), 2)

    def test_fast_reply_does_not_launch_second_query(self):
        self.now -= timedelta(milliseconds=30)
        self.pool._cursor = 1
        self.slow.rtt_ms = 20
        self.assertEqual(self.query()[0]["source"], self.fast.ip)
        self.slow.session.get.assert_not_called()
        self.fallback.assert_not_called()

    def test_logging_latency_does_not_trigger_backup_after_valid_reply(self):
        release = threading.Event()
        recorded = threading.Event()

        def slow_record(node, ms):
            if node is self.fast:
                release.wait(1)
                recorded.set()

        with patch.object(self.pool, "record_latency", side_effect=slow_record):
            try:
                self.assertEqual(self.query()[0]["source"], self.fast.ip)
                self.assertFalse(recorded.is_set())
                self.slow.session.get.assert_not_called()
            finally:
                release.set()
                self.assertTrue(recorded.wait(1))

    def test_hedge_delay_floor_default_and_cap(self):
        for measured, delay in ((15, .05), (0, .065), (45, .063), (249, .09)):
            self.assertAlmostEqual(sale_query._hedge_delay_seconds(measured), delay)

    def test_slow_primary_never_blocks_winner_or_leaks_into_next_round(self):
        release = threading.Event()
        self.addCleanup(release.set)
        finished = threading.Event()
        original = self.pool.record_latency

        def slow_reply(*args, **kwargs):
            if not release.wait(2):
                return self.response("blocked")
            return self.response("late")

        def record(node, ms):
            original(node, ms)
            if node is self.fast:
                finished.set()

        self.fast.session.get.side_effect = slow_reply
        with patch.object(self.pool, "record_latency", side_effect=record), self.assertLogs(level="INFO") as logs:
            try:
                self.assertEqual(self.query()[0]["source"], self.slow.ip)
                self.assertFalse(finished.is_set())
                self.assertEqual(self.query()[0]["source"], self.slow.ip)
                self.fast.session.get.assert_called_once()
                self.assertEqual(self.fast.session.get.call_args.kwargs["params"],
                                 self.slow.session.get.call_args.kwargs["params"])
            finally:
                release.set()
                self.assertTrue(finished.wait(1))
                for t in threading.enumerate():
                    if t.name == "sale-query-" + self.fast.ip:
                        t.join(1)
        self.assertEqual(self.session.cookies.get("account"), "private")
        self.assertNotIn("account", self.fast.session.cookies)
        self.assertNotIn("account", self.slow.session.cookies)
        self.assertNotIn("private", "\n".join(logs.output))
        first = next(line for line in logs.output if "[SALE_QUERY] 第1轮，请求=" in line)
        self.assertIn(self.fast.ip, first)
        self.assertIn(self.slow.ip, first)
        self.assertTrue(any("第1轮" in line and "迟到" in line and "耗时毫秒" in line for line in logs.output))
        self.fallback.assert_not_called()

    def test_failed_backup_does_not_end_pending_primary(self):
        backup = threading.Event()

        def primary(*args, **kwargs):
            if not backup.wait(1):
                raise TimeoutError
            return self.response(self.fast.ip)

        def fail(*args, **kwargs):
            backup.set()
            raise TimeoutError

        self.fast.session.get.side_effect = primary
        self.slow.session.get.side_effect = fail
        self.assertEqual(self.query()[0]["source"], self.fast.ip)
        self.fallback.assert_not_called()

    def test_close_defers_inflight_connection_and_late_redirect_does_not_retry(self):
        release = threading.Event()
        closed = threading.Event()
        self.fast.session.close.side_effect = closed.set

        def redirect(*args, **kwargs):
            release.wait(2)
            return SimpleNamespace(status_code=200, json=lambda: {"status": False, "c_url": "leftTicket/queryA"})

        self.fast.session.get.side_effect = redirect
        try:
            self.assertEqual(self.query()[0]["source"], self.slow.ip)
            self.pool.close()
            self.fast.session.close.assert_not_called()
        finally:
            release.set()
            self.assertTrue(closed.wait(1))
        self.fast.session.get.assert_called_once()
        self.fast.session.close.assert_called_once()

    def test_invalid_primary_uses_backup(self):
        self.fast.session.get.return_value = SimpleNamespace(status_code=200, json=lambda: {"status": False})
        self.assertEqual(self.query()[0]["source"], self.slow.ip)
        self.fallback.assert_not_called()
        self.assertNotIn(self.fast, self.pool.next_nodes())

    def test_both_failed_use_original_fallback_once(self):
        self.fast.session.get.side_effect = TimeoutError()
        self.slow.session.get.side_effect = TimeoutError()
        self.assertEqual(self.query(), [])
        self.fallback.assert_called_once_with("A", "B")
        self.assertEqual(self.pool.next_nodes(), [])

    def test_outside_burst_keeps_normal_rotation(self):
        self.now += timedelta(seconds=3)
        self.slow.rtt_ms = 20
        self.pool._cursor = 1
        self.assertEqual(self.query()[0]["source"], self.slow.ip)
        self.fast.session.get.assert_not_called()


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.runner = runner = object.__new__(ProtectedRunner)
        runner.cfg = SimpleNamespace(auto_submit=True, train_date="2026-12-31", perf_log=False,
                                     pre_query_seconds=0, hot_window_seconds=5, query_interval_seconds=1,
                                     order_wait_attempts=2, order_wait_interval_seconds=0)
        runner._shortage_rejections = {}
        runner._use_candidate = True
        runner._last_candidates_keys = [("G1", "二等座")]
        self.elapsed = 3
        runner.clock = SimpleNamespace(now=lambda: OPEN + timedelta(seconds=self.elapsed))
        runner._guard_route = lambda: {"use_candidate": runner._use_candidate}
        self.client = runner.client = SimpleNamespace(
            submit_order_request=Mock(return_value=(True, "")), init_dc=Mock(return_value=("token", {})),
            check_order_info=Mock(return_value=(True, "")), get_queue_count=Mock(return_value=(True, {})),
            confirm_single_for_queue=Mock(return_value=(True, "")),
            query_order_wait_time=Mock(return_value=(True, {"msg": "没有足够的票!"})),
        )
        guard = patch.object(guarded_runner, "trip_guard")
        self.guard = guard.start()
        self.addCleanup(guard.stop)

    def book(self, train="G1", seat="二等座"):
        candidate = dict(ticket={"station_train_code": train}, seat_type="O", seat_label=seat)
        return self.runner._book_ticket(candidate, {"O": object()})

    def test_full_queue_skips_confirmation_even_without_candidate(self):
        self.runner._use_candidate = False
        self.client.get_queue_count.return_value = True, {"op_2": "true"}
        self.assertFalse(self.book())
        self.client.confirm_single_for_queue.assert_not_called()
        self.client.query_order_wait_time.assert_not_called()
        self.guard.begin_confirmation.assert_not_called()
        self.assertFalse(self.runner._check_early_stop_after_round(OPEN))
        self.assertEqual(self.runner._shortage_rejections[("G1", "二等座")], 1)

    def test_op1_requires_preceding_rejection_same_train_and_seat_and_candidate(self):
        self.client.get_queue_count.return_value = True, {"op_1": "true", "op_2": "false"}
        self.client.confirm_single_for_queue.return_value = False, "排队人数现已超过余票数"
        self.book()
        self.book()
        self.assertEqual(self.client.confirm_single_for_queue.call_count, 1)
        self.book("G2")
        self.book("G1", "一等座")
        self.runner._use_candidate = False
        self.book()
        self.assertEqual(self.client.confirm_single_for_queue.call_count, 4)
        self.client.query_order_wait_time.assert_not_called()

    def test_explicit_shortage_before_confirmation_counts_but_generic_failure_does_not(self):
        for method in (self.client.submit_order_request, self.client.check_order_info, self.client.get_queue_count):
            with self.subTest(method=method):
                self.runner._shortage_rejections.clear()
                method.side_effect = [(False, "请求未完成"), (False, "票额不足")]
                self.book()
                self.assertEqual(self.runner._shortage_rejections, {})
                self.book()
                self.assertEqual(self.runner._shortage_rejections, {("G1", "二等座"): 1})
                method.side_effect = None
        self.client.confirm_single_for_queue.assert_not_called()

    def test_all_saleable_trains_and_seats_must_fail_before_stopping(self):
        self.runner._last_candidates_keys.extend([("G2", "二等座"), ("G2", "一等座")])
        self.client.confirm_single_for_queue.return_value = False, "目前排队人数已经超过余票"
        self.book()
        self.assertFalse(self.runner._check_early_stop_after_round(OPEN))
        self.book("G2")
        self.assertFalse(self.runner._check_early_stop_after_round(OPEN))
        self.book("G2", "一等座")
        self.elapsed = 2.99
        self.assertFalse(self.runner._check_early_stop_after_round(OPEN))
        self.elapsed = 3
        with self.assertLogs(level="INFO") as logs:
            self.assertTrue(self.runner._check_early_stop_after_round(OPEN))
        self.assertIn("[EARLY_STOP_FOR_CANDIDATE]", "\n".join(logs.output))

    def test_wait_rejections_are_terminal_and_release_only_once(self):
        for message in ("没有足够的票!", "余票不足", "排队人数现已超过余票数", "排队人数已经超过余票",
                        "目前排队人数已经超过余票", "票额不足", "已售完"):
            with self.subTest(message=message):
                self.client.query_order_wait_time.reset_mock()
                self.guard.confirmation_rejected.reset_mock()
                self.runner._shortage_rejections.clear()
                self.client.query_order_wait_time.return_value = (True, {"waitTime": -2, "waitCount": 0, "msg": message})
                self.assertFalse(self.book())
                self.client.query_order_wait_time.assert_called_once()
                self.guard.confirmation_rejected.assert_called_once()
                self.assertEqual(self.runner._shortage_rejections, {("G1", "二等座"): 1})

    def test_active_queue_wait_never_releases_protection_even_with_shortage_text(self):
        for active_payload in (
            (True, {"waitTime": 10, "waitCount": 5, "orderId": None, "msg": "排队人数现已超过余票上限"}),
            (True, {"waitTime": -100, "waitCount": 0, "orderId": None, "msg": "排队人数已经超过余票"}),
            (True, {"waitTime": -4, "waitCount": 0, "orderId": None, "msg": "已售完"}),
        ):
            with self.subTest(payload=active_payload):
                self.guard.confirmation_rejected.reset_mock()
                self.runner._shortage_rejections.clear()
                self.runner._final_confirmation_pending = False
                self.client.query_order_wait_time.side_effect = [
                    active_payload,
                    (True, {"waitTime": -1, "orderId": "EH99999999"}),
                ]
                self.assertTrue(self.book())
                self.guard.confirmation_rejected.assert_not_called()
                self.assertEqual(self.runner._shortage_rejections, {})
        self.client.query_order_wait_time.side_effect = None

    def test_unopened_backup_train_blocks_early_stop_after_primary_shortage(self):
        self.runner._shortage_rejections = {("G1", "二等座"): 1}
        self.runner._had_shortage_rejection = True
        self.elapsed = 3.5
        self.runner.stations = SimpleNamespace(code=lambda name: "BJP" if name == "北京南" else "BHP")
        self.runner.cfg.from_station = "北京南"
        self.runner.cfg.to_station = "滨海"
        self.runner.cfg.preferred_trains = ["G1", "G2"]
        self.runner.cfg.only_preferred_trains = True
        self.runner.preferred_order = {"G1": 0, "G2": 1}
        spec = SimpleNamespace(stock_key="edz", submit_code="O")
        self.runner.seat_sequence = [("二等座", spec)]
        tickets = [
            {"station_train_code": "G1", "from_station_telecode": "BJP", "to_station_telecode": "BHP",
             "can_buy": True, "seats": {"edz": "有"}, "button_text": "预订"},
            {"station_train_code": "G2", "from_station_telecode": "BJP", "to_station_telecode": "BHP",
             "can_buy": False, "seats": {"edz": "*"}, "button_text": "12:45起售"},
        ]
        found = self.runner._find_candidates(tickets)
        self.assertEqual(len(found), 1)
        self.assertFalse(self.runner._check_early_stop_after_round(OPEN))
        self.assertFalse(getattr(self.runner, "_early_stop_triggered", False))

    def test_order_id_and_uncertain_result_are_never_shortages(self):
        self.client.query_order_wait_time.return_value = True, {"orderId": "test", "msg": "已售完"}
        self.assertTrue(self.book())
        self.client.query_order_wait_time.side_effect = TimeoutError()
        self.runner._final_confirmation_pending = False
        with self.assertRaisesRegex(Exception, "ORDER_RESULT_UNCERTAIN"):
            self.book()
        self.guard.confirmation_rejected.assert_not_called()
        self.assertEqual(self.runner._shortage_rejections, {})

    def test_wait_32_seconds_then_rejected_does_not_retry_stale_stock(self):
        self.elapsed = 32
        self.assertFalse(self.book())
        with self.assertLogs(level="INFO"):
            self.assertEqual(self.runner._current_query_interval(OPEN), 0)
        self.assertTrue(self.runner._should_stop(None))
        self.client.confirm_single_for_queue.assert_called_once()


class DeadlineTests(unittest.TestCase):
    def test_latest_allowed_option(self):
        for options, expected in (
            (["360", 60, "20", "15"], "20"), (["360", "120", 60, 5], "60"),
            (["10", 5, "15", 0, -30], "15"), (["360"], "360"),
            ([], None), (None, None), ("20", None), ([None, True, -1, 0, "²", {}, "x"], None),
        ):
            with self.subTest(options=options):
                self.assertEqual(candidate_purchase._realize_limit_minutes(options), expected)
