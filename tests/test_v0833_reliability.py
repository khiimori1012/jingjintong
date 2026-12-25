"""v0.8.33 可靠性、订单保护与调度优化回归测试（全离线，禁止外网）。"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import time
import unittest
from collections import deque
from contextlib import ExitStack, nullcontext
from datetime import date, datetime, timedelta
from email.message import Message
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import (
    calendar_overrides,
    candidate_history,
    config as cfg,
    grab_history,
    grab_runner,
    jingjin_catalog,
    login_service,
    notifier,
    order_history,
    order_query_diagnostics,
    payment_reminder,
    presale,
    route_watch,
    routes_store,
    sale_time,
    scheduling,
    train_query,
    trip_guard,
    whitelist_store,
)
from app.store import JSONStore

ACCEPTED = {"event": "test", "subscribed": True, "results": {"serverchan": True}}
REJECTED = {"event": "test", "subscribed": True, "results": {"serverchan": False}}


class _MockRailAdapter(requests.adapters.BaseAdapter):
    def __init__(self):
        self.queue = deque()
        self.calls: list[tuple[str, dict | str | None]] = []

    def add(self, step: str, body, status: int = 200, **headers):
        self.queue.append((step, body, status, headers))

    def send(self, request, **kwargs):
        path = urlsplit(request.url).path
        step = path.rsplit("/", 1)[-1]
        self.calls.append((path, request.body))
        if not self.queue:
            raise AssertionError(f"unexpected request: {request.method} {path}")
        expected, body, status, headers = self.queue.popleft()
        if step != expected:
            raise AssertionError(f"expected {expected}, got {step} ({path})")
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
            for item in (set_cookies if isinstance(set_cookies, (list, tuple)) else [set_cookies]):
                msg["Set-Cookie"] = item
        resp.raw = SimpleNamespace(_original_response=SimpleNamespace(msg=msg))
        requests.cookies.extract_cookies_to_jar(resp.cookies, request, resp.raw)
        return resp

    def close(self):
        pass


class _IsolatedBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)
        self._stack.enter_context(patch.object(cfg, "DATA_DIR", self.root / "data"))
        self._stack.enter_context(patch.object(cfg, "USERS_DIR", self.root / "data" / "users"))
        self._stack.enter_context(patch.object(cfg, "RUNTIME_USERS_DIR", self.root / "runtime" / "users"))
        self._stack.enter_context(patch.object(cfg, "LOG_USERS_DIR", self.root / "logs" / "users"))
        self._stack.enter_context(patch.dict(order_history._cache_stores, {}, clear=True))
        self._stack.enter_context(patch.dict(order_history._user_states, {}, clear=True))
        self._stack.enter_context(patch.dict(trip_guard._stores, {}, clear=True))
        self._stack.enter_context(patch.dict(candidate_history._stores, {}, clear=True))
        self._stack.enter_context(patch.dict(payment_reminder._stores, {}, clear=True))
        self._stack.enter_context(patch.dict(grab_history._stores, {}, clear=True))
        self._stack.enter_context(patch.dict(routes_store._stores, {}, clear=True))
        self._no_net_patch = patch.object(
            requests.sessions.Session, "request", side_effect=AssertionError("禁止真实网络")
        )
        self._no_net_patch.start()
        self.addCleanup(self._no_net_patch.stop)
        self.uid = "rel-user"
        self.addCleanup(login_service.forget_state, self.uid)
        login_service.forget_state(self.uid)

    def _fresh(self, tickets=None, **kw):
        t = list(tickets or [])
        return {
            "tickets": t,
            "fresh_tickets": t,
            "from_cache": False,
            "partial": False,
            "guard_complete": True,
            "warnings": [],
            **kw,
        }


class Item1UncertainCandidateTrackingTests(_IsolatedBase):
    def setUp(self):
        super().setUp()
        self.target = (date.today() + timedelta(days=5)).isoformat()
        self.route = {
            "name": "home-hb",
            "mode": "holiday",
            "direction": "home",
            "from": "北京南",
            "to": "天津",
            "trains": ["C2595", "C2597"],
            "passengers": ["张三"],
            "enabled": True,
        }

    def test_uncertain_candidate_submission_tracks_payment_and_fulfillment_while_ignoring_manual(self):
        # 模拟 confirmHB / queryQueue 超时或无单号回执：只留下了 trip_guard.pending_submission(kind="candidate")
        trip_guard.begin_confirmation(self.uid, self.route, self.target, "candidate")
        tool_cand = {
            "order_no": "HB_TOOL_001",
            "date": self.target,
            "train_code": "C2595",
            "from_station": "北京南",
            "to_station": "天津",
            "departure_time": "18:00",
            "passenger_name": "张三",
            "status": "候补·待支付",
            "is_candidate": True,
            "is_pending": True,
            "requires_payment": True,
            "candidate_stage": "payment",
            "candidate_outcome": None,
        }
        manual_cand = {
            "order_no": "HB_MANUAL_999",
            "date": self.target,
            "train_code": "G888",
            "from_station": "北京南",
            "to_station": "杭州东",
            "departure_time": "10:00",
            "passenger_name": "张三",
            "status": "候补·待支付",
            "is_candidate": True,
            "is_pending": True,
            "requires_payment": True,
            "candidate_stage": "payment",
            "candidate_outcome": None,
        }

        with patch.object(notifier, "skip_reason", return_value=None), \
                patch.object(notifier, "push", return_value=dict(ACCEPTED)) as push:
            # 1. observe_orders 尚未跑完前，_process_pending_orders 也能通过 pending_submission 唯一识别工具候补
            order_history._process_pending_orders(self.uid, [tool_cand, manual_cand])
            self.assertEqual(push.call_count, 1)
            self.assertEqual(push.call_args.args[1], "payment_pending")
            self.assertIn("HB_TOOL_001", push.call_args.args[3])
            self.assertEqual([r["order_id"] for r in payment_reminder.list_items(self.uid)], ["HB_TOOL_001"])

            # 2. observe_orders 持久化 confirmed_candidate_orders 并清除 pending_submission
            trip_guard.observe_orders(self.uid, self._fresh([tool_cand, manual_cand]))
            snap = trip_guard.snapshot(self.uid)
            self.assertNotIn("pending_submission", snap)
            self.assertIn("HB_TOOL_001", snap.get("confirmed_candidate_orders", []))
            self.assertNotIn("HB_MANUAL_999", snap.get("confirmed_candidate_orders", []))

            # 3. 随后兑现：即使 candidate_history 中没有该 order_no，依然只给工具候补发 candidate_success
            push.reset_mock()
            done_tool = {**tool_cand, "is_pending": False, "requires_payment": False,
                         "candidate_stage": "processed", "candidate_outcome": "fulfilled", "status": "候补·已兑现"}
            done_manual = {**manual_cand, "is_pending": False, "requires_payment": False,
                           "candidate_stage": "processed", "candidate_outcome": "fulfilled", "status": "候补·已兑现"}
            order_history._process_candidate_changes(self.uid, [tool_cand, manual_cand], [done_tool, done_manual])
            self.assertEqual(push.call_count, 1)
            self.assertEqual(push.call_args.args[1], "candidate_success")
            self.assertIn("HB_TOOL_001", push.call_args.args[3])

    def test_direct_to_processed_tool_candidate_emits_once_and_never_for_manual(self):
        now_iso = datetime.now().isoformat(timespec="seconds")
        candidate_history.record(
            user_id=self.uid,
            route=self.route,
            target_date=self.target,
            started_at=now_iso,
            finished_at=now_iso,
            result={"ok": True, "step": "queryQueue", "msg": "ok", "order_no": "HB_FAST_1", "train_no": "C2595"},
            trigger="after_grab_failed",
            dry_run=False,
        )
        candidate_history.record(
            user_id=self.uid,
            route=self.route,
            target_date=self.target,
            started_at=now_iso,
            finished_at=now_iso,
            result={"ok": True, "step": "queryQueue", "msg": "ok", "order_no": "HB_FAST_END", "train_no": "C2597"},
            trigger="after_grab_failed",
            dry_run=False,
        )
        fast_ok = {
            "order_no": "HB_FAST_1", "date": self.target, "train_code": "C2595",
            "passenger_name": "张三", "is_candidate": True, "is_pending": False,
            "candidate_stage": "processed", "candidate_outcome": "fulfilled", "status": "候补·已兑现",
        }
        fast_end = {
            "order_no": "HB_FAST_END", "date": self.target, "train_code": "C2597",
            "passenger_name": "张三", "is_candidate": True, "is_pending": False,
            "candidate_stage": "processed", "candidate_outcome": "ended", "status": "候补·已过期",
        }
        manual_done = {
            "order_no": "HB_MANUAL_DONE", "date": self.target, "train_code": "C2595",
            "passenger_name": "张三", "is_candidate": True, "is_pending": False,
            "candidate_stage": "processed", "candidate_outcome": "fulfilled", "status": "候补·已兑现",
        }

        with patch.object(notifier, "skip_reason", return_value=None), \
                patch.object(notifier, "push", return_value=dict(ACCEPTED)) as push:
            # 缓存中从未出现过 waiting/payment（before=[]），直接出现 processed -> 各发一次，手动单不发
            order_history._process_candidate_changes(self.uid, [], [fast_ok, fast_end, manual_done])
            events = sorted((c.args[1], c.args[3].splitlines()[0]) for c in push.call_args_list)
            self.assertEqual(events, [
                ("candidate_ended", "候补订单号：HB_FAST_END"),
                ("candidate_success", "候补订单号：HB_FAST_1"),
            ])

            # 再次刷新（无论 before 为空或包含 processed）绝不重复推送
            push.reset_mock()
            order_history._process_candidate_changes(self.uid, [fast_ok, fast_end], [fast_ok, fast_end])
            order_history._process_candidate_changes(self.uid, [], [fast_ok, fast_end])
            push.assert_not_called()


class Item2PartialRefundRescheduleAndFulfilledCandidateTests(_IsolatedBase):
    def setUp(self):
        super().setUp()
        self.day = date.today()
        self.target = (self.day + timedelta(days=3)).isoformat()
        self.cities = {s: c for c, names in trip_guard.CITY_STATIONS.items() for s in names.split()}
        self._stack.enter_context(patch.object(trip_guard, "station_cities", return_value=self.cities))
        self._stack.enter_context(patch.object(calendar_overrides, "get_for", return_value=None))

    def _raw_order(self, seq: str, ticket_specs: list[tuple[str, str, str]]) -> dict:
        return {
            "sequence_no": seq,
            "order_date": f"{self.day.isoformat()} 10:00:00",
            "tickets": [
                {
                    "stationTrainDTO": {
                        "station_train_code": train_code,
                        "from_station_name": "北京南",
                        "to_station_name": "天津",
                        "start_train_date_page": f"{self.target} 09:00",
                    },
                    "passengerDTO": {"passenger_name": passenger},
                    "ticketStatusDTO": {"ticket_status_name": status},
                }
                for train_code, passenger, status in ticket_specs
            ],
        }

    def test_partial_refund_and_reschedule_same_sequence_no_supplement_h_per_ticket(self):
        # 1. 同单号两人：张三退票（进 H），李四保留（在 G）
        t_zhang = {
            "order_no": "EA100", "date": self.target, "train_code": "C2001",
            "from_station": "北京南", "to_station": "天津", "departure_time": "09:00",
            "duration": "00:30", "passenger_name": "张三", "status": "已支付", "is_pending": False,
        }
        t_li = {**t_zhang, "passenger_name": "李四"}
        trip_guard.observe_orders(self.uid, self._fresh([t_zhang, t_li]))

        g_order = self._raw_order("EA100", [("C2001", "李四", "已支付")])
        h_order = self._raw_order("EA100", [("C2001", "张三", "已退票"), ("C2001", "李四", "已支付")])

        client = MagicMock()
        client.cfg.request_timeout_seconds = 5
        h_calls = []

        def fake_post(url, data=None, **kwargs):
            if "queryMyOrder" in url and (data or {}).get("query_where") == "H":
                h_calls.append(data)
                r = MagicMock()
                r.raise_for_status.return_value = None
                r.json.return_value = {"status": True, "data": {"OrderDTODataList": [h_order]}}
                return r
            raise AssertionError(f"unexpected {url}")

        client.session.post.side_effect = fake_post
        start = self.day - timedelta(days=1)
        end = self.day + timedelta(days=10)
        merged_raw = order_history._supplement_historical_orders(client, self.uid, [g_order], [], start, end)
        self.assertEqual(len(h_calls), 1)
        norm = order_history._normalize_history(merged_raw)
        self.assertTrue(order_history._guard_rows_complete(merged_raw, [], norm, []))
        # 李四不重复，张三从 H 补齐为已退票
        self.assertEqual(len(norm), 2)
        by_pax = {t["passenger_name"]: t["status"] for t in norm}
        self.assertEqual(by_pax, {"李四": "已支付", "张三": "已退票"})

        route_zhang = {"name": "r-z", "from": "北京南", "to": "天津", "trains": ["C2009"],
                       "passengers": ["张三"], "enabled": True}
        route_li = {**route_zhang, "name": "r-l", "trains": ["C2001"], "passengers": ["李四"]}
        self.assertEqual(trip_guard.check_route(self.uid, route_zhang, self.target, result=self._fresh(norm))["state"], "allow")
        self.assertEqual(trip_guard.check_route(self.uid, route_li, self.target, result=self._fresh(norm))["code"], "same_train")

        # 2. 改签同单号：原 C2001（进 H 已改签）+ 新 C2009（在 G 改签票）
        uid2 = "rel-reschedule"
        t_old = {**t_zhang, "order_no": "EA200", "train_code": "C2001"}
        trip_guard.observe_orders(uid2, self._fresh([t_old]))
        g_new = self._raw_order("EA200", [("C2009", "张三", "改签票")])
        h_old = self._raw_order("EA200", [("C2001", "张三", "已改签")])
        h_calls.clear()
        client.session.post.side_effect = lambda url, data=None, **kw: SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"status": True, "data": {"OrderDTODataList": [h_old]}},
        )
        merged_resched = order_history._supplement_historical_orders(client, uid2, [g_new], [], start, end)
        norm2 = order_history._normalize_history(merged_resched)
        self.assertEqual({(t["train_code"], t["status"]) for t in norm2}, {("C2009", "改签票"), ("C2001", "已改签")})
        # 原 C2001 已被明确标识已改签（不再 order_missing）；C2009 仍正常保护
        trip_guard.observe_orders(uid2, self._fresh(norm2))
        seen2 = list(trip_guard.snapshot(uid2)["seen"].values())
        self.assertTrue(all(not t.get("missing") for t in seen2))

    def test_fulfilled_then_refunded_candidate_resolves_and_supplement_passes_user_id(self):
        cand_fulfilled = {
            "order_no": "HB500", "date": self.target, "train_code": "C2005",
            "from_station": "北京南", "to_station": "天津", "departure_time": "09:00",
            "passenger_name": "张三", "status": "候补·已兑现（车票状态见普通订单）",
            "is_candidate": True, "is_pending": False,
            "candidate_stage": "processed", "candidate_outcome": "fulfilled",
        }
        # 1. 未查到普通票时仍 fail-closed hold(order_unknown)
        trip_guard.observe_orders(self.uid, self._fresh([cand_fulfilled]))
        route = {"name": "r1", "from": "北京南", "to": "天津", "trains": ["C2009"],
                 "passengers": ["张三"], "enabled": True}
        self.assertEqual(
            trip_guard.check_route(self.uid, route, self.target, result=self._fresh([cand_fulfilled]))["code"],
            "order_unknown",
        )

        # 2. supplement_guard_result 传入 user_id（触发订单登录恢复）并补查 H 拿到对应已退票普通票
        self._no_net_patch.stop()
        cookie_path = cfg.user_session_cookies_file(self.uid)
        cookie_path.parent.mkdir(parents=True, exist_ok=True)
        sess = requests.Session()
        self.addCleanup(sess.close)
        sess.trust_env = False
        rail = _MockRailAdapter()
        sess.mount("https://", rail)
        sess.cookies.set("uamtk", "saved-uamtk", domain="kyfw.12306.cn", path="/")
        client = login_service.SessionClient(
            SimpleNamespace(session_file=cookie_path, request_timeout_seconds=2), session=sess
        )
        client.save_cookies()

        h_refunded = self._raw_order("EA500", [("C2005", "张三", "已退票")])
        # 首次 H 查单 302 跳登录页 -> 因传入了 user_id，自动换票恢复并重试成功
        rail.add("queryMyOrder", b"", 302, Location="/otn/login/init")
        rail.add("init", b"<html>login</html>", **{"Content-Type": "text/html"})
        rail.add("checkUser", {"status": True, "data": {"flag": False}})
        rail.add("uamtk", {"result_code": 0, "newapptk": "tk-new"})
        rail.add("uamauthclient", {"result_code": 0}, **{"Set-Cookie": "tk=recovered; Path=/otn"})
        rail.add("checkUser", {"status": True, "data": {"flag": True}})
        rail.add("queryMyOrder", {"status": True, "data": {"OrderDTODataList": [h_refunded]}})

        start = self.day - timedelta(days=1)
        end = self.day + timedelta(days=10)
        res = self._fresh([cand_fulfilled])
        with self.assertLogs("train.orders", "WARNING"):
            full = order_history.supplement_guard_result(client, self.uid, res, start, end)
        self.assertFalse(rail.queue)
        self.assertTrue(client.recovered_login)

        decision = trip_guard.check_route(self.uid, route, self.target, result=full)
        self.assertEqual(decision["state"], "allow", decision)
        seen = trip_guard.snapshot(self.uid)["seen"]
        self.assertTrue(seen[trip_guard.ticket_key(cand_fulfilled)]["resolved_to_ticket"])


class Item3RaceFreeLogoutTests(_IsolatedBase):
    def test_logout_waits_for_inflight_call_lock_cancels_scan_and_prevents_resurrection(self):
        cookie_path = login_service.session_cookies_path(self.uid)
        cookie_path.parent.mkdir(parents=True, exist_ok=True)
        cookie_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

        scan_cancel = threading.Event()
        with login_service._states_lock:
            login_service._user_scan_workers[self.uid] = scan_cancel
            login_service._state_for(self.uid).update(
                in_progress=True, uuid="u-scan", last_business_ok_at="2026-12-23T10:00:00"
            )

        in_call = threading.Event()
        release_call = threading.Event()
        logout_done = threading.Event()

        def inflight_authed_work():
            with login_service._12306_call_lock(self.uid):
                in_call.set()
                release_call.wait(timeout=3)
                # 模拟在退出锁之前保存 cookie
                cookie_path.write_text("# refreshed-by-inflight\n", encoding="utf-8")

        t_call = threading.Thread(target=inflight_authed_work, daemon=True)
        t_call.start()
        self.assertTrue(in_call.wait(timeout=2))

        def do_logout():
            login_service.logout(self.uid)
            logout_done.set()

        t_logout = threading.Thread(target=do_logout, daemon=True)
        t_logout.start()
        # 扫码取消信号应立刻触发，但 logout 应等待 in-flight 12306 调用释放锁后再删文件
        self.assertTrue(scan_cancel.wait(timeout=2))
        self.assertFalse(logout_done.wait(timeout=0.1))

        release_call.set()
        t_call.join(timeout=2)
        t_logout.join(timeout=2)
        self.assertTrue(logout_done.is_set())
        self.assertFalse(cookie_path.exists())
        self.assertNotIn(self.uid, login_service._login_states)
        self.assertFalse(login_service.is_logged_in(self.uid))
        # 文件不存在时再次调用 logout 也不报错（missing_ok=True）
        login_service.logout(self.uid)


class Item4BatchWritesAndLoggedOutPauseTests(_IsolatedBase):
    def test_refresh_plans_batches_into_single_atomic_write(self):
        today = date.today()
        routes = [
            {"name": f"route-{i}", "from": "北京南", "to": "天津", "mode": "daily",
             "trains": ["C2595"], "passengers": ["张三"], "enabled": True}
            for i in range(5)
        ]
        tickets = [
            {"order_no": f"E{i}", "date": (today + timedelta(days=i + 1)).isoformat(),
             "train_code": "G1", "from_station": "北京南", "to_station": "杭州东",
             "departure_time": "10:00", "duration": "05:00", "passenger_name": "张三",
             "status": "已支付", "is_pending": False}
            for i in range(6)
        ]
        cities = {s: c for c, names in trip_guard.CITY_STATIONS.items() for s in names.split()}
        store = trip_guard._store(self.uid)

        with patch.object(routes_store, "list_routes", return_value=routes), \
                patch.object(grab_runner, "scheduled_skip_reason", return_value=None), \
                patch.object(calendar_overrides, "get_for", return_value=None), \
                patch.object(trip_guard, "station_cities", return_value=cities), \
                patch.object(presale, "advance_days", return_value=14), \
                patch.object(presale, "latest_sale_date", return_value=today + timedelta(days=14)), \
                patch.object(store, "write", wraps=store.write) as write_spy:
            trip_guard.refresh_plans(self.uid, self._fresh(tickets))

        # 5 条路线 × ~10 个目标日 = ~50 次 check，但整轮仅 1 次磁盘原子写
        self.assertEqual(write_spy.call_count, 1)
        checks = trip_guard.snapshot(self.uid)["checks"]
        self.assertGreaterEqual(len(checks), 30)

    def test_confirmed_logout_pauses_polling_until_cookie_changes_and_preserves_0800_flush(self):
        cookie_path = login_service.session_cookies_path(self.uid)
        cookie_path.parent.mkdir(parents=True, exist_ok=True)
        cookie_path.write_text("# Netscape HTTP Cookie File\n.12306.cn\tTRUE\t/\tFALSE\t0\tuamtk\tDEAD1\n", encoding="utf-8")

        class FakeClock(datetime):
            current = datetime(2026, 12, 23, 23, 30, 0)

            @classmethod
            def now(cls, tz=None):
                return cls.current

        # 23:30 掉线（夜间免打扰拦下推送，notified=False）
        with patch.object(login_service, "datetime", FakeClock), \
                patch.object(notifier, "push", return_value={"event": "login", "subscribed": True, "results": {}}), \
                patch.object(notifier, "skip_reason", return_value=None):
            login_service.mark_business_failed(self.uid, "checkUser=False", confirmed=True)
        self.assertTrue(login_service.is_confirmed_logged_out(self.uid))
        self.assertFalse(login_service.business_failed_state(self.uid)["notified"])

        with patch.object(order_history, "datetime", FakeClock), \
                patch.object(login_service, "datetime", FakeClock), \
                patch.object(whitelist_store, "all_user_ids", return_value=[self.uid]), \
                patch.object(payment_reminder, "list_items", return_value=[]), \
                patch.object(order_history, "_send_saved_candidate_notices") as cand_send, \
                patch.object(order_history, "auto_refresh_one") as full_refresh, \
                patch.object(order_history, "night_order_keepalive_one") as night_refresh, \
                patch.object(notifier, "skip_reason", return_value=None), \
                patch.object(notifier, "push", return_value=dict(ACCEPTED)) as push:
            # 夜间 23:30 与 03:00：0 次 12306 轮询，仍处理已保存的候补通知
            order_history.auto_refresh_due()
            FakeClock.current = datetime(2026, 12, 24, 3, 0, 0)
            order_history.auto_refresh_due()
            full_refresh.assert_not_called()
            night_refresh.assert_not_called()
            push.assert_not_called()
            self.assertEqual(cand_send.call_count, 2)

            # 08:00 独立补发任务把夜间免打扰暂缓的首次掉线通知发出，不碰 12306
            FakeClock.current = datetime(2026, 12, 24, 8, 0, 0)
            scheduling._flush_pending_logout_notices(now=FakeClock.current)
            self.assertEqual(push.call_count, 1)
            self.assertEqual(push.call_args.args[1], "login")
            self.assertTrue(login_service.business_failed_state(self.uid)["notified"])

            # 08:05 / 09:00 后台轮询继续暂停（0 次 12306 请求，0 次重复推）
            FakeClock.current = datetime(2026, 12, 24, 8, 5, 0)
            order_history.auto_refresh_due()
            FakeClock.current = datetime(2026, 12, 24, 9, 0, 0)
            order_history.auto_refresh_due()
            full_refresh.assert_not_called()
            self.assertEqual(push.call_count, 1)

            # 24h 后（次日 10:00）每日重提醒仍正常工作
            with patch.object(scheduling.rs, "list_routes", return_value=[]):
                scheduling._login_renotify_all(now=datetime(2026, 12, 25, 10, 0, 0))
            self.assertEqual(push.call_count, 2)

            # 重新扫码更新 cookie 后，轮询立刻恢复
            cookie_path.write_text("# Netscape HTTP Cookie File\n.12306.cn\tTRUE\t/\tFALSE\t0\tuamtk\tFRESH2\n", encoding="utf-8")
            self.assertFalse(login_service.is_confirmed_logged_out(self.uid))
            full_refresh.return_value = "ok"
            FakeClock.current = datetime(2026, 12, 25, 10, 5, 0)
            counts = order_history.auto_refresh_due()
            self.assertEqual(counts["ok"], 1)
            full_refresh.assert_called_once_with(self.uid)


class Item5BackupTrainScheduleHandlingTests(_IsolatedBase):
    def setUp(self):
        super().setUp()
        self.target = (date.today() + timedelta(days=5)).isoformat()
        self.cities = {s: c for c, names in trip_guard.CITY_STATIONS.items() for s in names.split()}
        self._stack.enter_context(patch.object(trip_guard, "station_cities", return_value=self.cities))
        self._stack.enter_context(patch.object(calendar_overrides, "get_for", return_value=None))
        self.route = {
            "name": "commute",
            "mode": "daily",
            "from": "北京南",
            "to": "天津",
            "trains": ["C2001", "C2003"],
            "passengers": ["张三"],
            "enabled": True,
        }
        self.existing_morning = {
            "order_no": "E_AM", "date": self.target, "train_code": "C2002",
            "from_station": "天津", "to_station": "北京南",
            "departure_time": "08:00", "duration": "00:30",
            "passenger_name": "张三", "status": "已支付", "is_pending": False,
        }

    def test_clean_timetable_with_one_non_running_backup_evaluates_running_trains(self):
        # C2003 当天不开行，但 C2001 正常开行且 18:00 发车与早班 08:00 返京无冲突 -> allow
        with patch.object(train_query, "list_trains", return_value={"trains": [
            {"train_no": "C2001", "from_station": "北京南", "to_station": "天津",
             "from_time": "18:00", "to_time": "18:30", "duration": "00:30"},
        ]}):
            d = trip_guard.check_route(self.uid, self.route, self.target, result=self._fresh([self.existing_morning]))
        self.assertEqual(d["state"], "allow", d)

        # 若实际开行的 C2001 与早班车冲突（08:40 发车，≤60 分钟）-> skip(near_departure)
        with patch.object(train_query, "list_trains", return_value={"trains": [
            {"train_no": "C2001", "from_station": "北京南", "to_station": "天津",
             "from_time": "08:40", "to_time": "09:10", "duration": "00:30"},
        ]}):
            d2 = trip_guard.check_route(self.uid, self.route, self.target, result=self._fresh([self.existing_morning]))
        self.assertEqual(d2["code"], "near_departure")

    def test_query_failure_or_zero_running_backups_stays_fail_closed_hold(self):
        # 1. list_trains 抛异常 -> fail-closed hold(schedule_unknown)
        with patch.object(train_query, "list_trains", side_effect=RuntimeError("12306 timeout")):
            d_err = trip_guard.check_route(self.uid, self.route, self.target, result=self._fresh([self.existing_morning]))
        self.assertEqual(d_err["state"], "hold")
        self.assertEqual(d_err["code"], "schedule_unknown")

        # 2. list_trains 成功但 0 趟备选车次当天开行 -> fail-closed hold(schedule_unknown)
        with patch.object(train_query, "list_trains", return_value={"trains": [
            {"train_no": "C9999", "from_station": "北京南", "to_station": "天津",
             "from_time": "18:00", "to_time": "18:30", "duration": "00:30"},
        ]}):
            d_zero = trip_guard.check_route(self.uid, self.route, self.target, result=self._fresh([self.existing_morning]))
        self.assertEqual(d_zero["state"], "hold")
        self.assertEqual(d_zero["code"], "schedule_unknown")


class Item6MorningRetryNotificationsAndDiagnosticsTests(_IsolatedBase):
    def test_morning_retries_registered_at_0730_0830_and_only_run_needed_modules(self):
        with patch.object(presale, "needs_refresh", return_value=False), \
                patch.object(jingjin_catalog, "needs_refresh", return_value=False), \
                patch.object(sale_time, "needs_refresh", return_value=False), \
                patch.object(route_watch, "needs_refresh", return_value=False), \
                patch.object(scheduling.scheduler, "add_job") as add_job:
            scheduling.start_jingjin_catalog_refresh()

        job_triggers = {c.kwargs["id"]: str(c.kwargs["trigger"]) for c in add_job.call_args_list}
        self.assertIn("jingjin_catalog_refresh_retry_0730", job_triggers)
        self.assertIn("jingjin_catalog_refresh_retry_0830", job_triggers)
        self.assertIn("jingjin_catalog_refresh", job_triggers)
        self.assertIn("hour='7'", job_triggers["jingjin_catalog_refresh_retry_0730"])
        self.assertIn("minute='30'", job_triggers["jingjin_catalog_refresh_retry_0730"])
        self.assertIn("hour='8'", job_triggers["jingjin_catalog_refresh_retry_0830"])
        self.assertIn("minute='30'", job_triggers["jingjin_catalog_refresh_retry_0830"])
        # 最后一个注册的是 07:00 主任务，保持向后兼容
        self.assertEqual(add_job.call_args.kwargs["id"], "jingjin_catalog_refresh")

        # only_needed=True 时，仅补刷 needs_refresh()==True 的模块（此处仅 sale_time）
        with patch.object(presale, "needs_refresh", return_value=False), \
                patch.object(jingjin_catalog, "needs_refresh", return_value=False), \
                patch.object(sale_time, "needs_refresh", return_value=True), \
                patch.object(route_watch, "needs_refresh", return_value=False), \
                patch.object(presale, "refresh") as p_ref, \
                patch.object(jingjin_catalog, "refresh") as j_ref, \
                patch.object(scheduling, "refresh_sale_times_and_routes", return_value={"fetched": 1}) as s_ref, \
                patch.object(route_watch, "refresh") as r_ref:
            res = scheduling.refresh_morning_ticket_data_retry()
        p_ref.assert_not_called()
        j_ref.assert_not_called()
        r_ref.assert_not_called()
        s_ref.assert_called_once()
        self.assertEqual(list(res.keys()), ["sale_times"])

    def test_sale_time_refresh_excludes_disabled_and_expired_routes(self):
        today = date.today()
        past_day = (today - timedelta(days=5)).isoformat()
        future_day = (today + timedelta(days=20)).isoformat()
        routes = [
            {"name": "active", "enabled": True, "mode": "daily", "from": "上海虹桥", "expires_at": future_day},
            {"name": "disabled", "enabled": False, "mode": "daily", "from": "已停用站"},
            {"name": "expired-daily", "enabled": True, "mode": "daily", "from": "已过期站", "expires_at": past_day},
            {"name": "expired-oneshot", "enabled": True, "mode": "oneshot", "from": "过期临时站",
             "expires_at": (today + timedelta(days=2)).isoformat()},
        ]
        with patch.object(jingjin_catalog, "station_lists", return_value=(["北京南"], ["天津"])), \
                patch.object(whitelist_store, "all_user_ids", return_value=[self.uid]), \
                patch.object(routes_store, "list_routes", return_value=routes), \
                patch.object(presale, "advance_days", return_value=14), \
                patch.object(sale_time, "update_from_12306", return_value={"changed": []}) as update, \
                patch.object(routes_store, "sync_station_sale_times", return_value={}):
            scheduling.refresh_sale_times_and_routes()
        stations_passed = update.call_args.args[0]
        self.assertEqual(stations_passed, {"北京南", "天津", "上海虹桥"})

    def test_serverchan_send_retries_transient_network_errors_only_and_hides_key(self):
        secret = "SCT-SUPER-SECRET-KEY"
        ok_resp = lambda: io.BytesIO(json.dumps({"code": 0, "data": {"errno": 0}}).encode())

        # 1. 瞬时 URLError -> 重试后成功
        with patch.object(notifier.time, "sleep") as sleep_mock, \
                patch.object(notifier.urllib.request, "urlopen", side_effect=[URLError("reset"), ok_resp()]) as uo, \
                self.assertLogs("train.notify", "WARNING") as logs:
            self.assertTrue(notifier._serverchan_send({"serverchan_key": secret}, "t", "b"))
        self.assertEqual(uo.call_count, 2)
        self.assertEqual(sleep_mock.call_count, 1)
        self.assertNotIn(secret, "\n".join(logs.output))

        # 2. HTTP 502 -> 重试后成功
        err502 = HTTPError(f"https://sctapi.ftqq.com/{secret}.send", 502, "bad gw", {}, None)
        with patch.object(notifier.time, "sleep") as sleep_mock, \
                patch.object(notifier.urllib.request, "urlopen", side_effect=[err502, ok_resp()]) as uo, \
                self.assertLogs("train.notify", "WARNING") as logs:
            self.assertTrue(notifier._serverchan_send({"serverchan_key": secret}, "t", "b"))
        self.assertEqual(uo.call_count, 2)
        self.assertNotIn(secret, "\n".join(logs.output))

        # 3. HTTP 429（非 5xx）-> 不重试，立刻返回 False
        err429 = HTTPError(f"https://sctapi.ftqq.com/{secret}.send", 429, "limit", {}, None)
        with patch.object(notifier.time, "sleep") as sleep_mock, \
                patch.object(notifier.urllib.request, "urlopen", side_effect=err429) as uo, \
                self.assertLogs("train.notify", "WARNING"):
            self.assertFalse(notifier._serverchan_send({"serverchan_key": secret}, "t", "b"))
        self.assertEqual(uo.call_count, 1)
        sleep_mock.assert_not_called()

    def test_route_watch_retries_failed_push_without_committing_state(self):
        store = JSONStore(self.root / "route_watch.json", default={"items": {}})
        today = date.today()
        route = {"name": "home", "enabled": True, "mode": "daily", "direction": "home",
                 "from": "北京南", "to": "滨海", "trains": ["C2595"], "schedule": {"C2595": "19:15"}}
        rows = [{"train_no": "C2595", "from_station": "北京南", "to_station": "滨海",
                 "from_time": "19:30", "to_time": "20:25"}]

        class _FakeSession:
            headers = {}
            def get(self, *a, **kw):
                return SimpleNamespace(raise_for_status=lambda: None)

        with patch.object(route_watch, "_store", store), \
                patch.object(whitelist_store, "all_user_ids", return_value=[self.uid]), \
                patch.object(routes_store, "list_routes", return_value=[route]), \
                patch.object(grab_history, "list_in_range", return_value=[]), \
                patch.object(grab_runner, "scheduled_skip_reason", return_value=None), \
                patch.object(jingjin_catalog, "_query", return_value=rows), \
                patch.object(notifier, "skip_reason", return_value=None), \
                patch.object(notifier, "push", side_effect=[dict(REJECTED), dict(ACCEPTED)]) as push:
            # 第一次推送失败：不落盘 problem，且 updated_at 不更新 -> needs_refresh() 仍为 True
            res1 = route_watch.refresh(session=_FakeSession(), today=today)
            self.assertEqual(res1["alerts"], 0)
            self.assertTrue(route_watch.needs_refresh(today))

            # 第二次重试推送成功：落盘 problem 且 updated_at 标记为今天 -> needs_refresh() 为 False
            res2 = route_watch.refresh(session=_FakeSession(), today=today)
            self.assertEqual(res2["alerts"], 1)
            self.assertFalse(route_watch.needs_refresh(today))
            self.assertEqual(push.call_count, 2)

            # 第三次刷新：已确认送达，不再重复推送
            res3 = route_watch.refresh(session=_FakeSession(), today=today)
            self.assertEqual(res3["alerts"], 0)
            self.assertEqual(push.call_count, 2)

    def test_network_fail_retries_until_accepted_and_uses_real_elapsed_minutes(self):
        class FakeClock(datetime):
            current = datetime(2026, 12, 23, 12, 0, 0)

            @classmethod
            def now(cls, tz=None):
                return cls.current

        with patch.object(order_history, "datetime", FakeClock), \
                patch.object(notifier, "skip_reason", return_value=None), \
                patch.object(notifier, "push", side_effect=[dict(REJECTED), dict(ACCEPTED)]) as push:
            order_history._record_network_fail(self.uid, "timeout-1")
            FakeClock.current = datetime(2026, 12, 23, 12, 8, 0)
            order_history._record_network_fail(self.uid, "timeout-2")
            FakeClock.current = datetime(2026, 12, 23, 12, 17, 0)
            order_history._record_network_fail(self.uid, "timeout-3")
            # 第 3 次推送被拒 -> notified 仍为 False
            self.assertEqual(push.call_count, 1)
            self.assertIn("约 17 分钟", push.call_args.args[3])
            self.assertNotIn("≈15 分钟", push.call_args.args[3])
            self.assertFalse(order_history._state_for(self.uid).network_state["notified"])

            # 第 4 次失败重推并被接收 -> notified 置为 True，第 5 次不再重复推
            FakeClock.current = datetime(2026, 12, 23, 12, 25, 0)
            order_history._record_network_fail(self.uid, "timeout-4")
            self.assertEqual(push.call_count, 2)
            self.assertIn("约 25 分钟", push.call_args.args[3])
            self.assertTrue(order_history._state_for(self.uid).network_state["notified"])

            order_history._record_network_fail(self.uid, "timeout-5")
            self.assertEqual(push.call_count, 2)

    def test_diagnostics_requires_login_detects_multi_hop_redirect_chain(self):
        # 模拟 requests 已跟随多跳重定向：queryMyOrder -> 302 /otn/login/init -> 302 /otn/view/index.html (200)
        url = "https://kyfw.12306.cn/otn/queryOrder/queryMyOrder"
        hop1 = requests.Response()
        hop1.status_code = 302
        hop1.url = url
        hop1.headers["Location"] = "/otn/login/init"
        hop2 = requests.Response()
        hop2.status_code = 302
        hop2.url = "https://kyfw.12306.cn/otn/login/init"
        hop2.headers["Location"] = "/otn/view/index.html"
        final = requests.Response()
        final.status_code = 200
        final.url = "https://kyfw.12306.cn/otn/view/index.html"
        final.headers["Content-Type"] = "text/html"
        final._content = b"<html>ok</html>"
        final._content_consumed = True
        final.history = [hop1, hop2]

        self.assertFalse(final.is_redirect)
        route = order_query_diagnostics._redirects(final, url)
        self.assertEqual(route["最终页面"], "铁路其他页面")
        self.assertEqual(route["跳转到登录页"], "是")
        self.assertTrue(order_query_diagnostics._requires_login(final, url, route, opening=False))
        # opening=True（入口页暖热）或 >=400 仍不触发
        self.assertFalse(order_query_diagnostics._requires_login(final, url, route, opening=True))
        final.status_code = 502
        self.assertFalse(order_query_diagnostics._requires_login(final, url, route, opening=False))


if __name__ == "__main__":
    unittest.main()
