"""年度日历、跨年抢票和错过更新后的补更。"""
import copy
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from app import annual_calendar, holiday, version_check
from app.store import JSONStore


def published_2027():
    path = Path(__file__).resolve().parents[1] / "app/calendars/2027.json"
    return json.loads(path.read_text(encoding="utf-8"))


def example_table(year):
    # 其他年份只是测试用的日期表。
    doc = published_2027()
    doc["year"] = year
    for row in doc["days"]:
        row["date"] = str(year) + row["date"][4:]
    return doc


class PublishedCalendarTests(unittest.TestCase):
    def test_2027_spring_festival_and_makeup_days(self):
        self.assertGreaterEqual(holiday.coverage_max_date(), date(2027, 12, 31))
        days = {row["date"]: row for row in holiday.special_days_in_range(
            date(2027, 1, 31), date(2027, 2, 14)
        )}
        self.assertTrue(days["2027-01-31"]["is_lieu"])
        self.assertEqual(days["2027-02-04"]["kind"], "outbound")
        self.assertEqual(days["2027-02-05"]["holiday_name"], "春节")
        self.assertIsNone(days["2027-02-05"]["kind"])
        self.assertEqual(days["2027-02-13"]["kind"], "return")
        self.assertTrue(days["2027-02-14"]["is_lieu"])
        self.assertFalse(any(row["is_fallback"] for row in days.values()))

    def test_new_year_crosses_from_existing_calendar_to_new_table(self):
        self.assertEqual(holiday.classify(date(2026, 12, 31)), "outbound")
        self.assertEqual(holiday.classify(date(2027, 1, 3)), "return")

    def test_all_2027_dates_agree_with_notice_including_makeup_weekends(self):
        exceptions = {}
        for name, month, first, last in [
            ("元旦", 1, 1, 3), ("春节", 2, 5, 13), ("清明节", 4, 3, 5),
            ("劳动节", 5, 1, 5), ("端午节", 6, 9, 9), ("中秋节", 9, 15, 15),
            ("国庆节", 10, 1, 7),
        ]:
            for day in range(first, last + 1):
                exceptions[date(2027, month, day)] = (True, name)
        for name, month, day in [
            ("春节", 1, 31), ("春节", 2, 14), ("劳动节", 5, 8),
            ("国庆节", 9, 26), ("国庆节", 10, 9),
        ]:
            exceptions[date(2027, month, day)] = (False, name)
        for i in range(365):
            d = date(2027, 1, 1) + timedelta(days=i)
            expected = exceptions.get(d, (d.weekday() >= 5, None))
            self.assertEqual(annual_calendar.calendars.detail(d), expected, d)
            self.assertEqual(holiday.is_workday(d), not expected[0], d)


class AnnualUpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.tables = annual_calendar.AnnualCalendars(self.directory)
        self.replace(annual_calendar, "calendars", self.tables)
        self.replace(version_check, "_dedup_store", JSONStore(self.directory / "state.json", {"sent": []}))
        self.notice = self.replace(version_check.notifier, "push_to_owner")
        self.due = datetime(2026, 11, 29, 19, 30, tzinfo=timezone.utc)  # 北京 11 月 30 日 03:30

    def replace(self, obj, name, *args):
        patcher = patch.object(obj, name, *args)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_exact_beijing_cutoff_and_concurrent_calls(self):
        with patch.object(version_check, "_download_calendar", side_effect=example_table) as fetch:
            version_check.refresh_due_calendars(self.due - timedelta(microseconds=1))
            fetch.assert_not_called()
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(version_check.refresh_due_calendars, [self.due, self.due]))
            self.assertEqual(sorted(r["updated"] for r in results), [[], [2027]])
            version_check.refresh_due_calendars(self.due + timedelta(days=40))
            fetch.assert_called_once_with(2027)
        self.assertTrue(annual_calendar.AnnualCalendars(self.directory).downloaded(2027))

    def test_unpublished_or_offline_then_restart_and_retry_next_slot(self):
        with patch.object(version_check, "_download_calendar",
                          side_effect=[RuntimeError("404"), published_2027()]) as fetch:
            missed = self.due + timedelta(days=6, hours=4)
            self.assertEqual(version_check.refresh_due_calendars(missed)["failed"], [2027])
            self.assertFalse(self.tables.downloaded(2027))
            self.assertFalse(holiday.is_workday(date(2027, 2, 5)))
            self.replace(annual_calendar, "calendars", annual_calendar.AnnualCalendars(self.directory))
            version_check.refresh_due_calendars(self.due + timedelta(days=7, seconds=-1))
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(version_check.refresh_due_calendars(self.due + timedelta(days=7))["updated"], [2027])
            self.assertEqual(fetch.call_count, 2)
            self.notice.assert_called_once()

    def test_long_outage_recovers_missing_tables_and_adjacent_december(self):
        def fetch(year):
            doc = example_table(year)
            if year == 2028:
                doc["days"].append({"date": "2027-12-31", "isOffDay": True, "name": "元旦"})
            return doc

        with patch.object(version_check, "_download_calendar", side_effect=fetch):
            result = version_check.refresh_due_calendars(datetime(2028, 1, 2, tzinfo=timezone.utc))
        self.assertEqual(result["updated"], [2027, 2028])
        for tables in (self.tables, annual_calendar.AnnualCalendars(self.directory)):
            with patch.object(annual_calendar, "calendars", tables):
                self.assertEqual(holiday.coverage_max_date(), date(2028, 12, 31))
                self.assertEqual(holiday.classify(date(2027, 12, 30)), "outbound")
                row, = holiday.special_days_in_range(date(2027, 12, 31), date(2027, 12, 31))
                self.assertEqual(row["holiday_name"], "元旦")
                self.assertFalse(row["is_fallback"])

    def test_invalid_table_or_failed_write_preserves_previous_table(self):
        original = published_2027()
        self.tables.save(2027, original)
        before = (self.directory / "2027.json").read_bytes()
        for case in ("year", "papers", "duplicate", "incomplete", "flag", "out_of_range"):
            invalid = copy.deepcopy(original)
            if case == "year":
                invalid["year"] = 2028
            elif case == "papers":
                invalid["papers"] = ["https://www.gov.cn.example.org/test"]
            elif case == "duplicate":
                invalid["days"].append(invalid["days"][0])
            elif case == "incomplete":
                invalid["days"] = invalid["days"][:5]
            elif case == "flag":
                invalid["days"][0]["isOffDay"] = "false"
            else:
                invalid["days"][0]["date"] = "2025-12-31"
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.tables.save(2027, invalid)
        changed = copy.deepcopy(original)
        changed["days"].append({"date": "2027-11-01", "isOffDay": True, "name": "测试日期"})
        with patch.object(JSONStore, "write", side_effect=OSError("磁盘已满")), self.assertRaises(OSError):
            self.tables.save(2027, changed)
        self.assertEqual((self.directory / "2027.json").read_bytes(), before)
        self.assertTrue(holiday.is_workday(date(2027, 11, 1)))

    def test_partial_success_still_retries_only_missing_year(self):
        with patch.object(version_check, "_download_calendar",
                          side_effect=[published_2027(), {"year": 2028}, example_table(2028)]) as fetch:
            day = datetime(2027, 12, 2, tzinfo=timezone.utc)
            result = version_check.refresh_due_calendars(day)
            self.assertEqual(result, {"updated": [2027], "failed": [2028]})
            self.assertEqual(holiday.coverage_max_date(), date(2027, 12, 31))
            self.assertEqual(version_check.refresh_due_calendars(day + timedelta(days=1))["updated"], [2028])
            self.assertEqual([call.args[0] for call in fetch.call_args_list], [2027, 2028, 2028])

    def test_invalid_reply_from_first_site_uses_mirror(self):
        good = published_2027()
        replies = [BytesIO(b'{"error": "unavailable"}'), BytesIO(json.dumps(good).encode())]
        with patch.object(version_check.urllib.request, "urlopen", side_effect=replies) as get:
            self.assertEqual(version_check._download_calendar(2027), good)
        self.assertEqual(get.call_count, 2)

    def test_damaged_file_after_restart_uses_bundled_data_and_can_be_repaired(self):
        (self.directory / "2027.json").write_text("{}", encoding="utf-8")
        self.replace(annual_calendar, "calendars", annual_calendar.AnnualCalendars(self.directory))
        self.assertFalse(annual_calendar.calendars.downloaded(2027))
        self.assertFalse(holiday.is_workday(date(2027, 2, 5)))
        with patch.object(version_check, "_download_calendar", return_value=published_2027()):
            self.assertEqual(version_check.refresh_due_calendars(self.due)["updated"], [2027])
        self.assertTrue(annual_calendar.AnnualCalendars(self.directory).downloaded(2027))


