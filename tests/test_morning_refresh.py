"""早间车次与开售时间更新：只用模拟返回，不访问 12306。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import config, jingjin_catalog, presale, route_watch, routes_store, sale_time, scheduling, whitelist_store
from app.store import JSONStore


class _Response:
    def __init__(self, rows):
        self.rows = rows

    def raise_for_status(self):
        pass

    def json(self):
        return {"httpstatus": 200, "status": True, "data": self.rows}


class _Session:
    def __init__(self, *, missing_binhai=False):
        self.queries = []
        self.missing_binhai = missing_binhai

    def get(self, _url, *, params, **_kwargs):
        station = params["stationName"]
        self.queries.append(station)
        names = (sale_time.BEIJING_STATIONS if station == "北京南"
                 else sale_time.TIANJIN_STATIONS)
        rows = [{"name": name, "value": "12:45" if name == "北京南" else "08:00"}
                for name in names]
        if self.missing_binhai and station == "滨海":
            rows = [row for row in rows if row["name"] != "滨海"]
        return _Response(rows)


class MorningRefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.old_manual = sale_time._store
        self.old_official = sale_time._official_store
        self.old_routes = routes_store._stores
        sale_time.set_cache_file(base / "manual.json", base / "official.json")
        routes_store._stores = {}
        self.base = base

    def tearDown(self):
        sale_time._store = self.old_manual
        sale_time._official_store = self.old_official
        routes_store._stores = self.old_routes
        self.temp.cleanup()

    def test_official_refresh_keeps_manual_setting_and_queries_two_city_groups(self):
        sale_time.set_override("北京南", "13:05")
        session = _Session()
        result = sale_time.update_from_12306(session=session)
        self.assertEqual(session.queries, ["北京南", "滨海"])
        self.assertEqual(sale_time.get("北京南"), "13:05")
        self.assertEqual(sale_time.get("滨海"), "08:00")
        self.assertFalse(sale_time.needs_refresh())
        self.assertEqual(result["fetched"], len(sale_time.BEIJING_STATIONS) + len(sale_time.TIANJIN_STATIONS))
        self.assertNotIn("北京南", [row["station"] for row in result["changed"]])
        self.assertEqual(sale_time.official_snapshot()["times"]["北京南"], "12:45")

    def test_incomplete_official_reply_does_not_replace_last_good_times(self):
        sale_time.update_from_12306(session=_Session())
        previous = sale_time.official_snapshot()
        with self.assertRaises(RuntimeError):
            sale_time.update_from_12306(session=_Session(missing_binhai=True))
        self.assertEqual(sale_time.official_snapshot(), previous)

    def test_route_sync_changes_only_routes_using_previous_station_time(self):
        user_id = "morning-test"
        path = self.base / "users" / user_id / "routes.json"
        JSONStore(path, default={}).write({"version": 6, "routes": [
            {"name": "follow", "from": "北京南", "start_at": "12:45:00"},
            {"name": "custom", "from": "北京南", "start_at": "13:10:00"},
        ]})
        with patch.object(config, "USERS_DIR", self.base / "users"), \
                patch.object(whitelist_store, "all_user_ids", return_value=[user_id]):
            updated = routes_store.sync_station_sale_times([
                {"station": "北京南", "from": "12:45", "to": "13:00"}
            ])
        rows = JSONStore(path, default={}).read()["routes"]
        self.assertEqual(updated, {user_id: ["follow"]})
        self.assertEqual([row["start_at"] for row in rows], ["13:00:00", "13:10:00"])

    def test_morning_job_runs_at_seven_and_attempts_both_refreshes(self):
        with patch.object(jingjin_catalog, "needs_refresh", return_value=False), \
                patch.object(sale_time, "needs_refresh", return_value=False), \
                patch.object(presale, "needs_refresh", return_value=False), \
                patch.object(route_watch, "needs_refresh", return_value=False), \
                patch.object(scheduling.scheduler, "add_job") as add_job:
            scheduling.start_jingjin_catalog_refresh()
        self.assertIn("hour='7'", str(add_job.call_args.kwargs["trigger"]))
        self.assertIn("minute='0'", str(add_job.call_args.kwargs["trigger"]))

        with patch.object(presale, "refresh", return_value={"changed": False}), \
                patch.object(jingjin_catalog, "refresh", side_effect=RuntimeError("车次接口异常")), \
                patch.object(scheduling.log, "warning"), \
                patch.object(route_watch, "refresh", return_value={}), \
                patch.object(scheduling, "refresh_sale_times_and_routes", return_value={}) as refresh_sale:
            with self.assertRaisesRegex(RuntimeError, "车次接口异常"):
                scheduling.refresh_morning_ticket_data()
        refresh_sale.assert_called_once()

    def test_official_time_change_reload_routes_schedule(self):
        change = {"station": "滨海", "from": "11:30", "to": "16:00"}
        with patch.object(jingjin_catalog, "station_lists", return_value=(["北京南"], ["滨海"])), \
                patch.object(whitelist_store, "all_user_ids", return_value=["morning-test"]), \
                patch.object(routes_store, "list_routes", return_value=[{"from": "滨海"}]), \
                patch.object(sale_time, "update_from_12306", return_value={"changed": [change]}) as update, \
                patch.object(routes_store, "sync_station_sale_times", return_value={"morning-test": ["work"]}), \
                patch.object(scheduling, "reload_jobs") as reload:
            result = scheduling.refresh_sale_times_and_routes()
        update.assert_called_once_with({"北京南", "滨海"})
        reload.assert_called_once_with("morning-test")
        self.assertEqual(result["updated_routes"], {"morning-test": ["work"]})

    def test_presale_change_reloads_jobs_and_notifies_users(self):
        with patch.object(presale, "refresh", return_value={"changed": True, "previous_days": 14,
                                                          "advance_days": 19}), \
                patch.object(whitelist_store, "all_user_ids", return_value=["morning-test"]), \
                patch.object(scheduling.notifier, "push") as push, \
                patch.object(scheduling, "reload_jobs") as reload, \
                patch.object(jingjin_catalog, "refresh", return_value={}), \
                patch.object(scheduling, "refresh_sale_times_and_routes", return_value={}), \
                patch.object(route_watch, "refresh", return_value={}):
            scheduling.refresh_morning_ticket_data()
        reload.assert_called_once_with()
        self.assertEqual(push.call_args.args[1], "train_update")
        self.assertIn("20 天", push.call_args.args[3])


if __name__ == "__main__":
    unittest.main()
