"""保存临时任务时，乘车日期与抢票安排要同步。"""
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from app import calendar_overrides as overrides
from app import config as cfg
from app import routes_store
from app.routers import routes


class TemporaryRouteApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.user = "temporary-route-api-test"
        self.target1 = (date.today() + timedelta(days=16)).isoformat()
        self.target2 = (date.today() + timedelta(days=17)).isoformat()
        self.patches = [
            patch.object(cfg, "user_routes_file", return_value=Path(self.temp.name) / "routes.json"),
            patch.object(cfg, "user_calendar_overrides_file", return_value=Path(self.temp.name) / "overrides.json"),
            patch.object(routes, "reload_jobs"),
            patch.object(routes.preferences, "set_last_passengers"),
            patch.object(routes.preferences, "set_last_form"),
        ]
        routes_store._stores.pop(self.user, None)
        overrides._stores.pop(self.user, None)
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(lambda: routes_store._stores.pop(self.user, None))
        self.addCleanup(lambda: overrides._stores.pop(self.user, None))

    def route(self, *, name=None, mode="oneshot", target=None):
        return routes.RouteIn(**{
            "name": name, "mode": mode, "direction": "home",
            "from": "北京南", "to": "天津", "trains": ["C2001"],
            "start_at": "13:00:00", "lead_minutes": 5,
            "seats": ["二等座"], "passengers": ["甲"],
            "expires_at": target,
        })

    def test_create_change_date_and_switch_to_daily(self):
        saved = routes.api_upsert_route(self.route(target=self.target1), user_id=self.user)["route"]
        name = saved["name"]
        self.assertEqual(overrides.get_for(self.user, self.target1, name), "force")

        routes.api_upsert_route(self.route(name=name, target=self.target2), user_id=self.user)
        self.assertIsNone(overrides.get_for(self.user, self.target1, name))
        self.assertEqual(overrides.get_for(self.user, self.target2, name), "force")

        routes.api_upsert_route(self.route(name=name, mode="daily", target=self.target2), user_id=self.user)
        self.assertIsNone(overrides.get_for(self.user, self.target2, name))
        self.assertEqual(routes_store.get_route(self.user, name)["mode"], "daily")

    def test_invalid_date_does_not_create_route(self):
        past_sale = (date.today() + timedelta(days=13)).isoformat()
        with self.assertRaises(HTTPException):
            routes.api_upsert_route(self.route(target=past_sale), user_id=self.user)
        self.assertEqual(routes_store.list_routes(self.user), [])

    def test_failed_date_binding_rolls_back_new_route(self):
        with patch.object(overrides, "set_oneshot_date", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                routes.api_upsert_route(self.route(target=self.target1), user_id=self.user)
        self.assertEqual(routes_store.list_routes(self.user), [])

    def test_failed_date_change_keeps_previous_target(self):
        saved = routes.api_upsert_route(self.route(target=self.target1), user_id=self.user)["route"]
        name = saved["name"]
        with patch.object(overrides, "set_oneshot_date", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                routes.api_upsert_route(self.route(name=name, target=self.target2), user_id=self.user)
        self.assertEqual(routes_store.get_route(self.user, name)["expires_at"], self.target1)
        self.assertEqual(overrides.get_for(self.user, self.target1, name), "force")
        self.assertIsNone(overrides.get_for(self.user, self.target2, name))

    def test_finished_task_stays_disabled_and_cannot_be_started(self):
        old_target = (date.today() + timedelta(days=13)).isoformat()
        old = self.route(name="home-1", target=old_target).model_dump(by_alias=True)
        old.pop("duration_preset", None)
        routes_store.upsert_route(self.user, old)

        saved = routes.api_upsert_route(
            self.route(name="home-1", target=old_target), user_id=self.user,
        )["route"]
        self.assertFalse(saved["enabled"])
        with self.assertRaises(HTTPException) as toggle_error:
            routes.api_toggle_enabled("home-1", routes.EnabledIn(enabled=True), user_id=self.user)
        self.assertEqual(toggle_error.exception.status_code, 400)
        with self.assertRaises(HTTPException) as run_error:
            routes.api_run_route("home-1", user_id=self.user)
        self.assertEqual(run_error.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
