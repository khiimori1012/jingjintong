import json
import struct
import sys
import threading
import unittest
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import requests

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from app import config, fairticket_config, guarded_runner, sale_query
from test_trial_runner import TicketRunner
from trial_ticket_app import clock, configuration, helpers


def _protected_runner(base):
    with patch.dict(sys.modules, {
        "ticket_app.clock": clock,
        "ticket_app.configuration": configuration,
        "ticket_app.helpers": helpers,
    }):
        return guarded_runner.protected_runner(base, "test", "test")


class NetworkTimeTests(unittest.TestCase):
    def test_fractional_time_is_kept_and_mismatched_reply_is_ignored(self):
        local = 1_800_000_000.8
        sock = MagicMock()
        sock.__enter__.return_value = sock

        def reply(_):
            packet = bytearray(48)
            packet[0] = 0x24
            packet[1] = 2
            packet[24:32] = sock.send.call_args.args[0][40:48]
            for start, value in ((32, local + 0.146), (40, local + 0.147)):
                seconds = int(value)
                struct.pack_into("!II", packet, start, seconds + 2_208_988_800,
                                 int((value - seconds) * 2**32))
            return bytes(packet)

        sock.recv.side_effect = reply
        with patch.object(sale_query.socket, "socket", return_value=sock), \
                patch.object(sale_query.time, "time", return_value=local), \
                patch.object(sale_query.time, "perf_counter", side_effect=[5, 5.021, 5, 5.021]):
            sample = sale_query._sample_clock("time.example")
            self.assertAlmostEqual(sample.offset, 0.136, places=5)
            self.assertAlmostEqual(sample.round_trip, 0.02, places=5)
            self.assertAlmostEqual(sample.timestamp, local + 0.157, places=5)
            sock.recv.side_effect = lambda size: reply(size)[:24] + bytes(8) + reply(size)[32:]
            self.assertIsNone(sale_query._sample_clock("time.example"))

    def test_timeout_uses_second_time_source(self):
        s1 = sale_query.ClockSample("second.example", 100.5, 10, 0.12, 0.02)
        s2 = sale_query.ClockSample("second.example", 100.6, 10.1, 0.14, 0.02)
        s3 = sale_query.ClockSample("second.example", 100.7, 10.2, 0.10, 0.02)
        with patch.object(sale_query, "_TIME_SERVERS", ("first.example", "second.example")), \
                patch.object(sale_query, "_sample_clock", side_effect=[TimeoutError(), s1, s2, s3]) as probe:
            self.assertEqual(sale_query.read_network_time(), s1)
        self.assertEqual(
            [call.args[0] for call in probe.call_args_list],
            ["first.example", "second.example", "second.example", "second.example"],
        )


