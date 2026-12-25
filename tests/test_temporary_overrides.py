"""临时任务改期时只保留目标日，其他任务的安排不受影响。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import calendar_overrides as overrides
from app import config as cfg


class TemporaryOverrideTests(unittest.TestCase):
    def test_changing_target_date_replaces_only_this_route(self):
        with tempfile.TemporaryDirectory() as directory:
            user = "temporary-mode-test"
            path = Path(directory) / "calendar_overrides.json"
            overrides._stores.pop(user, None)
            with patch.object(cfg, "user_calendar_overrides_file", return_value=path):
                try:
                    overrides.set_override(user, "2026-11-01", "home-1", "force")
                    overrides.set_override(user, "2026-11-01", "work-1", "skip")
                    overrides.set_override(user, "2026-11-02", "home-1", "force")
                    overrides.set_oneshot_date(user, "2026-11-10", "home-1")
                    self.assertEqual(overrides.get_all(user), {
                        "2026-11-01": {"work-1": "skip"},
                        "2026-11-10": {"home-1": "force"},
                    })
                finally:
                    overrides._stores.pop(user, None)


if __name__ == "__main__":
    unittest.main()
