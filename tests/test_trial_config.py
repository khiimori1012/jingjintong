import unittest
import ast
import tempfile
from pathlib import Path
from unittest.mock import patch

from app import config
from app.fairticket_config import _normalize_hhmmss, _stop_at_after, format_choose_seats, render


class TrialConfigTests(unittest.TestCase):
    def test_immediate_trial_keeps_full_date_across_midnight(self):
        start_at = "2026-10-08 23:59:30"
        self.assertEqual(_normalize_hhmmss(start_at), start_at)
        self.assertEqual(_stop_at_after(start_at), "2026-10-09 00:04:30")

    def test_window_seat_matches_official_request_format(self):
        self.assertEqual(format_choose_seats("F", 1), "1F")
        self.assertEqual(format_choose_seats("1F", 1), "1F")
        self.assertEqual(format_choose_seats("DF", 2), "1D1F")
        self.assertEqual(format_choose_seats("1F2F", 2), "1F2F")
        self.assertEqual(format_choose_seats("", 1), "")

    def test_wrong_count_and_repeated_seat_are_rejected_before_booking(self):
        for value, count in [("DF", 1), ("F", 2), ("1F1F", 2), ("FF", 2), ("1F2F", 1)]:
            with self.subTest(value=value, count=count), self.assertRaisesRegex(ValueError, "乘车人数一致"):
                format_choose_seats(value, count)

    def test_rendered_grab_config_contains_one_window_seat(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(config, "user_runtime_dir", return_value=Path(temp)):
            path = render(user_id="test", name="home", from_station="北京南", to_station="滨海",
                          train_date="2026-11-20", passengers=["测试乘客"], choose_seats="F")
            values = {node.targets[0].id: ast.literal_eval(node.value) for node in ast.parse(path.read_text()).body
                      if isinstance(node, ast.Assign)}
        self.assertEqual(values["CHOOSE_SEATS"], "1F")
        self.assertEqual(len(values["PASSENGER_NAMES"]), 1)


if __name__ == "__main__":
    unittest.main()