class ScheduledStartTests(unittest.TestCase):
    def test_first_query_waits_for_opening_and_warmup_is_optional(self):
        runner_cls = _protected_runner(TicketRunner)
        target = datetime(2026, 11, 24, 16, 15)
        for remaining in (10, 0.2, -1):
            with self.subTest(remaining=remaining):
                runner = object.__new__(runner_cls)
                runner.cfg = SimpleNamespace(start_at="16:15:00", pre_query_seconds=0)
                current = target - timedelta(seconds=remaining)

                def sleep_until(when):
                    nonlocal current
                    current = max(current, when)

                runner.clock = SimpleNamespace(now=lambda: current, sleep_until=Mock(side_effect=sleep_until))
                runner.client = SimpleNamespace(session=object())
                warm_times = []
                keepalive_times = []
                with patch.object(sale_query, "record_queries") as record, \
                        patch.object(sale_query, "prepare_connection", side_effect=lambda *_: warm_times.append(current)), \
                        patch.object(sale_query, "keepalive_connection", side_effect=lambda *_: keepalive_times.append(current)):
                    runner._wait_for_query_start(target)
                record.assert_called_once()
                self.assertEqual(warm_times, [target - timedelta(seconds=5)] if remaining == 10 else [])
                self.assertEqual(keepalive_times, [target - timedelta(seconds=0.8)] if remaining == 10 else [])
                self.assertEqual(current, target if remaining >= 0 else target + timedelta(seconds=1))

    def test_scheduled_runner_uses_network_time_and_can_fall_back(self):
        class Base:
            client = SimpleNamespace(session=None)

            def __init__(self, cfg):
                self.cfg = cfg
                self.clock = SimpleNamespace(sync=lambda: None, offset_seconds=0.25)

            def _resolve_target_start(self):
                return datetime.now() + timedelta(minutes=5)

            def run(self):
                self.clock.sync()
                return self.clock.offset_seconds

        runner_cls = _protected_runner(Base)
        config_args = dict(user_id="test", name="test", from_station="天津", to_station="北京南",
                           train_date=(datetime.now() + timedelta(days=5)).strftime("%Y-%m-%d"),
                           passengers=["测试人"], trains=["C2004"], grab_tunings=True)
        with TemporaryDirectory() as directory, patch.object(config, "user_runtime_dir", return_value=Path(directory)):
            cfg = configuration.load_config(fairticket_config.render(
                **config_args, start_at="16:15:00", pre_query_seconds=0.0,
            ))
            immediate = configuration.load_config(fairticket_config.render(
                **config_args, start_at="2026-11-24 16:15:05",
            ))
        sample = sale_query.ClockSample("time.example", 100.5, 10, 0.136, 0.02)
        with patch.object(sale_query, "read_network_time", side_effect=[sample, None]) as read_time:
            self.assertEqual(runner_cls(cfg).run(), 0.136)
            self.assertEqual(runner_cls(cfg).run(), 0)
            self.assertEqual(runner_cls(immediate).run(), 0.25)
        self.assertEqual(read_time.call_count, 2)


class QueryTests(unittest.TestCase):
    def test_slow_warmup_does_not_block_first_query(self):
        entered = threading.Event()
        ready = threading.Event()
        finished = threading.Event()

        def slow_warmup(*_):
            entered.set()
            ready.wait(1)
            finished.set()

        with patch.object(sale_query, "_warm_connection", side_effect=slow_warmup):
            try:
                sale_query.prepare_connection(None, "https://example.com")
                self.assertTrue(entered.wait(1))
                self.assertFalse(finished.is_set())
            finally:
                ready.set()
                self.assertTrue(finished.wait(1))

    def test_warmup_reuses_connection_without_sending_account_cookie(self):
        calls = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def answer(self):
                calls.append((self.command, self.client_address, self.headers.get("Cookie")))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_HEAD = answer
            do_GET = answer

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/otn/leftTicket/init"
                with requests.Session() as session:
                    session.trust_env = False
                    session.cookies["test_login"] = "private"
                    with self.assertLogs(level="INFO"):
                        sale_query._warm_connection(session, url)
                    reply = session.get(url, timeout=1)
                self.assertEqual(reply.status_code, 200)
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual([(method, cookie) for method, _, cookie in calls],
                         [("HEAD", None), ("GET", "test_login=private")])
        self.assertEqual(calls[0][1], calls[1][1])

    def test_query_log_has_times_and_exact_segment_without_booking_data(self):
        session = requests.Session()
        self.addCleanup(session.close)
        session.send = Mock(side_effect=[requests.ConnectTimeout("private"), SimpleNamespace(status_code=200)])
        original_send = session.send
        rows = [
            {"station_train_code": "C2004", "from_station_telecode": "TJP", "to_station_telecode": "VNP",
             "can_buy": True, "seats": {"edz": "无"}, "secret_str": "private"},
            {"station_train_code": "C2004", "from_station_telecode": "WWP", "to_station_telecode": "VNP",
             "can_buy": True, "seats": {"edz": "11"}},
            {"station_train_code": "C2206", "from_station_telecode": "WWP", "to_station_telecode": "VNP",
             "can_buy": True, "seats": {"edz": "11"}},
        ]

        def query_tickets(*_):
            for endpoint in ("queryG", "query"):
                request = requests.Request("GET", f"https://example.com/otn/leftTicket/{endpoint}?token=private")
                try:
                    session.send(request.prepare())
                except requests.ConnectTimeout:
                    continue
            return rows

        cfg = SimpleNamespace(preferred_trains=["C2004", "C2206", "C2008"], seat_types=["二等座"])
        client = SimpleNamespace(session=session, cfg=cfg, query_tickets=query_tickets)
        times = [datetime(2026, 11, 24, 16, 15, 0, microsecond) for microsecond in (1000, 25000, 39700)]
        sale_query.record_queries(client, SimpleNamespace(now=Mock(side_effect=times)),
                                  {"二等座": SimpleNamespace(stock_key="edz")})
        with self.assertLogs(level="INFO") as entries:
            self.assertIs(client.query_tickets("TJP", "VNP"), rows)
        self.assertIs(session.send, original_send)
        self.assertNotIn("private", entries.output[0])
        timing, targets = entries.output[0].split("请求=", 1)[1].split("，目标车次=", 1)
        timing = json.loads(timing)
        self.assertEqual(timing[0]["请求异常"], "ConnectTimeout")
        self.assertEqual(timing[0]["发出"], "2026-11-24T16:15:00.001")
        self.assertEqual(timing[1]["回包"], "2026-11-24T16:15:00.039")
        self.assertEqual(json.loads(targets), {
            "C2004": [{"可订标志": True, "二等座": "无"}],
            "C2206": "仅返回其他站段",
            "C2008": "未返回车次",
        })


