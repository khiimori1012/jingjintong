"""2026 版铁路车次字头（C/G/D/T/K/X）校验、查询过滤与无座席别编码补丁测试。"""
from __future__ import annotations

import contextlib
import importlib
import importlib.util
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config as cfg
from app import routes_store as rs
from app import train_query


def _load_script(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RoutePrefixValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_users_dir = cfg.USERS_DIR
        self.old_stores = dict(rs._stores)
        cfg.USERS_DIR = Path(self.temp.name) / "users"
        rs._stores.clear()

    def tearDown(self):
        rs._stores.clear()
        rs._stores.update(self.old_stores)
        cfg.USERS_DIR = self.old_users_dir
        self.temp.cleanup()

    def _base_route(self, trains: list[str]) -> dict:
        return {
            "name": "commute-1",
            "mode": "daily",
            "direction": "home",
            "from": "北京南",
            "to": "滨海",
            "trains": trains,
            "start_at": "12:45:00",
            "seats": ["二等座"],
            "passengers": ["张三"],
        }

    def test_accepts_all_emu_prefixes_for_beijing_tianjin_binhai(self):
        saved = rs.upsert_route(
            "u-test",
            self._base_route(["C2551", "G8918", "D9", "T1083", "K6285", "X1", "t1083"]),
        )
        self.assertEqual(
            saved["trains"],
            ["C2551", "G8918", "D9", "T1083", "K6285", "X1", "t1083"],
        )

    def test_rejects_normal_speed_suburban_and_numeric_trains(self):
        for bad_train in ("Z3", "N157", "V16", "S101", "Y501", "1461"):
            with self.subTest(train=bad_train):
                with self.assertRaises(rs.StoreError) as ctx:
                    rs.upsert_route("u-test", self._base_route([bad_train]))
                self.assertIn("C/G/D/T/K/X", str(ctx.exception))


class TrainQueryPrefixTests(unittest.TestCase):
    def test_default_filters_to_emu_prefixes_and_all_trains_keeps_everything(self):
        sample_tickets = [
            {"station_train_code": code, "from_station": "北京南", "to_station": "天津",
             "start_time": f"{8 + idx:02d}:00", "arrive_time": f"{8 + idx:02d}:35", "duration": "00:35"}
            for idx, code in enumerate(
                ["C2551", "G8918", "D9", "T1083", "K6285", "X1", "Z3", "N157", "V16", "S101"]
            )
        ]

        class _FakeClient:
            def __init__(self):
                self.cfg = types.SimpleNamespace(train_date=None)

            def query_tickets(self, fc: str, tc: str):
                self.queried = (fc, tc)
                return list(sample_tickets)

        fake_client = _FakeClient()

        @contextlib.contextmanager
        def _fake_session(_user_id: str):
            yield fake_client

        with patch.object(train_query.login_service, "load_station_codes",
                          return_value={"北京南": "VNP", "天津": "TJP"}), \
                patch.object(train_query.login_service, "authed_session", side_effect=_fake_session), \
                patch.object(train_query.login_service, "check_session_with_recovery", return_value=True):
            filtered = train_query.list_trains("u-test", "北京南", "天津", "2026-12-26")
            full = train_query.list_trains("u-test", "北京南", "天津", "2026-12-26", all_trains=True)

        self.assertEqual(
            [row["train_no"] for row in filtered["trains"]],
            ["C2551", "G8918", "D9", "T1083", "K6285", "X1"],
        )
        self.assertEqual(
            [row["train_no"] for row in full["trains"]],
            ["C2551", "G8918", "D9", "T1083", "K6285", "X1", "Z3", "N157", "V16", "S101"],
        )


class PatchSeatCodeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.patch_order_page = _load_script("patch_order_page_for_seat_test", "scripts/patch_order_page.py")
        cls.patch_seat_code = _load_script("patch_seat_code_test_mod", "scripts/patch_seat_code.py")
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.package_dir = Path(cls.temp_dir.name) / "ticket_app"
        shutil.copytree(ROOT / "vendor/12306FairTicket/ticket_app", cls.package_dir)
        cls.helpers_path = cls.package_dir / "helpers.py"
        cls.patch_order_page.patch_helpers(cls.helpers_path)
        cls.first_applied = cls.patch_seat_code.patch_helpers(cls.helpers_path)
        cls.package_name = "seat_code_patch_test_ticket_app"
        spec = importlib.util.spec_from_file_location(
            cls.package_name, cls.package_dir / "__init__.py",
            submodule_search_locations=[str(cls.package_dir)],
        )
        package = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = package
        spec.loader.exec_module(package)
        cls.helpers = importlib.import_module(cls.package_name + ".helpers")

    @classmethod
    def tearDownClass(cls):
        for name in list(sys.modules):
            if name == cls.package_name or name.startswith(cls.package_name + "."):
                del sys.modules[name]
        cls.temp_dir.cleanup()

    def test_patch_is_idempotent_and_rejects_unexpected_source(self):
        self.assertTrue(self.first_applied)
        self.assertFalse(self.patch_seat_code.patch_helpers(self.helpers_path))
        broken = Path(self.temp_dir.name) / "broken_helpers.py"
        broken.write_text("def _resolve_submit_seat_code(): pass\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.patch_seat_code.patch_helpers(broken)

    def test_standing_ticket_uses_second_class_code_for_new_emu_prefixes(self):
        for code in ("C2551", "G8918", "D9", "T1083", "K6285", "X1"):
            with self.subTest(train=code):
                self.assertEqual(
                    self.helpers._resolve_submit_seat_code("无座", {"station_train_code": code}),
                    "O",
                )

    def test_standing_ticket_uses_hard_seat_code_for_normal_speed_prefixes(self):
        for code in ("Z3", "N157", "V16"):
            with self.subTest(train=code):
                self.assertEqual(
                    self.helpers._resolve_submit_seat_code("无座", {"station_train_code": code}),
                    "1",
                )

    def test_standing_ticket_prefers_explicit_ticket_seat_inventory(self):
        self.assertEqual(
            self.helpers._resolve_submit_seat_code(
                "无座",
                {"station_train_code": "S101", "seats": {"edz": "无", "yz": "--"}},
            ),
            "O",
        )
        self.assertEqual(
            self.helpers._resolve_submit_seat_code(
                "无座",
                {"station_train_code": "T1083", "seats": {"edz": "--", "yz": "有"}},
            ),
            "1",
        )

    def test_non_standing_seats_keep_original_submit_codes(self):
        self.assertEqual(
            self.helpers._resolve_submit_seat_code("二等座", {"station_train_code": "T1083"}),
            "O",
        )
        self.assertEqual(
            self.helpers._resolve_submit_seat_code("一等座", {"station_train_code": "K6285"}),
            "M",
        )


if __name__ == "__main__":
    unittest.main()