class CalendarIntegrationTests(unittest.TestCase):
    def test_preview_has_a_bounded_day_count_in_each_query_form(self):
        from fastapi import HTTPException
        from app.routers import holiday as api

        for request in ({"days": 401}, {"start": "2026-01-01", "days": 0},
                        {"start": "2026-01-01", "end": "2027-02-06"}):
            with self.subTest(request=request), self.assertRaises(HTTPException) as error:
                api.api_holiday_preview(**request)
            self.assertEqual(error.exception.status_code, 400)
        with patch.object(holiday, "special_days_in_range", return_value=[]) as preview:
            self.assertEqual(api.api_holiday_preview(start="2026-01-01", days=400), [])
        preview.assert_called_once_with(date(2026, 1, 1), date(2027, 2, 4))

    def test_real_job_starts_immediately_and_runs_daily_at_0330_beijing(self):
        from app import scheduling
        with patch.object(scheduling.scheduler, "add_job") as add:
            before = datetime.now(timezone.utc)
            scheduling.start_calendar_update()
        args, kwargs = add.call_args
        self.assertIs(args[0], version_check.refresh_due_calendars)
        self.assertLessEqual(before, kwargs["next_run_time"])
        self.assertLessEqual(kwargs["next_run_time"], datetime.now(timezone.utc))
        trigger = kwargs["trigger"]
        start = datetime(2027, 11, 29, 23, tzinfo=version_check.CALENDAR_TZ)
        fire = trigger.get_next_fire_time(None, start)
        self.assertEqual(fire.isoformat(), "2027-11-30T03:30:00+08:00")
        self.assertEqual(trigger.get_next_fire_time(fire, fire).isoformat(), "2027-12-01T03:30:00+08:00")

    def test_preview_and_scheduled_routes_follow_same_dates(self):
        from app import grab_runner
        from app.routers import holiday as api
        home = {"name": "过节回家", "mode": "holiday", "direction": "home"}
        work = dict(home, direction="work")
        commute = dict(home, mode="daily")
        self.assertGreaterEqual(api.api_holiday_coverage()["max_year"], 2027)
        for iso, kind, is_work in [
            ("2026-12-31", "outbound", True), ("2027-01-03", "return", False),
            ("2027-02-04", "outbound", True), ("2027-02-05", "rest", False),
            ("2027-02-13", "return", False), ("2027-02-14", "workday", True),
        ]:
            d = date.fromisoformat(iso)
            self.assertEqual(api.api_holiday_check(iso)["kind"], kind)
            view, = api.api_holiday_preview(start=iso, end=iso)
            self.assertFalse(view["is_fallback"])
            for route, should_run in [(home, kind == "outbound"), (work, kind == "return"), (commute, is_work)]:
                with self.subTest(iso=iso, route=route), patch.object(grab_runner.calendar_overrides, "get_for", return_value=None):
                    skip = grab_runner.scheduled_skip_reason("test", route, d, d - timedelta(days=14))
                    self.assertEqual(skip is None, should_run)

if __name__ == "__main__":
    unittest.main()
