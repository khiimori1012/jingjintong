"""隐藏日常全局「开抢前核对时刻」预检展示并保留真实行程保护与开抢前实时核对的单元测试。

参照 tests/test_login_renotify.py 的 ExitStack + sys.modules 按需打桩方式：
- 在宿主机 Mac 裸 python3（无 fastapi / apscheduler / ticket_app / requests）下可直接运行通过；
- 在容器内完整依赖环境下不会覆盖真实库，也不污染全局 sys.modules。
"""
from __future__ import annotations

import sys
import tempfile
import types
import unittest
from contextlib import ExitStack
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _build_host_stubs() -> dict[str, types.ModuleType]:
    stub_mods: dict[str, types.ModuleType] = {}

    try:
        import requests  # noqa: F401
    except ImportError:
        class _RequestException(Exception):
            pass

        class _HTTPError(_RequestException):
            def __init__(self, *args, response=None):
                super().__init__(*args)
                self.response = response

        class _Timeout(_RequestException):
            pass

        class _ConnectionError(_RequestException):
            pass

        class _SSLError(_RequestException):
            pass

        class _FakeSession:
            def __init__(self):
                self.cookies = []
                self.headers = {}
                self.proxies = {}
                self.adapters = {}
                self.trust_env = False
                self.verify = True

            def request(self, *args, **kwargs):
                raise AssertionError("禁止真实网络请求")

            get = post = head = send = request

            def mount(self, prefix, adapter):
                self.adapters[prefix] = adapter

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

        class _FakeHTTPAdapter:
            def __init__(self, *args, **kwargs):
                pass

        req = types.ModuleType("requests")
        req.__path__ = []
        req.RequestException = _RequestException
        req.HTTPError = _HTTPError
        req.Timeout = _Timeout
        req.ConnectionError = _ConnectionError
        req.Session = _FakeSession
        req.Response = object

        req_exc = types.ModuleType("requests.exceptions")
        req_exc.RequestException = _RequestException
        req_exc.HTTPError = _HTTPError
        req_exc.Timeout = _Timeout
        req_exc.ConnectionError = _ConnectionError
        req_exc.SSLError = _SSLError

        req_sess = types.ModuleType("requests.sessions")
        req_sess.Session = _FakeSession

        req_adp = types.ModuleType("requests.adapters")
        req_adp.BaseAdapter = object
        req_adp.HTTPAdapter = _FakeHTTPAdapter
        req_adp.select_proxy = lambda *a, **k: None

        req_utils = types.ModuleType("requests.utils")
        req_utils.get_environ_proxies = lambda *a, **k: {}

        req_cookies = types.ModuleType("requests.cookies")
        req_cookies.extract_cookies_to_jar = lambda *a, **k: None
        req_cookies.create_cookie = lambda *a, **k: None

        req.exceptions = req_exc
        req.sessions = req_sess
        req.adapters = req_adp
        req.utils = req_utils
        req.cookies = req_cookies

        stub_mods.update({
            "requests": req,
            "requests.exceptions": req_exc,
            "requests.sessions": req_sess,
            "requests.adapters": req_adp,
            "requests.utils": req_utils,
            "requests.cookies": req_cookies,
        })

    try:
        import ticket_app  # noqa: F401
    except ImportError:
        t_app = types.ModuleType("ticket_app")
        t_app.__path__ = []
        t_cfg = types.ModuleType("ticket_app.configuration")
        t_cfg.load_config = lambda *a, **k: object()
        t_cfg.AppError = RuntimeError
        t_cfg.BASE_URL = "https://kyfw.12306.cn"
        t_cfg.SEAT_SPECS = {}
        t_cli = types.ModuleType("ticket_app.client")
        t_cli.RailwayClient = type("RailwayClient", (), {"__init__": lambda self, cfg=None: None})
        t_clk = types.ModuleType("ticket_app.clock")
        t_clk.ServerClock = type("ServerClock", (), {"__init__": lambda self, *a, **k: None})
        t_hlp = types.ModuleType("ticket_app.helpers")
        t_hlp._is_terminal_order_failure = lambda *a, **k: False
        t_app.configuration = t_cfg
        t_app.client = t_cli
        t_app.clock = t_clk
        t_app.helpers = t_hlp
        stub_mods.update({
            "ticket_app": t_app,
            "ticket_app.configuration": t_cfg,
            "ticket_app.client": t_cli,
            "ticket_app.clock": t_clk,
            "ticket_app.helpers": t_hlp,
        })

    try:
        import fastapi  # noqa: F401
    except ImportError:
        class _FakeHTTPException(Exception):
            def __init__(self, status_code: int, detail: str = "", headers: dict | None = None):
                super().__init__(detail)
                self.status_code = status_code
                self.detail = detail
                self.headers = headers

        class _FakeAPIRouter:
            def get(self, *a, **k):
                return lambda fn: fn

            def post(self, *a, **k):
                return lambda fn: fn

            def put(self, *a, **k):
                return lambda fn: fn

            def patch(self, *a, **k):
                return lambda fn: fn

            def delete(self, *a, **k):
                return lambda fn: fn

        fa = types.ModuleType("fastapi")
        fa.APIRouter = _FakeAPIRouter
        fa.Depends = lambda dep=None: dep
        fa.HTTPException = _FakeHTTPException
        fa.Request = object
        fa.Response = object
        stub_mods["fastapi"] = fa

    return stub_mods


class DeferredScheduleFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)

        stub_mods = _build_host_stubs()
        if stub_mods:
            self._stack.enter_context(patch.dict(sys.modules, stub_mods))

        from app import (
            calendar_overrides,
            config as cfg,
            grab_runner,
            order_history,
            presale,
            routes_store,
            train_query,
            trip_guard,
        )
        from app.routers import orders as orders_router

        self.cfg = cfg
        self.trip_guard = trip_guard
        self.order_history = order_history
        self.routes_store = routes_store
        self.calendar_overrides = calendar_overrides
        self.grab_runner = grab_runner
        self.presale = presale
        self.train_query = train_query
        self.orders_router = orders_router

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)

        self._stack.enter_context(patch.object(cfg, "DATA_DIR", base / "data"))
        self._stack.enter_context(patch.object(cfg, "USERS_DIR", base / "data" / "users"))
        self._stack.enter_context(patch.object(cfg, "RUNTIME_USERS_DIR", base / "runtime" / "users"))
        self._stack.enter_context(patch.object(cfg, "LOG_USERS_DIR", base / "logs" / "users"))
        self._stack.enter_context(patch.dict(trip_guard._stores, {}, clear=True))
        self._stack.enter_context(patch.dict(order_history._cache_stores, {}, clear=True))
        self._stack.enter_context(patch.dict(order_history._user_states, {}, clear=True))

        self.uid = "user_filter_test"
        self.today = date.today()
        self.day1 = (self.today + timedelta(days=5)).isoformat()
        self.day2 = (self.today + timedelta(days=6)).isoformat()
        self.day3 = (self.today + timedelta(days=7)).isoformat()
        self.day4 = (self.today + timedelta(days=8)).isoformat()

        self.home_route = {
            "name": "evening-home",
            "mode": "daily",
            "direction": "home",
            "from": "北京南",
            "to": "天津",
            "trains": ["C2001"],
            "passengers": ["张三"],
            "enabled": True,
            "start_at": "12:45:00",
        }
        self.work_route = {
            "name": "morning-work",
            "mode": "daily",
            "direction": "work",
            "from": "天津",
            "to": "北京南",
            "trains": ["C2002"],
            "passengers": ["张三"],
            "enabled": True,
            "start_at": "16:00:00",
        }
        self.disabled_route = {
            "name": "disabled-route",
            "mode": "daily",
            "direction": "home",
            "from": "北京南",
            "to": "天津",
            "trains": ["C2009"],
            "passengers": ["张三"],
            "enabled": False,
        }
        self.cities = {s: c for c, names in trip_guard.CITY_STATIONS.items() for s in names.split()}
        self._stack.enter_context(
            patch.object(routes_store, "list_routes", return_value=[self.home_route, self.work_route, self.disabled_route])
        )
        self._stack.enter_context(patch.object(trip_guard, "station_cities", return_value=self.cities))
        self._stack.enter_context(patch.object(calendar_overrides, "get_for", return_value=None))

    def _fresh_orders(self, tickets: list[dict]) -> dict:
        return {
            "tickets": list(tickets),
            "fresh_tickets": list(tickets),
            "from_cache": False,
            "partial": False,
            "guard_complete": True,
            "warnings": [],
            "fetched_at": "2026-12-25T10:00:00",
        }

    def test_persisted_historical_deferred_checks_immediately_hidden_while_real_states_kept(self) -> None:
        # 模拟磁盘 trip_guard.json 中已落盘的历史旧「开抢前核对时刻」（含同日双路线 ×2）及各类真实保护记录
        self.trip_guard._store(self.uid).write({
            "seen": {},
            "checks": {
                # day1：同日两条历史日常延迟预检（此前在日历上渲染为「开抢前核对时刻 ×2」）-> 应全部隐藏
                f"{self.day1}::evening-home": {
                    "state": "hold",
                    "code": "schedule_unknown",
                    "reason": "已有其他行程，时刻将在抢票前核对；确认无冲突才会下单。",
                    "order_no": None,
                    "date": self.day1,
                    "route_name": "evening-home",
                    "checked_at": "2026-12-20T09:00:00",
                },
                f"{self.day1}::morning-work": {
                    "state": "hold",
                    "code": "schedule_unknown",
                    "reason": "已有其他行程，时刻将在抢票前核对；确认无冲突才会下单。",
                    "order_no": None,
                    "date": self.day1,
                    "route_name": "morning-work",
                    "checked_at": "2026-12-20T09:00:00",
                },
                # day2：1 条历史延迟预检 + 1 条真实外地行程跳过 -> 仅保留真实跳过（计数 1，不虚增为 2）
                f"{self.day2}::evening-home": {
                    "state": "hold",
                    "code": "schedule_unknown",
                    "reason": "已有其他行程，时刻将在抢票前核对；确认无冲突才会下单。",
                    "order_no": None,
                    "date": self.day2,
                    "route_name": "evening-home",
                    "checked_at": "2026-12-20T09:00:00",
                },
                f"{self.day2}::morning-work": {
                    "state": "skip",
                    "code": "outside_city",
                    "reason": "当天已有 北京南→杭州东 的车票或有效候补，已跳过当天固定往返。",
                    "order_no": "EA1001",
                    "date": self.day2,
                    "route_name": "morning-work",
                    "checked_at": "2026-12-20T09:00:00",
                },
                # day3：真实待支付暂停 + 已停用路线的记录 -> 仅保留启用路线的 pending_payment
                f"{self.day3}::evening-home": {
                    "state": "hold",
                    "code": "pending_payment",
                    "reason": "12306 已有普通待支付订单，暂停新下单，请先处理现有订单。",
                    "order_no": "EA2002",
                    "date": self.day3,
                    "route_name": "evening-home",
                    "checked_at": "2026-12-20T09:05:00",
                },
                f"{self.day3}::disabled-route": {
                    "state": "hold",
                    "code": "pending_payment",
                    "reason": "12306 已有普通待支付订单，暂停新下单，请先处理现有订单。",
                    "order_no": "EA2002",
                    "date": self.day3,
                    "route_name": "disabled-route",
                    "checked_at": "2026-12-20T09:05:00",
                },
                # day4：真正开抢前 check_route(query_schedule=True) 查时刻失败产生的暂停抢票 -> 必须保留！
                f"{self.day4}::evening-home": {
                    "state": "hold",
                    "code": "schedule_unknown",
                    "reason": "尚未查全乘车当天所有备选车次的时刻，暂停抢票。",
                    "order_no": None,
                    "date": self.day4,
                    "route_name": "evening-home",
                    "checked_at": "2026-12-20T12:44:00",
                },
            },
        })

        checks = self.trip_guard.checks_in_range(self.uid, self.day1, self.day4)
        self.assertEqual(
            [(c["date"], c["route_name"], c["state"], c["code"]) for c in checks],
            [
                (self.day2, "morning-work", "skip", "outside_city"),
                (self.day3, "evening-home", "hold", "pending_payment"),
                (self.day4, "evening-home", "hold", "schedule_unknown"),
            ],
        )

        # 首屏与轮询走 cached_only=True 时同样立即隐藏旧记录
        cached_resp = self.orders_router.api_orders_history(
            start=self.day1, end=self.day4, cached_only=True, user_id=self.uid
        )
        self.assertEqual(
            [(c["date"], c["route_name"], c["code"]) for c in cached_resp["trip_checks"]],
            [
                (self.day2, "morning-work", "outside_city"),
                (self.day3, "evening-home", "pending_payment"),
                (self.day4, "evening-home", "schedule_unknown"),
            ],
        )

    def test_refresh_plans_and_pre_grab_live_timetable_verification_work_end_to_end(self) -> None:
        # 乘客在 day1 已买早班 C2002（天津→北京南），晚班 evening-home 仍启用；day2 有外地票（北京南→杭州东）
        morning_ticket = {
            "order_no": "EA3001",
            "date": self.day1,
            "train_code": "C2002",
            "from_station": "天津",
            "to_station": "北京南",
            "departure_time": "08:00",
            "duration": "00:30",
            "passenger_name": "张三",
            "status": "已出票",
            "is_pending": False,
        }
        hangzhou_ticket = {
            "order_no": "EA3002",
            "date": self.day2,
            "train_code": "G31",
            "from_station": "北京南",
            "to_station": "杭州东",
            "departure_time": "10:00",
            "duration": "04:30",
            "passenger_name": "张三",
            "status": "已支付",
            "is_pending": False,
        }
        fresh = self._fresh_orders([morning_ticket, hangzhou_ticket])

        with patch.object(self.grab_runner, "scheduled_skip_reason", return_value=None), \
                patch.object(self.presale, "advance_days", return_value=14), \
                patch.object(self.presale, "latest_sale_date", return_value=self.today + timedelta(days=14)), \
                patch.object(self.order_history, "query_history", return_value=fresh), \
                patch.object(self.train_query, "list_trains") as list_trains_mock:
            live_resp = self.orders_router.api_orders_history(
                start=self.day1, end=self.day2, force=False, cached_only=False, user_id=self.uid
            )
            # 日常后台/页面刷新不查时刻表
            list_trains_mock.assert_not_called()

        # day1：morning-work 因 same_train 显示跳过，evening-home 的日常 schedule_unknown 被隐藏（绝不出现「开抢前核对时刻」）
        day1_checks = [c for c in live_resp["trip_checks"] if c["date"] == self.day1]
        self.assertEqual([(c["route_name"], c["state"], c["code"]) for c in day1_checks], [
            ("morning-work", "skip", "same_train"),
        ])
        # day2：外地车票使两条固定通勤路线均显示跳过
        day2_checks = sorted(
            ((c["route_name"], c["state"], c["code"]) for c in live_resp["trip_checks"] if c["date"] == self.day2)
        )
        self.assertEqual(day2_checks, [
            ("evening-home", "skip", "outside_city"),
            ("morning-work", "skip", "outside_city"),
        ])

        # 真正到点开抢前：check_route(..., query_schedule=True) 照常查询 12306 时刻表核对冲突
        # 1) 晚班 C2001 18:30 发车与早班 08:00 无冲突 -> allow
        with patch.object(self.train_query, "list_trains", return_value={"trains": [
            {"train_no": "C2001", "from_station": "北京南", "to_station": "天津",
             "from_time": "18:30", "to_time": "19:00", "duration": "00:30"},
        ]}) as list_trains_ok:
            allow_dec = self.trip_guard.check_route(self.uid, self.home_route, self.day1, result=fresh)
        list_trains_ok.assert_called_once()
        self.assertEqual(allow_dec["state"], "allow")

        # 2) 若晚班车改点为 08:30 发车（与早班 08:00 相差 ≤60 分钟）-> 立即拦截 skip(near_departure)，且日历正常展示跳过
        with patch.object(self.train_query, "list_trains", return_value={"trains": [
            {"train_no": "C2001", "from_station": "北京南", "to_station": "天津",
             "from_time": "08:30", "to_time": "09:00", "duration": "00:30"},
        ]}):
            conflict_dec = self.trip_guard.check_route(self.uid, self.home_route, self.day1, result=fresh)
        self.assertEqual(conflict_dec["state"], "skip")
        self.assertEqual(conflict_dec["code"], "near_departure")
        after_conflict = self.trip_guard.checks_in_range(self.uid, self.day1, self.day1)
        self.assertEqual(
            sorted((c["route_name"], c["code"]) for c in after_conflict),
            [("evening-home", "near_departure"), ("morning-work", "same_train")],
        )

        # 3) 若开抢前查车次接口超时失败 -> fail-closed hold(schedule_unknown，含「暂停抢票」)，日历保留展示「抢票已暂停」
        with patch.object(self.train_query, "list_trains", side_effect=RuntimeError("12306 timeout")):
            fail_dec = self.trip_guard.check_route(self.uid, self.home_route, self.day1, result=fresh)
        self.assertEqual(fail_dec["state"], "hold")
        self.assertEqual(fail_dec["code"], "schedule_unknown")
        self.assertIn("暂停抢票", fail_dec["reason"])
        after_fail = self.trip_guard.checks_in_range(self.uid, self.day1, self.day1)
        self.assertIn(("evening-home", "hold", "schedule_unknown"),
                      [(c["route_name"], c["state"], c["code"]) for c in after_fail])


if __name__ == "__main__":
    unittest.main()
