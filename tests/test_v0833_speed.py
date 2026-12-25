"""v0.8.33 抢票提速与候补衔接专项回归测试（全离线隔离，不访问真实网络）。"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import requests

ROOT = Path(__file__).resolve().parents[1]
_TESTS_DIR = str(ROOT / "tests")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from app import candidate_purchase, config, fairticket_config, guarded_runner, login_service, order_history, owner_store, routes_store, sale_query, trip_guard
import test_order_submit_recovery as recovery_fixtures
from test_trial_runner import TicketRunner
from trial_ticket_app import clock, configuration, helpers


def _protected_runner(base, user_id="u-speed", route_name="r-speed"):
    with patch.dict(sys.modules, {
        "ticket_app.clock": clock,
        "ticket_app.configuration": configuration,
        "ticket_app.helpers": helpers,
    }):
        return guarded_runner.protected_runner(base, user_id, route_name)


def _json_resp(payload: dict, status_code: int = 200) -> MagicMock:
    r = MagicMock()
    r.status_code = status_code
    r.headers = {"Content-Type": "application/json;charset=UTF-8"}
    r.text = json.dumps(payload, ensure_ascii=False)
    r.json.return_value = payload
    r.raise_for_status.return_value = None
    return r


class PostRejectEarlyStopAndHotLoopTests(unittest.TestCase):
    def test_post_reject_early_stop_triggers_at_3s_while_normal_keeps_15s(self):
        runner_cls = _protected_runner(TicketRunner, "u-early", "r-early")
        target = datetime(2026, 12, 23, 12, 45, 0)

        # 1. 已被 12306 拒绝余票不足后，elapsed=2.5s 不提前停，elapsed=3.1s 且连续 1 轮售罄立刻触发早停。
        runner = object.__new__(runner_cls)
        runner.cfg = SimpleNamespace(auto_submit=True)
        runner._early_stop_triggered = False
        runner._had_shortage_rejection = True
        runner._sold_out_streak = 1
        runner._last_candidates_keys = []
        runner._use_candidate = True

        runner.clock = SimpleNamespace(now=lambda: target + timedelta(seconds=2.5))
        self.assertFalse(runner._check_early_stop_after_round(target))
        self.assertFalse(runner._early_stop_triggered)

        runner.clock = SimpleNamespace(now=lambda: target + timedelta(seconds=3.1))
        with self.assertLogs(level="INFO") as logs:
            self.assertTrue(runner._check_early_stop_after_round(target))
        self.assertTrue(runner._early_stop_triggered)
        self.assertIn("[EARLY_STOP_FOR_CANDIDATE]", "\n".join(logs.output))

        # 2. 未经历余票不足拒绝时，4s 即使连续 3 轮无票也维持 15s 门槛，避免误判延迟翻票。
        normal = object.__new__(runner_cls)
        normal.cfg = SimpleNamespace(auto_submit=True)
        normal._early_stop_triggered = False
        normal._had_shortage_rejection = False
        normal._sold_out_streak = 3
        normal._last_candidates_keys = []
        normal._use_candidate = True
        normal.clock = SimpleNamespace(now=lambda: target + timedelta(seconds=4.0))
        self.assertFalse(normal._check_early_stop_after_round(target))
        normal.clock = SimpleNamespace(now=lambda: target + timedelta(seconds=15.1))
        with self.assertLogs(level="INFO"):
            self.assertTrue(normal._check_early_stop_after_round(target))

    def test_hot_loop_does_not_read_routes_json_from_disk(self):
        runner_cls = _protected_runner(TicketRunner, "u-hot", "r-hot")
        runner = object.__new__(runner_cls)
        runner.cfg = SimpleNamespace(
            auto_submit=True,
            pre_query_seconds=0.0,
            hot_window_seconds=5.0,
            hot_query_interval_seconds=0.25,
            query_interval_seconds=0.6,
        )
        runner._early_stop_triggered = False
        runner._had_shortage_rejection = False
        runner._last_round_unopened = True
        runner._sold_out_streak = 0
        runner._last_candidates_keys = []
        target = datetime(2026, 12, 23, 12, 45, 0)
        runner.clock = SimpleNamespace(now=lambda: target + timedelta(seconds=0.2))

        with patch.object(routes_store, "get_route", side_effect=AssertionError("热循环禁止读盘 routes.json")):
            for _ in range(25):
                self.assertAlmostEqual(runner._current_query_interval(target), 0.04, places=4)


class CandidateMultiSeatAndLatencyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        p_users = patch.object(config, "USERS_DIR", self.base / "users")
        p_runtime = patch.object(config, "RUNTIME_USERS_DIR", self.base / "runtime")
        p_cache = patch.dict(sale_query._fast_ip_cache, {}, clear=True)
        p_att = patch.dict(candidate_purchase._attempted_keys, {}, clear=True)
        for p in (p_users, p_runtime, p_cache, p_att):
            p.start()
            self.addCleanup(p.stop)

    def test_candidate_submits_all_configured_seat_types_and_skips_missing_seat_class(self):
        uid = "u-cand-seats"
        target_date = (date.today() + timedelta(days=5)).isoformat()
        route = {
            "name": "multi-seat",
            "from": "北京南",
            "to": "天津",
            "trains": ["C2001", "C2003"],
            "seats": ["二等座", "一等座", "商务座", "无座"],
            "passengers": ["张三"],
        }
        client = MagicMock()
        client.cfg.request_timeout_seconds = 10
        # C2001 有二等/一等/商务；C2003 仅二等/一等（商务座为 "--" 应跳过）。
        client.query_tickets.return_value = [
            {
                "station_train_code": "C2003",
                "from_station_telecode": "VNP",
                "to_station_telecode": "TJP",
                "secret_str": "SEC_2003",
                "seats": {"edz": "无", "ydz": "无", "swz": "--"},
            },
            {
                "station_train_code": "C2001",
                "from_station_telecode": "VNP",
                "to_station_telecode": "TJP",
                "secret_str": "SEC_2001",
                "seats": {"edz": "无", "ydz": "无", "swz": "无"},
            },
        ]

        captured: list[tuple[str, dict, object]] = []

        def fake_post(url, data=None, timeout=None, **kwargs):
            captured.append((url, dict(data or {}), timeout))
            if url.endswith("/otn/afterNate/submitOrderRequest"):
                return _json_resp({"status": True, "data": {"flag": True}})
            if url.endswith("/otn/confirmPassenger/getPassengerDTOs"):
                return _json_resp({
                    "status": True,
                    "data": {"normal_passengers": [{
                        "passenger_name": "张三", "passenger_type": "1",
                        "passenger_id_type_code": "1", "passenger_id_no": "1101************11",
                        "allEncStr": "ENC1",
                    }]},
                })
            if url.endswith("/otn/afterNate/passengerInitApi"):
                compact = target_date.replace("-", "")
                return _json_resp({
                    "status": True,
                    "data": {
                        "jzdhDiffSelect": ["360"],
                        "hbTrainList": [
                            {"station_train_code": "C2001", "train_date": compact, "seat_type_code": "O"},
                            {"station_train_code": "C2001", "train_date": compact, "seat_type_code": "M"},
                            {"station_train_code": "C2001", "train_date": compact, "seat_type_code": "9"},
                            {"station_train_code": "C2003", "train_date": compact, "seat_type_code": "O"},
                            {"station_train_code": "C2003", "train_date": compact, "seat_type_code": "M"},
                        ],
                    },
                })
            if url.endswith("/otn/afterNate/confirmHB"):
                return _json_resp({"status": True, "data": {"flag": True}})
            if url.endswith("/otn/afterNate/queryQueue"):
                return _json_resp({"status": True, "data": {"flag": True, "status": "1", "reserve_no": "HB99"}})
            raise AssertionError(url)

        client.session.post.side_effect = fake_post

        @contextmanager
        def fake_authed(_uid):
            yield client

        with patch.object(candidate_purchase, "_stations_map", return_value={"北京南": "VNP", "天津": "TJP"}), \
                patch.object(login_service, "authed_session", side_effect=fake_authed), \
                patch.object(login_service, "check_session_with_recovery", return_value=True), \
                patch.object(order_history, "candidate_block_reason", return_value=None), \
                patch.object(order_history, "watch_payments"), \
                patch.object(trip_guard, "check_route", side_effect=AssertionError("try_book_for_route 已有完整核对，不应重复查单")), \
                patch("app.notifier.push"):
            res = candidate_purchase.try_book_for_route(uid, route, target_date)

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["train_no"], "C2001/C2003")
        submit_entry = next(item for item in captured if item[0].endswith("/afterNate/submitOrderRequest"))
        self.assertEqual(
            submit_entry[1]["secretList"],
            "SEC_2001#O|SEC_2001#M|SEC_2001#9|SEC_2003#O|SEC_2003#M|",
        )
        # 校验分步超时：提交前短超时，最终 confirmHB 保持 10s 充足读超时。
        self.assertEqual(submit_entry[2], (1.5, 3.5))
        confirm_entry = next(item for item in captured if item[0].endswith("/afterNate/confirmHB"))
        self.assertEqual(confirm_entry[2], (2.5, 10.0))

    def test_candidate_plan_builder_dedups_and_caps_at_60(self):
        tickets = [{"station_train_code": f"G{i}", "secret_str": f"S{i}"} for i in range(40)]
        plans = candidate_purchase._build_candidate_plans(tickets, ["O", "M", "O"])
        self.assertEqual(len(plans), candidate_purchase.MAX_CANDIDATE_PLANS)
        self.assertEqual(len({(t["station_train_code"], c) for t, c in plans}), 60)

    def test_persisted_fastest_ip_reused_across_process_and_pinned_before_check_session(self):
        uid = "u-ip-pin"
        cache_path = config.user_runtime_dir(uid) / "fast_ip_cache.json"
        sale_query._remember_fastest_ip("kyfw.12306.cn", "192.0.2.7", cache_path=cache_path, rtt_ms=18.5)

        # 模拟父进程冷内存缓存：清空进程内 _fast_ip_cache，仅保留子进程落盘的 fast_ip_cache.json。
        sale_query._fast_ip_cache.clear()

        real_session = requests.Session()
        self.addCleanup(real_session.close)
        real_session.trust_env = False
        client = SimpleNamespace(session=real_session, cfg=SimpleNamespace(request_timeout_seconds=10))
        events: list[str] = []

        orig_pin = sale_query.pin_session_to_fastest_ip

        def spy_pin(*args, **kwargs):
            ok = orig_pin(*args, **kwargs)
            adapter = real_session.adapters.get("https://kyfw.12306.cn")
            events.append(f"pin:{getattr(adapter, 'target_ip', None)}")
            return ok

        def spy_check(c, u):
            adapter = c.session.adapters.get("https://kyfw.12306.cn")
            events.append(f"check:{getattr(adapter, 'target_ip', None)}")
            return False

        route = {"name": "r1", "from": "北京南", "to": "天津", "trains": ["C2001"], "passengers": ["张三"]}
        with patch.object(candidate_purchase, "_stations_map", return_value={"北京南": "VNP", "天津": "TJP"}), \
                patch.object(login_service, "authed_session", return_value=nullcontext(client)), \
                patch.object(sale_query, "pin_session_to_fastest_ip", side_effect=spy_pin), \
                patch.object(login_service, "check_session_with_recovery", side_effect=spy_check), \
                patch.object(login_service, "mark_business_failed"), \
                patch.object(sale_query.QueryNodePool, "start_warmup", side_effect=AssertionError("命中磁盘缓存不应重新测速")):
            res = candidate_purchase._submit_for_route(uid, route, "2026-12-30", dry_run=True)

        self.assertEqual(res["step"], "auth")
        self.assertEqual(events, ["pin:192.0.2.7", "check:192.0.2.7"])

    def test_newer_disk_cache_overrides_older_in_memory_ip(self):
        uid = "u-ip-newer"
        cache_path = config.user_runtime_dir(uid) / "fast_ip_cache.json"
        old_wall = time.time() - 120
        sale_query._fast_ip_cache["kyfw.12306.cn"] = ("10.0.0.1", time.monotonic(), old_wall)
        sale_query._write_fast_ip_disk_cache(cache_path, "kyfw.12306.cn", "10.0.0.9", rtt_ms=14.0)
        self.assertEqual(sale_query._cached_fastest_ip("kyfw.12306.cn", cache_path=cache_path), "10.0.0.9")


class NodePoolFailoverAndRotationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache_path = Path(self._tmp.name) / "fast_ip_cache.json"
        p_cache = patch.dict(sale_query._fast_ip_cache, {}, clear=True)
        p_cache.start()
        self.addCleanup(p_cache.stop)

    def test_next_nodes_keeps_at_least_two_fast_nodes_and_separates_booking_ip_when_3_fast(self):
        session = requests.Session()
        self.addCleanup(session.close)
        pool = sale_query.QueryNodePool(session, "https://kyfw.12306.cn/otn/leftTicket/init")
        n1 = sale_query.QueryNode(ip="10.0.0.1", rtt_ms=15.0, session=MagicMock())
        n2 = sale_query.QueryNode(ip="10.0.0.2", rtt_ms=25.0, session=MagicMock())
        pool._nodes = [n1, n2]
        # 15ms 与 25ms（差 10ms）绝不坍缩成单 IP，两轮轮流命中 2 个快节点。
        first_round = [n.ip for n in pool.next_nodes()]
        second_round = [n.ip for n in pool.next_nodes()]
        self.assertEqual(first_round, ["10.0.0.1", "10.0.0.2"])
        self.assertEqual(second_round, ["10.0.0.2", "10.0.0.1"])

        # 3 个快节点且主通道绑定 10.0.0.1 时，查票优先在 10.0.0.2 / 10.0.0.3 间轮询，10.0.0.1 退居备选以防限流。
        n3 = sale_query.QueryNode(ip="10.0.0.3", rtt_ms=28.0, session=MagicMock())
        pool._nodes = [n1, n2, n3]
        pool.register_booking_session(session, "https://kyfw.12306.cn/otn/leftTicket/init", "10.0.0.1")
        r1 = [n.ip for n in pool.next_nodes()]
        r2 = [n.ip for n in pool.next_nodes()]
        self.assertEqual(r1[:2], ["10.0.0.2", "10.0.0.3"])
        self.assertEqual(r1[2], "10.0.0.1")
        self.assertEqual(r2[:2], ["10.0.0.3", "10.0.0.2"])
        self.assertEqual(r2[2], "10.0.0.1")
        pool.close()

    def test_retire_invalidates_cache_and_repins_or_unpins_booking_session(self):
        session = requests.Session()
        self.addCleanup(session.close)
        session.trust_env = False
        url = "https://kyfw.12306.cn/otn/leftTicket/init"
        pool = sale_query.QueryNodePool(session, url, cache_path=self.cache_path)
        n1 = sale_query.QueryNode(ip="192.0.2.1", rtt_ms=15.0, session=MagicMock())
        n2 = sale_query.QueryNode(ip="192.0.2.2", rtt_ms=22.0, session=MagicMock())
        pool._nodes = [n1, n2]
        sale_query._remember_fastest_ip("kyfw.12306.cn", n1.ip, cache_path=self.cache_path)
        sale_query.pin_session_to_node(session, url, n1.ip, cache_path=self.cache_path)
        pool.register_booking_session(session, url, n1.ip)

        # 淘汰主通道 IP 后：缓存和主通道自动切到备选健康节点 192.0.2.2。
        pool.retire(n1)
        self.assertEqual(sale_query._cached_fastest_ip("kyfw.12306.cn", cache_path=self.cache_path), "192.0.2.2")
        self.assertEqual(session.adapters["https://kyfw.12306.cn"].target_ip, "192.0.2.2")

        # 再淘汰最后一个节点后：缓存彻底清空且主通道解绑回退默认解析。
        pool.retire(n2)
        self.assertIsNone(sale_query._cached_fastest_ip("kyfw.12306.cn", cache_path=self.cache_path))
        self.assertFalse(self.cache_path.exists())
        self.assertTrue(session.adapters["https://kyfw.12306.cn"]._unpinned)
        pool.close()

    def test_pinned_adapter_unpins_and_clears_cache_on_http_403_502_and_waf_html_but_allows_initdc_html(self):
        host = "kyfw.12306.cn"
        ip = "192.0.2.9"

        for label, url, status, ctype, body, should_unpin in (
            ("http_403", f"https://{host}/otn/confirmPassenger/checkOrderInfo", 403, "text/html", b"Forbidden", True),
            ("http_502", f"https://{host}/otn/leftTicket/submitOrderRequest", 502, "text/html", b"Bad Gateway", True),
            ("waf_html", f"https://{host}/otn/confirmPassenger/checkOrderInfo", 200, "text/html; charset=utf-8", "<html>您的操作频率过快</html>".encode(), True),
            ("initDc_html_ok", f"https://{host}/otn/confirmPassenger/initDc", 200, "text/html; charset=utf-8", b"<html>var globalRepeatSubmitToken='abc';</html>", False),
        ):
            with self.subTest(label=label):
                sale_query._remember_fastest_ip(host, ip, cache_path=self.cache_path)
                adapter = sale_query.PinnedHostAdapter(host, ip, unpin_on_error=True, cache_path=self.cache_path)
                req = requests.Request("POST", url).prepare()
                resp = requests.Response()
                resp.url = url
                resp.status_code = status
                resp.headers["Content-Type"] = ctype
                resp._content = body
                with patch.object(requests.adapters.HTTPAdapter, "send", return_value=resp) as super_send:
                    returned = adapter.send(req, timeout=10)
                self.assertIs(returned, resp)
                self.assertEqual(super_send.call_count, 1)
                self.assertEqual(adapter._unpinned, should_unpin)
                if should_unpin:
                    self.assertIsNone(sale_query._cached_fastest_ip(host, cache_path=self.cache_path))
                else:
                    self.assertEqual(sale_query._cached_fastest_ip(host, cache_path=self.cache_path), ip)
                # 确认 pre-confirm 步骤自动应用了拆分超时 (1.5, 3.5)。
                self.assertEqual(super_send.call_args.kwargs["timeout"], (1.5, 3.5))

    def test_wait_fastest_returns_without_blocking_on_slow_straggler(self):
        session = requests.Session()
        self.addCleanup(session.close)
        session.trust_env = False
        pool = sale_query.QueryNodePool(session, "https://kyfw.12306.cn/otn/leftTicket/init")
        release_slow = threading.Event()

        def fake_warm(host, ip):
            if ip == "10.0.0.99":
                release_slow.wait(2.0)
                return
            node = sale_query.QueryNode(ip=ip, rtt_ms=18.0, session=MagicMock())
            with pool._lock:
                pool._nodes.append(node)
                pool._first_ready.set()

        with patch.object(pool, "_resolve_ips", return_value=["10.0.0.1", "10.0.0.99"]), \
                patch.object(pool, "_warm_single_node", side_effect=fake_warm):
            started = time.perf_counter()
            pool.start_warmup()
            best = pool.wait_fastest(timeout=1.5)
            elapsed = time.perf_counter() - started
        release_slow.set()
        pool.close()
        self.assertIsNotNone(best)
        self.assertEqual(best.ip, "10.0.0.1")
        self.assertLess(elapsed, 0.35)

    def test_warm_single_node_measures_warm_head_rtt_not_cold_get(self):
        session = requests.Session()
        self.addCleanup(session.close)
        session.trust_env = False
        url = "https://kyfw.12306.cn/otn/leftTicket/init"
        pool = sale_query.QueryNodePool(session, url, cache_path=self.cache_path)

        fake_node_session = MagicMock(spec=requests.Session)
        fake_node_session.headers = {}
        fake_node_session.proxies = {}
        fake_node_session.get.return_value = SimpleNamespace(status_code=200)
        fake_node_session.head.return_value = SimpleNamespace(status_code=200)

        # GET 耗时 180ms（含冷 TLS），随后温 HEAD 耗时 16ms；应记录温 RTT 16ms 而非 180ms。
        perf_ticks = iter([10.0, 10.180, 10.181, 10.197])
        with patch.object(sale_query.requests, "Session", return_value=fake_node_session), \
                patch.object(sale_query.time, "perf_counter", side_effect=lambda: next(perf_ticks)):
            pool._warm_single_node("kyfw.12306.cn", "192.0.2.7")

        best = pool.fastest_node()
        self.assertIsNotNone(best)
        self.assertEqual(best.ip, "192.0.2.7")
        self.assertAlmostEqual(best.rtt_ms, 16.0, delta=0.5)
        self.assertEqual(sale_query._cached_fastest_ip("kyfw.12306.cn", cache_path=self.cache_path), "192.0.2.7")
        pool.close()


class NTPAndWarmupLeadTests(unittest.TestCase):
    def test_ntp_3_sample_median_filters_outlier_and_http_date_fallback(self):
        s_low = sale_query.ClockSample("ntp.example", 100.0, 1.0, 0.010, 0.02)
        s_mid = sale_query.ClockSample("ntp.example", 100.0, 1.1, 0.050, 0.02)
        s_spike = sale_query.ClockSample("ntp.example", 100.0, 1.2, 0.900, 0.05)
        with patch.object(sale_query, "_TIME_SERVERS", ("ntp.example",)), \
                patch.object(sale_query, "_sample_clock", side_effect=[s_spike, s_low, s_mid]):
            chosen = sale_query.read_network_time(samples=3, fallback_url=None)
        self.assertEqual(chosen, s_mid)

        # 所有 NTP 不可用时，回退到本地模拟 HTTP Date 头。
        fixed_ts = 1_800_000_500.0

        class DateHandler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.send_response_only(200, "OK")
                self.send_header("Date", formatdate(fixed_ts, usegmt=True))
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), DateHandler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/otn/leftTicket/init"
                with patch.object(sale_query, "_TIME_SERVERS", ("ntp.down",)), \
                        patch.object(sale_query, "_sample_clock", side_effect=OSError("udp blocked")):
                    sample = sale_query.read_network_time(samples=3, fallback_url=url)
            finally:
                server.shutdown()
                worker.join()
        self.assertIsNotNone(sample)
        self.assertEqual(sample.server, "http:127.0.0.1")
        self.assertAlmostEqual(sample.timestamp, fixed_ts, delta=1.5)

    def test_pre_query_lead_caps_at_60ms_and_applies_at_opening(self):
        pool = SimpleNamespace(fastest_node=lambda: SimpleNamespace(rtt_ms=40.0))
        self.assertAlmostEqual(sale_query.compute_pre_query_lead(pool), 0.02, places=4)
        slow_pool = SimpleNamespace(fastest_node=lambda: SimpleNamespace(rtt_ms=180.0))
        self.assertAlmostEqual(sale_query.compute_pre_query_lead(slow_pool), 0.06, places=4)


class AdaptivePollingAndMultiPassengerStockTests(unittest.TestCase):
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

    def test_adaptive_order_wait_sleep_and_split_timeouts_in_patched_client(self):
        runner = self._make_runner("wait_timeout")
        runner.cfg.order_wait_attempts = 7
        runner.cfg.order_wait_interval_seconds = 1.5
        sleeps: list[float] = []

        with patch.object(self.main_module, "load_config", return_value=runner.cfg), \
                patch.object(self.main_module, "TicketRunner", return_value=runner), \
                patch.object(self.main_module, "configure_logging"), \
                patch.object(self.runner_module.time, "sleep", side_effect=sleeps.append), \
                self.assertLogs(level="INFO"):
            rc = self.main_module.main(["--config", str(runner.cfg.config_path)])

        self.assertEqual(rc, 2)
        self.assertEqual(sleeps, [0.35, 0.35, 0.5, 0.5, 1.0, 1.0, 1.5])
        # 验证 client.py 分步超时：submitOrderRequest=(1.5,3.5)，confirmSingleForQueue=(2.5,10.0)。
        submit_call = self._calls(runner, "submitOrderRequest")[0]
        confirm_call = self._calls(runner, "confirmSingleForQueue")[0]
        self.assertEqual(submit_call.kwargs["timeout"], (1.5, 3.5))
        self.assertEqual(confirm_call.kwargs["timeout"], (2.5, 10.0))

    def test_multi_passenger_skips_train_with_insufficient_numeric_stock(self):
        runner = self._make_runner()
        runner.cfg.passenger_names = ["甲", "乙"]
        tickets = [
            {
                "station_train_code": "G1", "from_station_telecode": "AAA", "to_station_telecode": "BBB",
                "can_buy": True, "seats": {"edz": "1"},
            },
            {
                "station_train_code": "G2", "from_station_telecode": "AAA", "to_station_telecode": "BBB",
                "can_buy": True, "seats": {"edz": "2"},
            },
            {
                "station_train_code": "G3", "from_station_telecode": "AAA", "to_station_telecode": "BBB",
                "can_buy": True, "seats": {"edz": "有"},
            },
        ]
        runner.cfg.preferred_trains = ["G1", "G2", "G3"]
        runner.preferred_order = {"G1": 0, "G2": 1, "G3": 2}
        # 1. patched TicketRunner 直接跳过仅剩 1 张票的 G1，优先选中 G2 与 G3。
        cands = runner._find_candidates(tickets)
        self.assertEqual([c["ticket"]["station_train_code"] for c in cands], ["G2", "G3"])

        # 2. ProtectedRunner 同样跳过仅剩 1 张票的 G1。
        runner.__class__ = guarded_runner.protected_runner(type(runner), self.uid, self.route["name"])
        cands_guarded = runner._find_candidates(tickets)
        self.assertEqual([c["ticket"]["station_train_code"] for c in cands_guarded], ["G2", "G3"])

    def test_fairticket_config_sets_reduced_order_wait_cap(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "user_runtime_dir", return_value=Path(tmp)):
            path = fairticket_config.render(
                user_id="u-cfg",
                name="commute",
                from_station="北京南",
                to_station="天津",
                train_date=(date.today() + timedelta(days=5)).isoformat(),
                passengers=["测试人"],
                trains=["C2001"],
                grab_tunings=True,
            )
            text = path.read_text(encoding="utf-8")
        self.assertIn("ORDER_WAIT_INTERVAL_SECONDS = 1.5", text)


if __name__ == "__main__":
    unittest.main()
