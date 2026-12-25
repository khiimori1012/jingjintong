"""预售期与目标车次核对：模拟官方返回，不访问网络。"""
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from app import grab_history, grab_runner, jingjin_catalog, presale, route_watch, routes_store, whitelist_store
from app.store import JSONStore


class _Response:
    def __init__(self, text=""):
        self.text = text

    def raise_for_status(self):
        pass


class _Session:
    def __init__(self, text=""):
        self.text = text
        self.headers = {}

    def get(self, _url, **_kwargs):
        return _Response(self.text)


class PresaleRouteWatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.old_presale = presale._store
        self.old_watch = route_watch._store
        presale._store = JSONStore(self.base / "presale.json", default={})
        route_watch._store = JSONStore(self.base / "route_watch.json", default={"items": {}})

    def tearDown(self):
        presale._store = self.old_presale
        route_watch._store = self.old_watch
        self.temp.cleanup()

    def test_presale_refresh_updates_only_from_todays_valid_page(self):
        today = date(2026, 10, 9)
        page = '<strong><span>2026年10月09日</span></strong><span>售至<span>10月23日</span></span>'
        result = presale.refresh(session=_Session(page), today=today)
        self.assertEqual(result["advance_days"], 14)
        self.assertFalse(result["changed"])
        self.assertEqual(presale.latest_sale_date(today), date(2026, 10, 23))
        previous = presale.snapshot()
        with self.assertRaises(RuntimeError):
            presale.refresh(session=_Session(page), today=date(2026, 10, 10))
        self.assertEqual(presale.snapshot(), previous)

    def test_presale_year_change_and_unreasonable_result(self):
        page = '2026年12月28日 售至01月11日'
        self.assertEqual(presale.refresh(session=_Session(page), today=date(2026, 12, 28))["advance_days"], 14)
        with self.assertRaises(RuntimeError):
            presale.refresh(session=_Session('2026年12月28日 售至04月01日'), today=date(2026, 12, 28))
        self.assertEqual(presale.advance_days(), 14)

    def test_changed_presale_updates_target_date_and_temporary_expiry(self):
        today = date(2026, 10, 9)
        result = presale.refresh(session=_Session('2026年10月09日 售至10月19日'), today=today)
        self.assertTrue(result["changed"])
        self.assertEqual(presale.latest_sale_date(today), date(2026, 10, 19))
        self.assertTrue(routes_store.oneshot_finished(
            {"mode": "oneshot", "expires_at": "2026-10-18"}, today))
        self.assertFalse(routes_store.oneshot_finished(
            {"mode": "oneshot", "expires_at": "2026-10-19"}, today))

    def test_route_change_and_new_alternative_alert_once(self):
        today = date(2026, 10, 9)
        route = {"name": "home", "enabled": True, "mode": "daily", "direction": "home",
                 "from": "北京南", "to": "滨海", "trains": ["C2595"],
                 "schedule": {"C2595": "19:15"}}
        rows = [{"train_no": "C2595", "from_station": "北京南", "to_station": "滨海",
                 "from_time": "19:15", "to_time": "20:10"}]
        session = _Session()
        with patch.object(whitelist_store, "all_user_ids", return_value=["user-test"]), \
                patch.object(routes_store, "list_routes", return_value=[route]), \
                patch.object(grab_history, "list_in_range", return_value=[]), \
                patch.object(grab_runner, "scheduled_skip_reason", return_value=None), \
                patch.object(jingjin_catalog, "_query", side_effect=lambda *_: list(rows)), \
                patch.object(route_watch.notifier, "push") as push:
            self.assertEqual(route_watch.refresh(session=session, today=today)["alerts"], 0)
            rows[0] = {**rows[0], "from_time": "19:30"}
            rows.append({"train_no": "C2600", "from_station": "北京南", "to_station": "滨海",
                         "from_time": "20:00", "to_time": "20:50"})
            self.assertEqual(route_watch.refresh(session=session, today=today)["alerts"], 2)
            self.assertEqual(route_watch.refresh(session=session, today=today)["alerts"], 0)
        self.assertEqual(push.call_count, 2)
        self.assertTrue(all(call.args[1] == "train_update" for call in push.call_args_list))

    def test_no_notice_for_dates_not_yet_on_sale(self):
        today = date(2026, 10, 9)
        route = {"name": "future", "enabled": True, "mode": "oneshot", "direction": "home",
                 "from": "北京南", "to": "滨海", "trains": ["C2595"], "expires_at": "2026-10-23"}
        with patch.object(whitelist_store, "all_user_ids", return_value=["user-test"]), \
                patch.object(routes_store, "list_routes", return_value=[route]), \
                patch.object(grab_history, "list_in_range", return_value=[]):
            self.assertEqual(route_watch._watched_routes(today), [])

    def test_selected_train_missing_is_reported_once(self):
        today = date(2026, 10, 9)
        route = {"name": "home", "enabled": True, "mode": "daily", "direction": "home",
                 "from": "北京南", "to": "滨海", "trains": ["c2595"], "schedule": {"c2595": "19:15"}}
        other = {"train_no": "C2600", "from_station": "北京南", "to_station": "滨海",
                 "from_time": "20:00", "to_time": "20:50"}
        with patch.object(whitelist_store, "all_user_ids", return_value=["user-test"]), \
                patch.object(routes_store, "list_routes", return_value=[route]), \
                patch.object(grab_history, "list_in_range", return_value=[]), \
                patch.object(grab_runner, "scheduled_skip_reason", return_value=None), \
                patch.object(jingjin_catalog, "_query", return_value=[other]), \
                patch.object(route_watch.notifier, "push") as push:
            self.assertEqual(route_watch.refresh(session=_Session(), today=today)["alerts"], 1)
            self.assertEqual(route_watch.refresh(session=_Session(), today=today)["alerts"], 0)
        self.assertIn("C2595", push.call_args.args[3])


if __name__ == "__main__":
    unittest.main()
