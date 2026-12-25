"""临时任务只在起售当天有效，次日自动停用并移除定时安排。"""
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import config as cfg
from app import grab_runner
from app import routes_store as rs
from app import scheduling


class TemporaryExpiryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.user = "temporary-expiry-test"
        rs._stores.pop(self.user, None)
        patcher = patch.object(cfg, "user_routes_file", return_value=Path(self.temp.name) / "routes.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: rs._stores.pop(self.user, None))

    def route(self, name, target, *, mode="oneshot", enabled=True):
        return {"name": name, "mode": mode, "enabled": enabled,
                "expires_at": target.isoformat(), "start_at": "13:00:00"}

    def save(self, routes):
        rs._store_for(self.user).write({"version": 6, "routes": routes})

    def test_only_after_sale_day_is_finished(self):
        today = date.today()
        self.save([
            self.route("yesterday", today + timedelta(days=13)),
            self.route("today", today + timedelta(days=14)),
            self.route("tomorrow", today + timedelta(days=15)),
            self.route("daily", today + timedelta(days=13), mode="daily"),
        ])
        self.assertEqual(rs.expire_oneshot_routes(self.user, today), ["yesterday"])
        self.assertFalse(rs.get_route(self.user, "yesterday")["enabled"])
        self.assertTrue(rs.get_route(self.user, "today")["enabled"])
        self.assertTrue(rs.get_route(self.user, "tomorrow")["enabled"])
        self.assertTrue(rs.get_route(self.user, "daily")["enabled"])
        self.assertEqual(rs.expire_oneshot_routes(self.user, today), [])

    def test_startup_removes_finished_job(self):
        today = date.today()
        self.save([
            self.route("finished", today + timedelta(days=13)),
            self.route("active", today + timedelta(days=14)),
        ])
        old_job = SimpleNamespace(id=scheduling._job_id(self.user, "finished"), remove=Mock())
        with patch.object(scheduling.scheduler, "get_jobs", return_value=[old_job]), \
                patch.object(scheduling.scheduler, "add_job") as add_job, \
                patch.object(scheduling.whitelist_store, "all_user_ids", return_value=[self.user]):
            scheduling.reload_jobs()
        old_job.remove.assert_called_once()
        self.assertEqual([call.kwargs["id"] for call in add_job.call_args_list],
                         [scheduling._job_id(self.user, "active")])
        self.assertFalse(rs.get_route(self.user, "finished")["enabled"])

    def test_nightly_check_disables_and_unschedules(self):
        today = date.today()
        self.save([self.route("finished", today + timedelta(days=13))])
        old_job = SimpleNamespace(id=scheduling._job_id(self.user, "finished"), remove=Mock())
        with patch.object(scheduling.whitelist_store, "all_user_ids", return_value=[self.user]), \
                patch.object(scheduling.whitelist_store, "get_by_user_id", return_value={"user_id": self.user}), \
                patch.object(scheduling.scheduler, "get_jobs", return_value=[old_job]), \
                patch.object(scheduling.scheduler, "add_job") as add_job:
            ended = scheduling.expire_oneshot_all(today)
        self.assertEqual(ended, {self.user: ["finished"]})
        old_job.remove.assert_called_once()
        add_job.assert_not_called()
        self.assertFalse(rs.get_route(self.user, "finished")["enabled"])

    def test_finished_route_cannot_reenable_or_run(self):
        today = date.today()
        finished = self.route("finished", today + timedelta(days=13), enabled=False)
        self.save([finished])
        with self.assertRaises(rs.StoreError):
            rs.set_enabled(self.user, "finished", True)
        with patch.object(grab_runner, "get_route", return_value=finished):
            result = grab_runner.run_route(self.user, "finished", start_now=True)
        self.assertTrue(result["skipped"])
        self.assertIn("已结束", result["reason"])

    def test_daily_check_is_registered(self):
        with patch.object(scheduling.scheduler, "add_job") as add_job:
            scheduling.start_oneshot_expiry_check()
        self.assertEqual(add_job.call_args.kwargs["id"], "oneshot_expiry_check")
        self.assertIn("hour='0'", str(add_job.call_args.kwargs["trigger"]))
        self.assertIn("minute='5'", str(add_job.call_args.kwargs["trigger"]))


if __name__ == "__main__":
    unittest.main()
