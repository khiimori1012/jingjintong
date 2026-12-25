import importlib
import importlib.util
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

package_dir = Path(__file__).resolve().parents[1] / "vendor/12306FairTicket/ticket_app"
spec = importlib.util.spec_from_file_location(
    "trial_ticket_app", package_dir / "__init__.py",
    submodule_search_locations=[str(package_dir)],
)
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)
TicketRunner = importlib.import_module("trial_ticket_app.runner").TicketRunner


class FakeClock:
    def __init__(self, now):
        self.current = now

    def sync(self):
        pass

    def now(self):
        return self.current


class TrialTests(unittest.TestCase):
    def test_stop_time_does_not_move_to_tomorrow_after_it_passes(self):
        runner = object.__new__(TicketRunner)
        runner.cfg = SimpleNamespace(start_at="20:52:00", stop_at="20:57:00")
        runner.clock = FakeClock(datetime(2026, 10, 8, 20, 52))
        stop_at = runner._resolve_stop_at(runner._resolve_target_start())

        runner.clock.current = datetime(2026, 10, 8, 20, 57, 1)
        self.assertTrue(runner._should_stop(stop_at))

    def test_stop_time_across_midnight(self):
        runner = object.__new__(TicketRunner)
        runner.cfg = SimpleNamespace(start_at="23:59:00", stop_at="00:04:00")
        runner.clock = FakeClock(datetime(2026, 10, 8, 23, 59))
        stop_at = runner._resolve_stop_at(runner._resolve_target_start())

        self.assertEqual(stop_at, datetime(2026, 10, 9, 0, 4))
        runner.clock.current = datetime(2026, 10, 9, 0, 4)
        self.assertTrue(runner._should_stop(stop_at))

    def test_trial_queries_once_without_booking_even_when_tickets_exist(self):
        runner = object.__new__(TicketRunner)
        runner.cfg = SimpleNamespace(
            from_station="北京南", to_station="滨海", train_date="2026-10-22",
            seat_types=["二等座"], auto_submit=False, start_at="", stop_at="",
            max_retries=1000, perf_log=False,
        )
        runner.clock = FakeClock(datetime(2026, 10, 8, 20, 52))
        runner.stations = SimpleNamespace(load=lambda: None, code=lambda station: station)
        calls = []
        runner.client = SimpleNamespace(
            ensure_login=lambda: None,
            query_tickets=lambda from_code, to_code: calls.append((from_code, to_code)) or [{"train": "C2595"}],
        )
        runner._find_candidates = lambda tickets: [{"ticket": tickets[0]}]
        runner._book_ticket = lambda *args: self.fail("试跑不能下单")

        self.assertEqual(runner.run(), 0)
        self.assertEqual(calls, [("北京南", "滨海")])


if __name__ == "__main__":
    unittest.main()