class MultiNodeAndBurstTests(unittest.TestCase):
    def test_pinned_host_adapter_rewrites_ip_and_keeps_tls_hostname(self):
        adapter = sale_query.PinnedHostAdapter("kyfw.12306.cn", "192.0.2.61")
        captured = {}

        class FakePoolManager:
            def connection_from_host(self, **kwargs):
                captured.update(kwargs)
                return "pinned-pool"

        adapter.poolmanager = FakePoolManager()
        req = requests.Request("GET", "https://kyfw.12306.cn/otn/leftTicket/queryG").prepare()
        conn = adapter.get_connection_with_tls_context(req, verify=True, proxies={})
        self.assertEqual(conn, "pinned-pool")
        self.assertEqual(req.headers.get("Host"), "kyfw.12306.cn")
        self.assertEqual(captured["host"], "192.0.2.61")
        self.assertEqual(captured["pool_kwargs"]["server_hostname"], "kyfw.12306.cn")
        self.assertEqual(captured["pool_kwargs"]["assert_hostname"], "kyfw.12306.cn")

        # 配置代理时走父类默认逻辑，不做 IP 改写。
        proxy_req = requests.Request("GET", "https://kyfw.12306.cn/otn/leftTicket/queryG").prepare()
        with patch.object(requests.adapters.HTTPAdapter, "get_connection_with_tls_context",
                          return_value="proxy-pool") as super_get:
            self.assertEqual(
                adapter.get_connection_with_tls_context(
                    proxy_req, verify=True, proxies={"https": "http://127.0.0.1:7890"}
                ),
                "proxy-pool",
            )
            super_get.assert_called_once()

    def test_node_pool_round_robins_and_fails_over_without_touching_account_cookies(self):
        main_session = requests.Session()
        self.addCleanup(main_session.close)
        main_session.cookies["JSESSIONID"] = "account-secret-cookie"

        node1_session = MagicMock()
        node2_session = MagicMock()
        row_ok = "|".join([""] * 33)
        row_parts = row_ok.split("|")
        row_parts[0], row_parts[3], row_parts[6], row_parts[7], row_parts[11], row_parts[30] = (
            "secret-1", "C2004", "TJP", "VNP", "Y", "有"
        )
        ok_payload = {"status": True, "data": {"result": ["|".join(row_parts)], "map": {"TJP": "天津", "VNP": "北京南"}}}

        def make_resp(payload, status_code=200):
            r = MagicMock()
            r.status_code = status_code
            r.json.return_value = payload
            return r

        node1_session.get.side_effect = [make_resp(ok_payload), requests.ConnectTimeout("node1 down")]
        node2_session.get.side_effect = [make_resp(ok_payload), make_resp(ok_payload)]

        pool = sale_query.QueryNodePool(main_session, "https://kyfw.12306.cn/otn/leftTicket/init")
        node1 = sale_query.QueryNode(ip="10.0.0.1", rtt_ms=15.0, session=node1_session)
        node2 = sale_query.QueryNode(ip="10.0.0.2", rtt_ms=20.0, session=node2_session)
        pool._nodes = [node1, node2]

        fallback_calls = []

        def fallback_query(from_code, to_code):
            fallback_calls.append((from_code, to_code))
            return []

        def parse_tickets(results, station_map):
            out = []
            for raw in results:
                parts = raw.split("|")
                out.append({
                    "station_train_code": parts[3],
                    "from_station_telecode": parts[6],
                    "to_station_telecode": parts[7],
                    "can_buy": parts[11] == "Y",
                    "seats": {"edz": parts[30]},
                })
            return out

        cfg = SimpleNamespace(
            train_date="2026-12-15",
            purpose_codes="ADULT",
            preferred_trains=["C2004"],
            seat_types=["二等座"],
            perf_log=False,
        )
        client = SimpleNamespace(
            session=main_session,
            cfg=cfg,
            query_tickets=fallback_query,
            _parse_tickets=parse_tickets,
        )
        now_dt = datetime(2026, 12, 2, 16, 15, 0, 1000)
        sale_query.record_queries(
            client,
            SimpleNamespace(now=lambda: now_dt),
            {"二等座": SimpleNamespace(stock_key="edz")},
            pool,
        )

        with self.assertLogs(level="INFO") as logs:
            r1 = client.query_tickets("TJP", "VNP")
            r2 = client.query_tickets("TJP", "VNP")
            # 第3轮先轮到 node1，node1 超时后自动淘汰并同轮切到 node2 成功。
            r3 = client.query_tickets("TJP", "VNP")

        self.assertEqual(len(r1), 1)
        self.assertEqual(len(r2), 1)
        self.assertEqual(len(r3), 1)
        self.assertEqual(fallback_calls, [])
        self.assertEqual(node1_session.get.call_count, 2)
        self.assertEqual(node2_session.get.call_count, 2)
        node1_session.close.assert_called_once()
        self.assertEqual(main_session.cookies.get("JSESSIONID"), "account-secret-cookie")
        log_text = "\n".join(logs.output)
        self.assertIn('"节点":"10.0.0.1"', log_text)
        self.assertIn('"节点":"10.0.0.2"', log_text)
        self.assertNotIn("account-secret-cookie", log_text)
        pool.close()
        node2_session.close.assert_called_once()

    def test_burst_query_interval_steps_down_across_opening_windows(self):
        runner_cls = _protected_runner(TicketRunner)
        runner = object.__new__(runner_cls)
        runner.cfg = SimpleNamespace(
            auto_submit=False,
            pre_query_seconds=0.0,
            hot_window_seconds=5.0,
            hot_query_interval_seconds=0.25,
            query_interval_seconds=0.6,
        )
        target = datetime(2026, 12, 2, 16, 15, 0)
        for offset_sec, expected in ((0.0, 0.09), (2.4, 0.09), (3.0, 0.25), (5.5, 0.6)):
            with self.subTest(offset_sec=offset_sec):
                runner.clock = SimpleNamespace(now=lambda off=offset_sec: target + timedelta(seconds=off))
                self.assertAlmostEqual(runner._current_query_interval(target), expected, places=4)

    def test_node_pool_excludes_slow_node_from_active_rotation_but_keeps_failover(self):
        main_session = requests.Session()
        self.addCleanup(main_session.close)
        fast_session = MagicMock()
        slow_session = MagicMock()
        row_parts = [""] * 33
        row_parts[0], row_parts[3], row_parts[6], row_parts[7], row_parts[11], row_parts[30] = (
            "secret-1", "G6475", "VNP", "FHP", "Y", "有"
        )
        ok_payload = {"status": True, "data": {"result": ["|".join(row_parts)], "map": {"VNP": "北京南", "FHP": "滨海"}}}

        def make_resp():
            r = MagicMock()
            r.status_code = 200
            r.json.return_value = ok_payload
            return r

        fast_session.get.side_effect = [
            make_resp(),
            make_resp(),
            make_resp(),
            requests.ConnectTimeout("fast node transient timeout"),
        ]
        slow_session.get.side_effect = [make_resp()]

        pool = sale_query.QueryNodePool(main_session, "https://kyfw.12306.cn/otn/leftTicket/init")
        fast_node = sale_query.QueryNode(ip="192.0.2.7", rtt_ms=15.0, session=fast_session)
        slow_node = sale_query.QueryNode(ip="198.51.100.124", rtt_ms=190.0, session=slow_session)
        pool._nodes = [fast_node, slow_node]

        client = SimpleNamespace(
            session=main_session,
            cfg=SimpleNamespace(
                train_date="2026-12-31",
                purpose_codes="ADULT",
                preferred_trains=["G6475"],
                seat_types=["二等座"],
                perf_log=False,
            ),
            query_tickets=lambda *_: [],
            _parse_tickets=lambda results, _map: [{
                "station_train_code": r.split("|")[3],
                "from_station_telecode": r.split("|")[6],
                "to_station_telecode": r.split("|")[7],
                "can_buy": True,
                "seats": {"edz": r.split("|")[30]},
            } for r in results],
        )
        sale_query.record_queries(
            client,
            SimpleNamespace(now=lambda: datetime(2026, 12, 17, 12, 45, 0, 1000)),
            {"二等座": SimpleNamespace(stock_key="edz")},
            pool,
        )
        with self.assertLogs(level="INFO"):
            for _ in range(3):
                self.assertEqual(len(client.query_tickets("VNP", "FHP")), 1)
            # 前 3 轮只走 15ms 快线，绝不把正常查票切到 190ms 慢线
            self.assertEqual(fast_session.get.call_count, 3)
            self.assertEqual(slow_session.get.call_count, 0)
            # 第 4 轮快线异常时当轮无缝切到热备慢线
            self.assertEqual(len(client.query_tickets("VNP", "FHP")), 1)
            self.assertEqual(slow_session.get.call_count, 1)
        pool.close()

    def test_prepare_connection_pins_main_session_and_unpins_on_error_without_hidden_retry(self):
        main_session = requests.Session()
        self.addCleanup(main_session.close)
        main_session.trust_env = False
        pool = sale_query.QueryNodePool(main_session, "https://kyfw.12306.cn/otn/leftTicket/init")
        pool._started = True
        pool._nodes = [
            sale_query.QueryNode(ip="192.0.2.7", rtt_ms=15.0, session=MagicMock()),
            sale_query.QueryNode(ip="198.51.100.124", rtt_ms=190.0, session=MagicMock()),
        ]
        pool._warmup_done.set()

        warmed = threading.Event()
        with patch.object(sale_query, "_warm_connection", side_effect=lambda *_: warmed.set()):
            sale_query.prepare_connection(main_session, "https://kyfw.12306.cn/otn/leftTicket/init", pool)
            self.assertTrue(warmed.wait(1.0))

        adapter = main_session.adapters["https://kyfw.12306.cn"]
        self.assertIsInstance(adapter, sale_query.PinnedHostAdapter)
        self.assertEqual(adapter.target_ip, "192.0.2.7")
        self.assertTrue(adapter.unpin_on_error)

        req = requests.Request("POST", "https://kyfw.12306.cn/otn/confirmPassenger/confirmSingleForQueue").prepare()
        with patch.object(requests.adapters.HTTPAdapter, "send", side_effect=requests.ConnectTimeout("node down")) as super_send:
            with self.assertRaises(requests.ConnectTimeout):
                adapter.send(req)
            # 绝不暗中重发 POST 请求，且后续自动解绑回退默认解析
            self.assertEqual(super_send.call_count, 1)
            self.assertTrue(adapter._unpinned)
        pool.close()

    def test_unopened_flip_window_uses_40ms_interval_then_relaxes_once_opened(self):
        runner_cls = _protected_runner(TicketRunner)
        runner = object.__new__(runner_cls)
        runner.cfg = SimpleNamespace(
            auto_submit=False,
            from_station="天津",
            to_station="北京南",
            preferred_trains=["G6504"],
            only_preferred_trains=True,
            pre_query_seconds=0.0,
            hot_window_seconds=5.0,
            hot_query_interval_seconds=0.25,
            query_interval_seconds=0.6,
        )
        runner.preferred_order = {"G6504": 0}
        runner.seat_sequence = [("二等座", SimpleNamespace(stock_key="edz", submit_code="O"))]
        runner.stations = SimpleNamespace(code=lambda name: "TJP" if name == "天津" else "VNP")
        target = datetime(2026, 12, 21, 16, 15, 0)
        runner.clock = SimpleNamespace(now=lambda: target + timedelta(seconds=0.1))

        runner._find_candidates([{
            "station_train_code": "G6504",
            "from_station_telecode": "TJP",
            "to_station_telecode": "VNP",
            "can_buy": False,
            "button_text": "16点15分起售",
            "seats": {"edz": "*"},
        }])
        self.assertAlmostEqual(runner._current_query_interval(target), 0.04, places=4)

        runner.clock = SimpleNamespace(now=lambda: target + timedelta(seconds=2.2))
        self.assertAlmostEqual(runner._current_query_interval(target), 0.09, places=4)

        runner.clock = SimpleNamespace(now=lambda: target + timedelta(seconds=0.3))
        runner._find_candidates([{
            "station_train_code": "G6504",
            "from_station_telecode": "TJP",
            "to_station_telecode": "VNP",
            "can_buy": True,
            "button_text": "预订",
            "seats": {"edz": "无"},
        }])
        self.assertAlmostEqual(runner._current_query_interval(target), 0.09, places=4)

    def test_candidate_runs_before_wechat_push_while_preserving_push_order(self):
        from app import candidate_history, candidate_purchase, grab_history, grab_runner

        timeline = []
        route = {
            "name": "home-1",
            "from": "北京南",
            "to": "滨海",
            "trains": ["G6475"],
            "seats": ["二等座"],
            "use_candidate": True,
        }
        entry = {"id": "g-1", "status": "failed", "dry_run": False, "no_matching_ticket": False}

        def fake_try_book(uid, rt, target_date):
            timeline.append("12306_candidate_submit")
            deferred = getattr(candidate_purchase._deferred_notice_local, "queue", None)
            notice = (uid, "candidate_submitted", f"📝 候补待支付 · {target_date} home-1", "请支付")
            if isinstance(deferred, list):
                deferred.append(notice)
            else:
                grab_runner.notifier.push(*notice)
            return {"ok": True, "step": "queryQueue", "order_no": "HB123", "msg": "ok"}

        def fake_push(uid, event, title, body):
            timeline.append(("push", event, title))
            return {"accepted": True}

        with patch.object(grab_runner.whitelist_store, "get_by_user_id", return_value={"disabled": False}), \
                patch.object(candidate_purchase, "try_book_for_route", side_effect=fake_try_book), \
                patch.object(candidate_history, "record", return_value={"id": "c-1"}), \
                patch.object(grab_history, "attach_candidate_attempt"), \
                patch.object(grab_runner.notifier, "push", side_effect=fake_push):
            grab_runner._notify_grab_result("u-fast", route, "2026-12-31", entry, 1)

        self.assertEqual(timeline[0], "12306_candidate_submit")
        self.assertEqual(timeline[1][1], "failed")
        self.assertEqual(timeline[2][1], "candidate_submitted")
