"""审计与专项优化回归测试（离线隔离运行，不触碰真实目录或外网）。"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from starlette.requests import Request
from starlette.responses import JSONResponse

from app import (
    app_settings,
    booking_session,
    candidate_purchase,
    config as cfg,
    login_service,
    main as main_mod,
    notify_config,
    order_history,
    owner_store,
    payment_reminder,
    preferences,
    trip_guard,
    whitelist_store,
)
from app.routers import notify as notify_router
from app.store import JSONStore


def _json_resp(payload: dict, status_code: int = 200) -> MagicMock:
    r = MagicMock()
    r.status_code = status_code
    r.headers = {"Content-Type": "application/json;charset=UTF-8"}
    r.text = json.dumps(payload, ensure_ascii=False)
    r.json.return_value = payload
    r.raise_for_status.return_value = None
    return r


class IsolatedEnvTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.runtime_dir = self.root / "runtime"
        self.log_dir = self.root / "log"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)

        self._stack = ExitStack()
        self._stack.enter_context(patch.object(cfg, "DATA_DIR", self.data_dir))
        self._stack.enter_context(patch.object(cfg, "USERS_DIR", self.data_dir / "users"))
        self._stack.enter_context(patch.object(cfg, "RUNTIME_USERS_DIR", self.runtime_dir / "users"))
        self._stack.enter_context(patch.object(cfg, "LOG_DIR", self.log_dir))
        self._stack.enter_context(patch.object(cfg, "LOG_USERS_DIR", self.log_dir / "users"))
        self._stack.enter_context(patch.object(cfg, "SESSIONS_FILE", self.data_dir / "sessions.json"))
        self._stack.enter_context(patch.object(cfg, "OWNER_FILE", self.data_dir / "owner.json"))
        self._stack.enter_context(patch.object(cfg, "WHITELIST_FILE", self.data_dir / "whitelist.json"))
        self._stack.enter_context(patch.object(cfg, "APP_SETTINGS_FILE", self.data_dir / "app_settings.json"))

        self._stack.enter_context(patch.object(
            owner_store, "_store",
            JSONStore(self.data_dir / "owner.json", default={"version": 1, "owner_user_id": None, "claimed_at": None, "claimed_by_invite_code": None}),
        ))
        self._stack.enter_context(patch.object(
            whitelist_store, "_store",
            JSONStore(self.data_dir / "whitelist.json", default={"version": 1, "users": []}),
        ))
        self._stack.enter_context(patch.object(
            app_settings, "_store",
            JSONStore(self.data_dir / "app_settings.json", default={"version": 1, "session_idle_seconds": 2592000}),
        ))

        # 清理模块级缓存字典引用，避免跨测试污染
        self._stack.enter_context(patch.dict(order_history._cache_stores, {}, clear=True))
        self._stack.enter_context(patch.dict(order_history._user_states, {}, clear=True))
        self._stack.enter_context(patch.dict(trip_guard._stores, {}, clear=True))
        self._stack.enter_context(patch.dict(preferences._stores, {}, clear=True))
        self._stack.enter_context(patch.dict(notify_config._stores, {}, clear=True))
        self._stack.enter_context(patch.dict(candidate_purchase._attempted_keys, {}, clear=True))

    def tearDown(self) -> None:
        self._stack.close()
        self._tmp.cleanup()


class OrderParsingAndTripGuardTests(IsolatedEnvTestCase):
    def test_nested_pending_tickets_unpacked_and_block_duplicate_purchase(self) -> None:
        uid = "u-pending-nested"
        travel_day = (date.today() + timedelta(days=3)).isoformat()
        pending_raw = [
            {
                "sequence_no": "E888001",
                "order_date": f"{date.today().isoformat()} 12:30:05",
                "tickets": [
                    {
                        "stationTrainDTO": {
                            "station_train_code": "C2001",
                            "from_station_name": "北京南",
                            "to_station_name": "天津",
                            "start_train_date_page": f"{travel_day} 08:30",
                        },
                        "passengerDTO": {"passenger_name": "张三"},
                        "ticketStatusDTO": {
                            "ticket_status_name": "待支付",
                            "seat_type_name": "二等座",
                            "coach_name": "03",
                            "seat_no": "04F号",
                        },
                        "str_ticket_price_page": "54.5",
                    },
                    {
                        "stationTrainDTO": {
                            "station_train_code": "C2001",
                            "from_station_name": "北京南",
                            "to_station_name": "天津",
                            "start_train_date_page": f"{travel_day} 08:30",
                        },
                        "passengerDTO": {"passenger_name": "李四"},
                        "ticketStatusDTO": {
                            "ticket_status_name": "待支付",
                            "seat_type_name": "二等座",
                            "coach_name": "03",
                            "seat_no": "04D号",
                        },
                        "str_ticket_price_page": "54.5",
                    },
                ],
            }
        ]
        norm = order_history._normalize_pending(pending_raw)
        self.assertEqual(len(norm), 2)
        self.assertTrue(order_history._guard_rows_complete([], pending_raw, [], norm))
        self.assertEqual({r["passenger_name"] for r in norm}, {"张三", "李四"})
        self.assertTrue(all(r["is_pending"] and r["order_no"] == "E888001" for r in norm))

        route = {
            "name": "commute-home",
            "direction": "home",
            "from": "北京南",
            "to": "天津",
            "trains": ["C2001"],
            "seats": ["二等座"],
            "passengers": ["李四"],
        }
        guard_result = {
            "tickets": norm,
            "fresh_tickets": norm,
            "guard_complete": True,
            "partial": False,
            "from_cache": False,
        }
        with patch.object(order_history, "query_guard_orders", return_value=guard_result), \
             patch.object(order_history, "supplement_guard_result", side_effect=lambda c, u, r, s, e: r):
            decision = trip_guard.check_route(uid, route, travel_day, client=MagicMock())
        self.assertEqual(decision["state"], "hold")
        self.assertIn("待支付订单", decision["reason"])

        # 读到已支付的对应乘车人票据（哪怕在多人订单第 2 张票里），精准跳过购买；无关乘车人不受阻拦
        paid_norm = [{**r, "is_pending": False, "status": "已支付"} for r in norm]
        paid_guard_result = {**guard_result, "tickets": paid_norm, "fresh_tickets": paid_norm}
        uid_paid = "u-paid-nested"
        with patch.object(order_history, "query_guard_orders", return_value=paid_guard_result), \
             patch.object(order_history, "supplement_guard_result", side_effect=lambda c, u, r, s, e: r):
            d_lisi = trip_guard.check_route(uid_paid, route, travel_day, client=MagicMock())
            d_other = trip_guard.check_route(
                uid_paid, {**route, "passengers": ["赵六"]}, travel_day, client=MagicMock()
            )
        self.assertEqual(d_lisi["state"], "skip")
        self.assertEqual(d_lisi["code"], "same_train")
        self.assertEqual(d_lisi["order_no"], "E888001")
        self.assertEqual(d_other["state"], "allow")

        # 多人同单待支付合并提醒，且能匹配已发起确认但超时中断的程序提交订单
        submit_route = {
            "name": "commute-home-submit",
            "direction": "home",
            "from": "北京南",
            "to": "天津",
            "trains": ["C2001"],
            "seats": ["二等座"],
            "passengers": ["张三", "李四"],
        }
        uid_sub = "u-pending-submit"
        trip_guard.begin_confirmation(uid_sub, submit_route, travel_day, "ordinary")
        trip_guard.observe_orders(uid_sub, guard_result)
        added_calls = []
        with patch.object(payment_reminder, "add", side_effect=lambda *a, **kw: added_calls.append((a, kw))), \
             patch.object(payment_reminder, "tick"), \
             patch("app.notifier.push", return_value={"accepted": True}):
            # 手动下的待支付单绝不发方糖通知或加入付款提醒
            order_history._state_for("u-manual").cold_start_done = True
            order_history._process_pending_orders("u-manual", norm, candidates_complete=True)
            self.assertEqual(len(added_calls), 0)

            # 程序发起确认但超时中断的单子正常合并多人提醒
            order_history._state_for(uid_sub).cold_start_done = True
            order_history._process_pending_orders(uid_sub, norm, candidates_complete=True)
        self.assertEqual(len(added_calls), 1)
        args, kwargs = added_calls[0]
        self.assertEqual(kwargs.get("user_id") or (args[0] if args else None), uid_sub)
        self.assertEqual(kwargs.get("order_id") or (args[1] if len(args) > 1 else None), "E888001")
        self.assertEqual(kwargs["passenger"], "张三、李四")
        self.assertEqual(kwargs["seat_label"], "03车04F号、03车04D号")

    def test_refunded_order_supplemented_via_historical_query_releases_guard(self) -> None:
        uid = "u-refund-h"
        travel_day = (date.today() + timedelta(days=2)).isoformat()
        paid_ticket = {
            "date": travel_day,
            "train_code": "C2005",
            "from_station": "北京南",
            "to_station": "天津",
            "departure_time": "09:00",
            "seat_name": "二等座",
            "seat_label": "02车01A号",
            "passenger_name": "王五",
            "status": "已支付",
            "price": "54.5",
            "order_no": "EA990011",
            "order_date": f"{date.today().isoformat()} 10:00:00",
            "is_pending": False,
        }
        trip_guard.observe_orders(uid, {
            "tickets": [paid_ticket],
            "fresh_tickets": [paid_ticket],
            "guard_complete": True,
            "partial": False,
            "from_cache": False,
        })

        # 随后整单退票：G（未出行）返回空，H（历史订单）返回已退票
        h_raw_order = {
            "sequence_no": "EA990011",
            "order_date": f"{date.today().isoformat()} 10:00:00",
            "tickets": [
                {
                    "stationTrainDTO": {
                        "station_train_code": "C2005",
                        "from_station_name": "北京南",
                        "to_station_name": "天津",
                        "start_train_date_page": f"{travel_day} 09:00",
                    },
                    "passengerDTO": {"passenger_name": "王五"},
                    "ticketStatusDTO": {"ticket_status_name": "已退票"},
                }
            ],
        }
        client = MagicMock()
        client.cfg.request_timeout_seconds = 5

        def fake_post(url, data=None, **kwargs):
            if "queryMyOrderNoComplete" in url:
                return _json_resp({"status": True, "httpstatus": 200, "messages": []})
            if "queryMyOrder" in url:
                if (data or {}).get("query_where") == "H":
                    return _json_resp({"status": True, "data": {"OrderDTODataList": [h_raw_order]}})
                return _json_resp({"status": True, "data": {"OrderDTODataList": []}})
            if url.endswith("/otn/afterNateOrder/queryQueue"):
                return _json_resp({"status": True, "data": {"flag": False, "isAsync": False}})
            if "afterNateOrder" in url:
                return _json_resp({"status": True, "data": {"list": []}})
            raise AssertionError(f"unexpected url: {url}")

        client.session.post.side_effect = fake_post

        route = {
            "name": "commute-home",
            "direction": "home",
            "from": "北京南",
            "to": "天津",
            "trains": ["C2007"],
            "seats": ["二等座"],
            "passengers": ["王五"],
        }
        start = date.today() - timedelta(days=1)
        end = date.today() + timedelta(days=5)
        raw_res = order_history.query_guard_orders(client, start, end)
        full_res = order_history.supplement_guard_result(client, uid, raw_res, start, end)

        with patch.object(order_history, "query_guard_orders", return_value=raw_res), \
             patch.object(order_history, "supplement_guard_result", return_value=full_res):
            decision = trip_guard.check_route(uid, route, travel_day, client=client)
        self.assertEqual(decision["state"], "allow", decision)


class NightPauseAndLoginFreshnessTests(IsolatedEnvTestCase):
    def test_night_window_pauses_idle_user_but_polls_urgent_user(self) -> None:
        idle_uid = "u-night-idle"
        urgent_uid = "u-night-urgent"
        night_now = datetime(2026, 12, 2, 2, 30, 0)

        with patch("app.grab_runner.has_active_or_imminent_route", return_value=False):
            for night_ts in (
                datetime(2026, 12, 2, 1, 0, 0),
                datetime(2026, 12, 2, 2, 30, 0),
                datetime(2026, 12, 2, 5, 0, 0),
                datetime(2026, 12, 2, 5, 4, 0),
                datetime(2026, 12, 2, 5, 14, 0),
            ):
                self.assertTrue(order_history._should_pause_night_refresh(idle_uid, night_ts), night_ts)
            for active_ts in (
                datetime(2026, 12, 2, 0, 59, 0),
                datetime(2026, 12, 2, 5, 15, 0),
                datetime(2026, 12, 2, 8, 30, 0),
            ):
                self.assertFalse(order_history._should_pause_night_refresh(idle_uid, active_ts), active_ts)

        # 有待支付订单时绝不暂停（包括 05:00–05:14 延长段）
        order_history._write_cache(urgent_uid, {
            "tickets": [{"order_no": "E1", "is_pending": True, "date": "2026-12-03"}],
            "fetched_at": "2026-12-02T00:55:00",
        })
        with patch("app.grab_runner.has_active_or_imminent_route", return_value=False):
            self.assertFalse(order_history._should_pause_night_refresh(urgent_uid, night_now))
            self.assertFalse(order_history._should_pause_night_refresh(urgent_uid, datetime(2026, 12, 2, 5, 10, 0)))

        # 有临近抢票任务时绝不暂停
        with patch("app.grab_runner.has_active_or_imminent_route", return_value=True):
            self.assertFalse(order_history._should_pause_night_refresh(idle_uid, datetime(2026, 12, 2, 5, 10, 0)))

    def test_login_freshness_subtracts_night_pause_window(self) -> None:
        t_start = datetime(2026, 12, 2, 0, 50, 0)
        t_end = datetime(2026, 12, 2, 5, 20, 0)
        # 跨越 01:00~05:15（4 小时 15 分钟暂停），实际活跃轮询耗时仅 15 分钟（900 秒）
        elapsed = login_service._active_polling_elapsed_seconds(t_start, t_end)
        self.assertAlmostEqual(elapsed, 900.0, places=1)

    def test_night_due_refresh_runs_lightweight_order_keepalive_every_12_to_15_min_and_resumes_at_0515(self) -> None:
        uid = "u-night-keepalive"

        class FakeClock(datetime):
            current = datetime(2026, 12, 2, 2, 30, 0)

            @classmethod
            def now(cls, tz=None):
                return cls.current

        with patch.object(order_history, "datetime", FakeClock), \
             patch.object(whitelist_store, "all_user_ids", return_value=[uid]), \
             patch.object(payment_reminder, "list_items", return_value=[]), \
             patch("app.grab_runner.has_active_or_imminent_route", return_value=False), \
             patch.object(order_history, "_send_saved_candidate_notices"), \
             patch.object(order_history.random, "randint", side_effect=lambda a, b: a + 1) as randint_mock, \
             patch.object(order_history, "night_order_keepalive_one", side_effect=["ok", "unavailable", "ok", "ok", "ok"]) as keepalive_mock, \
             patch.object(order_history, "auto_refresh_one", return_value="ok") as full_mock:
            state = order_history._state_for(uid)
            orig_query_started = datetime(2026, 12, 2, 0, 52, 0)
            state.last_background_query_started_at = orig_query_started

            # 02:30 触发夜间轻量查单保活，正常排 12～15 分钟（mock 返回 13 分钟），不覆盖上次全量查单时间
            counts_0230 = order_history.auto_refresh_due()
            self.assertEqual(counts_0230["login_only"], 1)
            self.assertEqual(counts_0230["ok"], 0)
            keepalive_mock.assert_called_once_with(uid)
            full_mock.assert_not_called()
            self.assertEqual(state.last_background_query_started_at, orig_query_started)
            self.assertEqual(randint_mock.call_args_list[-1].args, (12, 15))
            self.assertEqual(state.next_background_refresh_at, datetime(2026, 12, 2, 2, 43, 0))

            # 02:31、02:42 在 12～15 分钟间隔内，不重复触发
            FakeClock.current = datetime(2026, 12, 2, 2, 31, 0)
            self.assertEqual(order_history.auto_refresh_due()["login_only"], 0)
            FakeClock.current = datetime(2026, 12, 2, 2, 42, 0)
            self.assertEqual(order_history.auto_refresh_due()["login_only"], 0)
            self.assertEqual(keepalive_mock.call_count, 1)
            full_mock.assert_not_called()

            # 02:43 遇瞬时抖动返回 unavailable：缩短至 5～7 分钟（mock 返回 6 分钟）快速重试
            FakeClock.current = datetime(2026, 12, 2, 2, 43, 0)
            counts_0243 = order_history.auto_refresh_due()
            self.assertEqual(counts_0243["unavailable"], 1)
            self.assertEqual(counts_0243["login_only"], 0)
            self.assertEqual(keepalive_mock.call_count, 2)
            self.assertEqual(randint_mock.call_args_list[-1].args, (5, 7))
            self.assertEqual(state.next_background_refresh_at, datetime(2026, 12, 2, 2, 49, 0))
            self.assertEqual(state.last_background_query_started_at, orig_query_started)

            # 02:49 到达快速重试时刻恢复正常，重新排 12～15 分钟
            FakeClock.current = datetime(2026, 12, 2, 2, 49, 0)
            counts_0249 = order_history.auto_refresh_due()
            self.assertEqual(counts_0249["login_only"], 1)
            self.assertEqual(keepalive_mock.call_count, 3)
            self.assertEqual(randint_mock.call_args_list[-1].args, (12, 15))

            # 05:04 与 05:14 仍在夜间延长窗口内，继续跑轻量查单保活
            FakeClock.current = datetime(2026, 12, 2, 5, 4, 0)
            counts_0504 = order_history.auto_refresh_due()
            self.assertEqual(counts_0504["login_only"], 1)
            self.assertEqual(keepalive_mock.call_count, 4)
            full_mock.assert_not_called()

            state.next_background_refresh_at = datetime(2026, 12, 2, 5, 14, 0)
            FakeClock.current = datetime(2026, 12, 2, 5, 14, 0)
            counts_0514 = order_history.auto_refresh_due()
            self.assertEqual(counts_0514["login_only"], 1)
            self.assertEqual(keepalive_mock.call_count, 5)
            full_mock.assert_not_called()
            self.assertEqual(state.last_background_query_started_at, orig_query_started)

            # 05:15 离开夜间维护窗口，自动恢复完整查单与白天 6～9 分钟间隔并更新 last_background_query_started_at
            state.next_background_refresh_at = datetime(2026, 12, 2, 5, 15, 0)
            FakeClock.current = datetime(2026, 12, 2, 5, 15, 0)
            counts_0515 = order_history.auto_refresh_due()
            self.assertEqual(counts_0515["ok"], 1)
            self.assertEqual(keepalive_mock.call_count, 5)
            full_mock.assert_called_once_with(uid)
            self.assertEqual(randint_mock.call_args_list[-1].args, (6, 9))
            self.assertEqual(state.last_background_query_started_at, datetime(2026, 12, 2, 5, 15, 0))

    def test_night_urgent_user_still_runs_full_order_refresh(self) -> None:
        uid = "u-night-urgent-full"

        class FakeClock(datetime):
            current = datetime(2026, 12, 2, 2, 30, 0)

            @classmethod
            def now(cls, tz=None):
                return cls.current

        with patch.object(order_history, "datetime", FakeClock), \
             patch.object(whitelist_store, "all_user_ids", return_value=[uid]), \
             patch.object(payment_reminder, "list_items", return_value=[{"order_id": "E100"}]), \
             patch("app.grab_runner.has_active_or_imminent_route", return_value=False), \
             patch.object(order_history, "_send_saved_candidate_notices"), \
             patch.object(order_history.random, "randint", return_value=6), \
             patch.object(order_history, "night_order_keepalive_one", return_value="ok") as keepalive_mock, \
             patch.object(order_history, "auto_refresh_one", return_value="ok") as full_mock:
            counts = order_history.auto_refresh_due()
            self.assertEqual(counts["ok"], 1)
            full_mock.assert_called_once_with(uid)
            keepalive_mock.assert_not_called()

    def test_keepalive_only_one_updates_login_without_order_queries_and_silences_night_maintenance_network_alert(self) -> None:
        uid = "u-night-live"
        cookie_path = login_service.session_cookies_path(uid)
        cookie_path.parent.mkdir(parents=True, exist_ok=True)
        cookie_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

        from app import notifier

        with patch.object(order_history, "_send_saved_candidate_notices"), \
             patch.object(notifier, "push") as push_mock:
            with patch.object(login_service, "check_session_live", return_value=(True, None)) as check_mock:
                self.assertEqual(order_history.keepalive_only_one(uid), "ok")
                check_mock.assert_called_once_with(uid, account_status=False)

            # 连续 3 次维护期 verification / network 不应累计网络异常告警
            with patch.object(
                login_service, "check_session_live",
                side_effect=[(False, "verification"), (False, "network"), (False, "verification")],
            ):
                for _ in range(3):
                    self.assertEqual(order_history.keepalive_only_one(uid), "unavailable")
            self.assertEqual(order_history._state_for(uid).network_state["fail_streak"], 0)
            push_mock.assert_not_called()

            # 抢票持锁期间直接暂缓，不探测 12306 也不置 refresh_deferred
            with patch.object(login_service, "check_session_live") as locked_check:
                with booking_session.booking(uid):
                    self.assertEqual(order_history.keepalive_only_one(uid), "deferred")
                locked_check.assert_not_called()
            self.assertFalse(order_history._state_for(uid).refresh_deferred)

    def test_night_auto_refresh_due_runs_30min_passport_refresh_and_skips_duplicate_after_recovery(self) -> None:
        from http.cookiejar import MozillaCookieJar
        from types import SimpleNamespace
        import requests

        uid = "u-night-passport-e2e"
        cookie_path = login_service.session_cookies_path(uid)
        cookie_path.parent.mkdir(parents=True, exist_ok=True)
        jar = MozillaCookieJar(str(cookie_path))
        jar.set_cookie(requests.cookies.create_cookie("uamtk", "init-uamtk", domain="kyfw.12306.cn"))
        jar.save(ignore_discard=True, ignore_expires=True)

        class FakeClock(datetime):
            current = datetime(2026, 12, 9, 1, 10, 0)

            @classmethod
            def now(cls, tz=None):
                return cls.current

        def make_resp(payload):
            r = MagicMock()
            r.raise_for_status.return_value = None
            r.json.return_value = payload
            return r

        client = login_service.SessionClient(SimpleNamespace(session_file=cookie_path, request_timeout_seconds=1))
        calls: list[str] = []

        def fake_post(url, *args, **kwargs):
            path = url.split(".cn")[-1]
            calls.append(path)
            if path == "/otn/login/checkUser":
                return make_resp({"status": True, "data": {"flag": True}})
            if path == "/otn/login/conf":
                r = make_resp({"status": True, "data": {"is_login": "Y"}})
                r.status_code = 200
                r.ok = True
                r.content = b'{"status":true,"data":{"is_login":"Y"}}'
                return r
            if path == "/passport/web/auth/uamtk":
                client.session.cookies.set("uamtk", f"renewed-{FakeClock.current.strftime('%H%M')}", domain="kyfw.12306.cn", path="/")
                return make_resp({"result_code": 0, "newapptk": "night-tk"})
            if path == "/otn/uamauthclient":
                return make_resp({"result_code": 0})
            raise AssertionError(f"unexpected POST: {url}")

        with patch.object(order_history, "datetime", FakeClock), \
             patch.object(login_service, "datetime", FakeClock), \
             patch.object(order_history, "_send_saved_candidate_notices"), \
             patch.object(login_service, "_client", return_value=client), \
             patch.object(client.session, "post", side_effect=fake_post):
            # 保留的 keepalive_only_one(uid, refresh_passport=True) 仍完全兼容既有调用方式
            self.assertEqual(order_history.keepalive_only_one(uid, refresh_passport=True), "ok")
            self.assertEqual(calls, ["/otn/login/checkUser", "/passport/web/auth/uamtk", "/otn/uamauthclient", "/otn/login/checkUser"])
            self.assertEqual(login_service._state_for(uid)["last_passport_refresh_at"], "2026-12-09T01:10:00")

            calls.clear()
            FakeClock.current = datetime(2026, 12, 9, 1, 18, 0)
            self.assertEqual(order_history.keepalive_only_one(uid, refresh_passport=True), "ok")
            self.assertEqual(calls, ["/otn/login/conf"])

            calls.clear()
            FakeClock.current = datetime(2026, 12, 9, 1, 40, 0)
            self.assertEqual(order_history.keepalive_only_one(uid, refresh_passport=True), "ok")
            self.assertEqual(calls, ["/otn/login/checkUser", "/passport/web/auth/uamtk", "/otn/uamauthclient", "/otn/login/checkUser"])
            self.assertEqual(login_service._state_for(uid)["last_passport_refresh_at"], "2026-12-09T01:40:00")

        calls.clear()
        FakeClock.current = datetime(2026, 12, 9, 2, 15, 0)
        seq = [
            make_resp({"status": True, "data": {"is_login": "N"}}),
            make_resp({"status": True, "data": {"is_login": "N"}}),
            make_resp({"result_code": 0, "newapptk": "rec-tk"}),
            make_resp({"result_code": 0}),
            make_resp({"status": True, "data": {"is_login": "Y"}}),
        ]
        for r in seq:
            r.status_code = 200
            r.ok = True
            r.content = b'{"status":true}'

        def fake_post_recover(url, *args, **kwargs):
            calls.append(url.split(".cn")[-1])
            return seq.pop(0)

        with patch.object(order_history, "datetime", FakeClock), \
             patch.object(login_service, "datetime", FakeClock), \
             patch.object(order_history, "_send_saved_candidate_notices"), \
             patch.object(login_service, "_client", return_value=client), \
             patch.object(client.session, "post", side_effect=fake_post_recover):
            self.assertEqual(order_history.keepalive_only_one(uid, refresh_passport=True), "ok")
            self.assertEqual(calls.count("/passport/web/auth/uamtk"), 1)
            self.assertEqual(login_service._state_for(uid)["last_passport_refresh_at"], "2026-12-09T02:15:00")

    def test_night_passport_backoff_does_not_alert_or_break_keepalive_and_cached_history_night_notice(self) -> None:
        from http.cookiejar import MozillaCookieJar
        from types import SimpleNamespace
        import requests
        from app import notifier

        uid = "u-night-backoff-notice"
        cookie_path = login_service.session_cookies_path(uid)
        cookie_path.parent.mkdir(parents=True, exist_ok=True)
        jar = MozillaCookieJar(str(cookie_path))
        jar.set_cookie(requests.cookies.create_cookie("uamtk", "stable-uamtk", domain="kyfw.12306.cn"))
        jar.save(ignore_discard=True, ignore_expires=True)
        before_bytes = cookie_path.read_bytes()

        class FakeClock(datetime):
            current = datetime(2026, 12, 9, 2, 20, 0)

            @classmethod
            def now(cls, tz=None):
                return cls.current

        def make_resp(payload):
            r = MagicMock()
            r.raise_for_status.return_value = None
            r.json.return_value = payload
            r.status_code = 200
            r.ok = True
            r.content = b'{"status":true}'
            return r

        client = login_service.SessionClient(SimpleNamespace(session_file=cookie_path, request_timeout_seconds=1))
        calls: list[str] = []

        def fake_post(url, *args, **kwargs):
            path = url.split(".cn")[-1]
            calls.append(path)
            if path == "/otn/login/checkUser":
                return make_resp({"status": True, "data": {"flag": True}})
            if path == "/otn/login/conf":
                return make_resp({"status": True, "data": {"is_login": "Y"}})
            if path == "/passport/web/auth/uamtk":
                return make_resp({"result_code": 1, "result_message": "系统维护中"})
            raise AssertionError(f"unexpected POST: {url}")

        with patch.object(order_history, "datetime", FakeClock), \
             patch.object(login_service, "datetime", FakeClock), \
             patch("app.grab_runner.has_active_or_imminent_route", return_value=False), \
             patch.object(order_history, "_send_saved_candidate_notices"), \
             patch.object(notifier, "push") as push_mock, \
             patch.object(login_service, "_client", return_value=client), \
             patch.object(client.session, "post", side_effect=fake_post):
            self.assertEqual(order_history.keepalive_only_one(uid, refresh_passport=True), "ok")
            self.assertEqual(order_history._state_for(uid).network_state["fail_streak"], 0)
            self.assertIsNone(login_service.business_failed_state(uid))
            self.assertEqual(cookie_path.read_bytes(), before_bytes)
            push_mock.assert_not_called()

            calls.clear()
            FakeClock.current = datetime(2026, 12, 9, 3, 0, 0)
            self.assertEqual(order_history.keepalive_only_one(uid, refresh_passport=True), "ok")
            self.assertEqual(calls, ["/otn/login/conf"])

            # cached_history 在夜间空闲维护期返回 night_paused=True、准确描述 12～15 分钟轻量查单保活且去重不刷日志
            with self.assertNoLogs("train.orders", level="INFO"):
                night_view = order_history.cached_history(uid, date(2026, 12, 1), date(2026, 12, 31))
            self.assertTrue(night_view.get("night_paused"))
            self.assertIn("12～15 分钟轻量查单保活", order_history._NIGHT_PAUSE_NOTICE)
            self.assertEqual(night_view["warnings"].count(order_history._NIGHT_PAUSE_NOTICE), 1)

            order_history._write_cache(uid, {"tickets": [], "warnings": [order_history._NIGHT_PAUSE_NOTICE]})
            dedup_view = order_history.cached_history(uid, date(2026, 12, 1), date(2026, 12, 31))
            self.assertEqual(dedup_view["warnings"].count(order_history._NIGHT_PAUSE_NOTICE), 1)

            order_history._write_cache(uid, {"tickets": [], "warnings": []})
            FakeClock.current = datetime(2026, 12, 9, 10, 0, 0)
            day_view = order_history.cached_history(uid, date(2026, 12, 1), date(2026, 12, 31))
            self.assertFalse(day_view.get("night_paused"))
            self.assertEqual(day_view["warnings"], [])

    def test_night_order_keepalive_one_accepts_empty_orders_and_cache_dto_without_mutating_cache(self) -> None:
        from collections import deque
        from email.message import Message
        from http.cookiejar import MozillaCookieJar
        from types import SimpleNamespace
        from urllib.parse import urlsplit
        import requests

        uid = "u-night-order-ok"
        cookie_path = login_service.session_cookies_path(uid)
        cookie_path.parent.mkdir(parents=True, exist_ok=True)
        jar = MozillaCookieJar(str(cookie_path))
        jar.set_cookie(requests.cookies.create_cookie("uamtk", "night-uamtk", domain="kyfw.12306.cn", path="/"))
        jar.set_cookie(requests.cookies.create_cookie("tk", "night-tk", domain="kyfw.12306.cn", path="/otn"))
        jar.save(ignore_discard=True, ignore_expires=True)

        cache_path = order_history._cache_path(uid)
        order_history._write_cache(uid, {
            "tickets": [{"order_no": "KEEP1", "date": "2026-12-12", "is_pending": False}],
            "fetched_at": "2026-12-09T00:55:00",
            "guard_complete": True,
        })
        cache_bytes_before = cache_path.read_bytes()

        class FakeAdapter(requests.adapters.BaseAdapter):
            def __init__(self):
                self.queue = deque()
                self.paths = []

            def add(self, payload, status=200, **headers):
                self.queue.append((payload, status, headers))

            def send(self, request, **kwargs):
                self.paths.append(urlsplit(request.url).path)
                payload, status, headers = self.queue.popleft()
                if isinstance(payload, Exception):
                    raise payload
                resp = requests.Response()
                resp.url, resp.request, resp.status_code = request.url, request, status
                for k, v in headers.items():
                    if k != "Set-Cookie":
                        resp.headers[k] = v
                if isinstance(payload, dict):
                    resp.headers.setdefault("Content-Type", "application/json")
                    body = json.dumps(payload, ensure_ascii=False).encode()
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

        class NightClock(datetime):
            current = datetime(2026, 12, 9, 1, 20, 0)

            @classmethod
            def now(cls, tz=None):
                return cls.current

        adapter = FakeAdapter()
        payload_cases = (
            {"status": True, "httpstatus": 200, "messages": []},
            {"status": True, "data": {"orderDBList": [{"sequence_no": "E100"}]}},
            {"status": True, "data": {"to_page": "cache", "orderCacheDTO": {"status": 4, "waitTime": -2}}},
        )

        def make_client(_uid):
            sess = requests.Session()
            sess.trust_env = False
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            c = login_service.SessionClient(SimpleNamespace(session_file=cookie_path, request_timeout_seconds=1), session=sess)
            c.load_cookies()
            return c

        with patch.object(order_history, "datetime", NightClock), \
             patch.object(login_service, "datetime", NightClock), \
             patch.object(whitelist_store, "all_user_ids", return_value=[uid]), \
             patch.object(payment_reminder, "list_items", return_value=[]), \
             patch("app.grab_runner.has_active_or_imminent_route", return_value=False), \
             patch.object(order_history, "_send_saved_candidate_notices"), \
             patch.object(trip_guard, "refresh_plans") as refresh_plans_mock, \
             patch.object(order_history.random, "randint", return_value=14) as randint_mock, \
             patch.object(login_service, "_client", side_effect=make_client):
            for idx, body in enumerate(payload_cases):
                adapter.paths.clear()
                adapter.add({"status": True, "data": {"flag": True}})
                adapter.add(body)
                counts = order_history.auto_refresh_due()
                self.assertEqual(counts["login_only"], 1, idx)
                self.assertEqual(adapter.paths, ["/otn/login/checkUser", "/otn/queryOrder/queryMyOrderNoComplete"])
                self.assertEqual(login_service._state_for(uid)["last_business_ok_at"], NightClock.current.isoformat(timespec="seconds"))
                self.assertEqual(cache_path.read_bytes(), cache_bytes_before)
                refresh_plans_mock.assert_not_called()
                self.assertEqual(randint_mock.call_args_list[-1].args, (12, 15))
                NightClock.current = NightClock.current + timedelta(minutes=14)

    def test_night_order_keepalive_one_recovers_once_on_302_and_handles_rejection_cooldown(self) -> None:
        from collections import deque
        from email.message import Message
        from http.cookiejar import MozillaCookieJar
        from types import SimpleNamespace
        from urllib.parse import urlsplit
        import requests
        from app import notifier

        uid = "u-night-order-302"
        cookie_path = login_service.session_cookies_path(uid)
        cookie_path.parent.mkdir(parents=True, exist_ok=True)
        jar = MozillaCookieJar(str(cookie_path))
        jar.set_cookie(requests.cookies.create_cookie("uamtk", "saved-night-uamtk", domain="kyfw.12306.cn", path="/"))
        jar.save(ignore_discard=True, ignore_expires=True)

        cache_path = order_history._cache_path(uid)
        order_history._write_cache(uid, {"tickets": [], "fetched_at": "2026-12-09T00:50:00"})
        cache_before = cache_path.read_bytes()

        class FakeAdapter(requests.adapters.BaseAdapter):
            def __init__(self):
                self.queue = deque()
                self.calls = []

            def add(self, payload, status=200, **headers):
                self.queue.append((payload, status, headers))

            def send(self, request, **kwargs):
                self.calls.append((urlsplit(request.url).path, request.headers.get("Cookie", "")))
                payload, status, headers = self.queue.popleft()
                resp = requests.Response()
                resp.url, resp.request, resp.status_code = request.url, request, status
                for k, v in headers.items():
                    if k != "Set-Cookie":
                        resp.headers[k] = v
                if isinstance(payload, dict):
                    resp.headers.setdefault("Content-Type", "application/json")
                    body = json.dumps(payload, ensure_ascii=False).encode()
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

        adapter = FakeAdapter()

        def make_client(_uid):
            sess = requests.Session()
            sess.trust_env = False
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            c = login_service.SessionClient(SimpleNamespace(session_file=cookie_path, request_timeout_seconds=1), session=sess)
            c.load_cookies()
            return c

        # 1. 遇 302 跳登录页 -> 自动走 uamtk -> uamauthclient -> checkUser 单次恢复并重试成功
        adapter.add({"status": True, "data": {"flag": True}})
        adapter.add(b"", 302, Location="/otn/login/init", **{"Set-Cookie": "uamtk=anon-bad; Path=/"})
        adapter.add(b"<html>login</html>", 200, **{"Content-Type": "text/html"})
        adapter.add({"status": True, "data": {"flag": False}})
        adapter.add({"result_code": 0, "newapptk": "night-newapptk"}, **{"Set-Cookie": "uamtk=renewed-night-uamtk; Path=/"})
        adapter.add({"result_code": 0}, **{"Set-Cookie": "tk=renewed-night-tk; Path=/otn"})
        adapter.add({"status": True, "data": {"flag": True}})
        adapter.add({"status": True, "httpstatus": 200, "messages": []})

        with patch.object(order_history, "_send_saved_candidate_notices"), \
             patch.object(trip_guard, "refresh_plans") as refresh_plans_mock, \
             patch.object(notifier, "push", return_value={"results": {}}) as push_mock, \
             patch.object(login_service, "_client", side_effect=make_client):
            self.assertEqual(order_history.night_order_keepalive_one(uid), "ok")
            self.assertFalse(adapter.queue)
            paths = [p for p, _ in adapter.calls]
            self.assertEqual(paths.count("/passport/web/auth/uamtk"), 1)
            self.assertEqual(paths.count("/otn/queryOrder/queryMyOrderNoComplete"), 2)
            saved_text = cookie_path.read_text(encoding="utf-8")
            self.assertIn("renewed-night-tk", saved_text)
            self.assertNotIn("anon-bad", saved_text)
            self.assertEqual(cache_path.read_bytes(), cache_before)
            refresh_plans_mock.assert_not_called()
            push_mock.assert_not_called()

            # 2. uamtk 被拒：标记未登录并进入 30 分钟冷却，后续同窗口不重复打 uamtk
            adapter.calls.clear()
            adapter.add({"status": True, "data": {"flag": True}})
            adapter.add(b"", 302, Location="/otn/login/init")
            adapter.add(b"<html>login</html>", 200, **{"Content-Type": "text/html"})
            adapter.add({"status": True, "data": {"flag": False}})
            adapter.add({"result_code": 1, "result_message": "用户未登录"})
            self.assertEqual(order_history.night_order_keepalive_one(uid), "login_required")
            self.assertIsNotNone(login_service.business_failed_state(uid))
            self.assertEqual(order_history._state_for(uid).network_state["fail_streak"], 0)
            self.assertEqual(cache_path.read_bytes(), cache_before)
            refresh_plans_mock.assert_not_called()

            # 紧接着再来一轮：仍在 30 分钟冷却期内，0 次 /passport/web/auth/uamtk
            adapter.calls.clear()
            adapter.add({"status": True, "data": {"flag": True}})
            adapter.add(b"", 302, Location="/otn/login/init")
            adapter.add(b"<html>login</html>", 200, **{"Content-Type": "text/html"})
            adapter.add({"status": True, "data": {"flag": False}})
            self.assertEqual(order_history.night_order_keepalive_one(uid), "login_required")
            self.assertEqual([p for p, _ in adapter.calls].count("/passport/web/auth/uamtk"), 0)

    def test_night_order_keepalive_one_transient_errors_silence_alert_and_schedule_5_to_7_min_retry(self) -> None:
        from http.cookiejar import MozillaCookieJar
        from types import SimpleNamespace
        import requests
        from app import notifier

        uid = "u-night-order-transient"
        cookie_path = login_service.session_cookies_path(uid)
        cookie_path.parent.mkdir(parents=True, exist_ok=True)
        jar = MozillaCookieJar(str(cookie_path))
        jar.set_cookie(requests.cookies.create_cookie("uamtk", "keep-uamtk", domain="kyfw.12306.cn", path="/"))
        jar.save(ignore_discard=True, ignore_expires=True)
        cookie_before = cookie_path.read_bytes()

        cache_path = order_history._cache_path(uid)
        order_history._write_cache(uid, {"tickets": [], "fetched_at": "2026-12-09T00:50:00"})
        cache_before = cache_path.read_bytes()

        class NightClock(datetime):
            current = datetime(2026, 12, 9, 2, 0, 0)

            @classmethod
            def now(cls, tz=None):
                return cls.current

        http_502 = MagicMock()
        http_502.raise_for_status.side_effect = requests.HTTPError("502 Bad Gateway")
        client = login_service.SessionClient(SimpleNamespace(session_file=cookie_path, request_timeout_seconds=1))
        failures = [
            requests.Timeout("night timeout"),
            http_502,
            _json_resp({"status": False, "messages": ["系统维护中"]}),
        ]

        with patch.object(order_history, "datetime", NightClock), \
             patch.object(login_service, "datetime", NightClock), \
             patch.object(whitelist_store, "all_user_ids", return_value=[uid]), \
             patch.object(payment_reminder, "list_items", return_value=[]), \
             patch("app.grab_runner.has_active_or_imminent_route", return_value=False), \
             patch.object(order_history, "_send_saved_candidate_notices"), \
             patch.object(trip_guard, "refresh_plans") as refresh_plans_mock, \
             patch.object(notifier, "push") as push_mock, \
             patch.object(order_history.random, "randint", return_value=6) as randint_mock, \
             patch.object(login_service, "_client", return_value=client):
            for err in failures:
                def post_side_effect(url, *args, _err=err, **kwargs):
                    if url.endswith("/otn/login/checkUser"):
                        return _json_resp({"status": True, "data": {"flag": True}})
                    if isinstance(_err, Exception):
                        raise _err
                    return _err

                with patch.object(client.session, "post", side_effect=post_side_effect):
                    counts = order_history.auto_refresh_due()
                self.assertEqual(counts["unavailable"], 1)
                self.assertEqual(order_history._state_for(uid).network_state["fail_streak"], 0)
                self.assertEqual(randint_mock.call_args_list[-1].args, (5, 7))
                self.assertEqual(
                    order_history._state_for(uid).next_background_refresh_at,
                    NightClock.current + timedelta(minutes=6),
                )
                self.assertIsNone(login_service.business_failed_state(uid))
                self.assertEqual(cookie_path.read_bytes(), cookie_before)
                self.assertEqual(cache_path.read_bytes(), cache_before)
                push_mock.assert_not_called()
                refresh_plans_mock.assert_not_called()
                NightClock.current = NightClock.current + timedelta(minutes=6)

            # 抢票持锁期间返回 deferred，不发请求且不置 refresh_deferred
            with booking_session.booking(uid):
                self.assertEqual(order_history.night_order_keepalive_one(uid), "deferred")
            self.assertFalse(order_history._state_for(uid).refresh_deferred)


class MultiTrainCandidateMergeTests(IsolatedEnvTestCase):
    def test_multiple_selected_trains_merged_in_priority_order_with_wseat(self) -> None:
        uid = "u-cand-multi"
        owner_store.claim_owner(uid)
        target_date = (date.today() + timedelta(days=5)).isoformat()
        route = {
            "name": "holiday-home",
            "direction": "home",
            "from": "北京南",
            "to": "天津",
            "trains": ["C2001", "C2003", "C2005"],
            "seats": ["二等座", "无座"],
            "passengers": ["张三"],
        }

        client = MagicMock()
        client.cfg.request_timeout_seconds = 5
        # query_tickets 乱序返回 C2003、C9999、C2001；合并时应严格保留 route["trains"] 顺序 C2001 -> C2003
        client.query_tickets.return_value = [
            {"station_train_code": "C2003", "from_station_telecode": "VNP", "to_station_telecode": "TJP", "secret_str": "SEC_2003+A"},
            {"station_train_code": "C9999", "from_station_telecode": "VNP", "to_station_telecode": "TJP", "secret_str": "SEC_9999"},
            {"station_train_code": "C2001", "from_station_telecode": "VNP", "to_station_telecode": "TJP", "secret_str": "SEC_2001/B"},
        ]

        captured_posts: list[tuple[str, dict]] = []

        def fake_post(url, data=None, **kwargs):
            captured_posts.append((url, dict(data or {})))
            if url.endswith("/otn/afterNate/submitOrderRequest"):
                return _json_resp({"status": True, "data": {"flag": True}})
            if url.endswith("/otn/confirmPassenger/getPassengerDTOs"):
                return _json_resp({
                    "status": True,
                    "data": {
                        "normal_passengers": [
                            {
                                "passenger_name": "张三",
                                "passenger_type": "1",
                                "passenger_id_type_code": "1",
                                "passenger_id_no": "1101************11",
                                "allEncStr": "ENC_ZHANG",
                            }
                        ]
                    },
                })
            if url.endswith("/otn/afterNate/passengerInitApi"):
                compact_day = target_date.replace("-", "")
                return _json_resp({
                    "status": True,
                    "data": {
                        "jzdhDiffSelect": ["360", "720"],
                        "hbTrainList": [
                            {"station_train_code": "C2001", "train_date": compact_day, "seat_type_code": "O"},
                            {"station_train_code": "C2003", "train_date": compact_day, "seat_type_code": "O"},
                        ],
                    },
                })
            if url.endswith("/otn/afterNate/confirmHB"):
                return _json_resp({"status": True, "data": {"flag": True}})
            if url.endswith("/otn/afterNate/queryQueue"):
                return _json_resp({"status": True, "data": {"flag": True, "status": 1, "reserve_no": "HB20261202001"}})
            raise AssertionError(f"unexpected POST: {url}")

        client.session.post.side_effect = fake_post

        from contextlib import contextmanager

        @contextmanager
        def fake_authed_session(_uid: str):
            yield client

        with patch.object(candidate_purchase, "_stations_map", return_value={"北京南": "VNP", "天津": "TJP"}), \
             patch.object(login_service, "authed_session", side_effect=fake_authed_session), \
             patch.object(login_service, "check_session_with_recovery", return_value=True), \
             patch.object(order_history, "candidate_block_reason", return_value=None), \
             patch.object(trip_guard, "check_route", return_value={"state": "allow", "reason": ""}), \
             patch("app.notifier.push"):
            res = candidate_purchase.try_book_for_route(uid, route, target_date)

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["order_no"], "HB20261202001")
        self.assertEqual(res["train_no"], "C2001/C2003")

        submit_calls = [d for u, d in captured_posts if u.endswith("/otn/afterNate/submitOrderRequest")]
        self.assertEqual(len(submit_calls), 1)
        self.assertEqual(
            submit_calls[0]["secretList"],
            "SEC_2001/B#O|SEC_2003%2BA#O|",
        )

        confirm_calls = [d for u, d in captured_posts if u.endswith("/otn/afterNate/confirmHB")]
        self.assertEqual(len(confirm_calls), 1)
        self.assertEqual(confirm_calls[0]["if_receive_wseat"], "Y")


class BookingSessionAndSecurityTests(IsolatedEnvTestCase):
    def test_concurrent_same_user_bookings_do_not_starve_and_defer_order_queries(self) -> None:
        uid = "u-concurrent-book"
        entered = threading.Barrier(3, timeout=3)
        release = threading.Event()
        errors: list[Exception] = []

        def worker() -> None:
            try:
                with booking_session.booking(uid):
                    entered.wait()
                    release.wait(timeout=3)
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        entered.wait()

        # 两个同账号抢票线程可同时进入预等待，且期间后台查单会被标记为暂停
        self.assertTrue(booking_session.is_booking_active(uid))
        with booking_session.order_queries(uid) as allowed:
            self.assertFalse(allowed)

        release.set()
        t1.join(timeout=3)
        t2.join(timeout=3)
        self.assertEqual(errors, [])
        self.assertFalse(booking_session.is_booking_active(uid))
        with booking_session.order_queries(uid) as allowed_after:
            self.assertTrue(allowed_after)

    def test_multi_tenant_notify_key_isolation_and_security_guards(self) -> None:
        owner_uid = "owneru01"
        guest_uid = "guestu02"

        owner_store.claim_owner(owner_uid)
        whitelist_store.add_whitelist(
            user_name_12306="owner_acct", user_id=owner_uid, allow_notifications=True
        )
        whitelist_store.add_whitelist(
            user_name_12306="guest_acct", user_id=guest_uid, allow_notifications=True
        )

        with patch.object(cfg, "SERVERCHAN_KEY", "SCT_OWNER_PRIVATE_KEY"):
            owner_cfg = notify_config.get(owner_uid)
            guest_cfg = notify_config.get(guest_uid)
            self.assertEqual(owner_cfg["serverchan_key"], "SCT_OWNER_PRIVATE_KEY")
            self.assertEqual(guest_cfg["serverchan_key"], "")
            guest_event_keys = {e["key"] for e in notify_router.api_notify_status(guest_uid)["events"]}
            owner_event_keys = {e["key"] for e in notify_router.api_notify_status(owner_uid)["events"]}
            self.assertNotIn("approval_request", guest_event_keys)
            self.assertNotIn("approval_request", owner_event_keys)
            self.assertTrue(notify_router.api_notify_status(owner_uid)["allowed"])

        # Session 最小空闲秒数保护（防止误设几秒导致自己无法登录）
        with self.assertRaises(ValueError):
            app_settings.set_session_idle_seconds(30)
        app_settings.set_session_idle_seconds(300)
        self.assertEqual(app_settings.get_session_idle_seconds(), 300)

        # user_id 路径穿越拦截
        with self.assertRaises(ValueError):
            cfg.validate_user_id("../evil")

        # 偏好设置不再写入已废弃的 forever，且保留 lead_minutes=0
        preferences.set_last_form(owner_uid, {"mode": "oneshot", "lead_minutes": 0, "duration_preset": None})
        saved_pref = preferences.get_last_form(owner_uid)
        self.assertEqual(saved_pref["duration_preset"], "3m")
        self.assertEqual(saved_pref["lead_minutes"], 0)

        # CSRF Origin 守卫拦截携带 Cookie 的跨源写请求
        def _make_req(origin: str) -> Request:
            headers = [
                (b"host", b"localhost:12306"),
                (b"cookie", b"session_id=dummy-session"),
                (b"origin", origin.encode("utf-8")),
            ]
            scope = {
                "type": "http",
                "method": "POST",
                "path": "/api/auth/logout",
                "raw_path": b"/api/auth/logout",
                "query_string": b"",
                "headers": headers,
                "scheme": "http",
            }
            return Request(scope)

        async def _ok_next(_req: Request):
            return JSONResponse({"ok": True}, status_code=200)

        cross_resp = asyncio.run(main_mod.csrf_origin_guard(_make_req("https://evil.example"), _ok_next))
        self.assertEqual(cross_resp.status_code, 403)

        same_resp = asyncio.run(main_mod.csrf_origin_guard(_make_req("http://localhost:12306"), _ok_next))
        self.assertEqual(same_resp.status_code, 200)

    def test_grab_history_endpoints_enrich_candidate_attempts_without_error(self) -> None:
        from app import candidate_history, grab_history
        from app.routers import orders as orders_router

        uid = "u-grab-cand"
        day = date.today().isoformat()
        route = {"name": "home-1", "direction": "home", "from": "北京南", "to": "滨海", "trains": ["C2595"], "passengers": ["张三"]}
        with patch.dict(candidate_history._stores, {}, clear=True), \
             patch.dict(grab_history._stores, {}, clear=True):
            cand = candidate_history.record(
                user_id=uid,
                route=route,
                target_date=day,
                started_at=f"{day}T12:45:00",
                finished_at=f"{day}T12:45:05",
                result={"ok": True, "step": "confirm", "msg": "候补提交成功", "order_no": "HB001", "train_no": "C2595"},
                trigger="after_grab_failed",
                dry_run=False,
            )
            entry = grab_history.record(
                user_id=uid,
                route=route,
                target_date=day,
                status="failed",
                started_at=f"{day}T12:44:00",
                finished_at=f"{day}T12:45:00",
                dry_run=False,
                log_file=None,
                log_text="",
            )
            self.assertTrue(grab_history.attach_candidate_attempt(uid, entry["id"], cand["id"]))
            res_range = orders_router.api_grab_history(start=day, end=day, include_dry_run=False, user_id=uid)
            self.assertEqual(len(res_range["history"]), 1)
            self.assertEqual(res_range["history"][0]["candidate"]["order_no"], "HB001")

            res_day = orders_router.api_grab_history_by_date(day, user_id=uid)
            self.assertEqual(len(res_day["history"]), 1)
            self.assertEqual(res_day["history"][0]["candidate"]["id"], cand["id"])

    def test_single_user_mode_rejects_other_accounts_and_removes_owner_routes(self) -> None:
        from fastapi import Response
        from app.routers import auth as auth_router

        route_paths = {getattr(r, "path", "") for r in main_mod.app.routes}
        self.assertFalse(any(p.startswith("/api/owner") for p in route_paths))

        owner_entry = whitelist_store.add_whitelist(user_name_12306="only_owner_12306")
        owner_store.claim_owner(owner_entry["user_id"])

        temp_id = "pending_" + "c" * 32
        req = Request({
            "type": "http",
            "headers": [(b"cookie", f"scan_temp_id={temp_id}".encode("utf-8"))],
        })
        with patch.object(login_service, "login_status", return_value={"result": "success", "account_name": "stranger_acct"}), \
             patch.object(auth_router, "_migrate_temp_runtime") as migrate_mock:
            res = auth_router.api_scan_status(req, Response())
        self.assertEqual(res["status"], "error")
        self.assertIn("单用户", res["message"])
        migrate_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
