"""京津清单刷新：成功更新、只收 C/G/D/T/K/X 动车组、过滤普速/市郊、失败保留旧清单。"""
import sys
import tempfile
import types
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import requests  # noqa: F401
except ImportError:
    stub = types.ModuleType("requests")
    stub.RequestException = type("RequestException", (Exception,), {})
    stub.exceptions = types.SimpleNamespace(RequestException=stub.RequestException)
    stub.Session = type("Session", (), {"request": lambda *a, **k: None})
    stub.sessions = types.SimpleNamespace(Session=stub.Session)
    sys.modules["requests"] = stub

from app import jingjin_catalog as catalog
from app.store import JSONStore


def _row(number, origin, destination):
    fields = [""] * 11
    fields[3], fields[6], fields[7] = number, origin, destination
    fields[8], fields[9] = "08:00", "08:40"
    return "|".join(fields)


class _Response:
    def __init__(self, payload=None):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


class _Session:
    def __init__(self, fail=False):
        self.headers = {}
        self.fail = fail

    def get(self, url, params=None, timeout=None):
        if url.endswith("/init"):
            return _Response()
        if self.fail:
            return _Response({"status": False, "messages": ["暂不可查"]})
        outward = params["leftTicketDTO.from_station"] == "BJP"
        if outward:
            rows = [
                _row("C2001", "YUP", "BII"),
                _row("D1001", "BUI", "TJP"),
                _row("T1083", "VNP", "TIP"),
                _row("K6285", "BUI", "FHP"),
                _row("X1", "VNP", "TJP"),
                _row("V1601", "FTP", "YLP"),
                _row("N157", "FTP", "TJP"),
                _row("Z3", "BJP", "TXP"),
                _row("S101", "BJP", "TJP"),
                _row("Y501", "BJP", "TJP"),
            ]
        else:
            rows = [
                _row("G8907", "BII", "BUI"),
                _row("V6062", "TXP", "FTP"),
            ]
        return _Response({
            "status": True,
            "data": {
                "result": rows,
                "map": {
                    "YUP": "亦庄",
                    "BII": "北辰",
                    "BUI": "北京通州",
                    "TJP": "天津",
                    "VNP": "北京南",
                    "TIP": "天津南",
                    "FHP": "滨海西",
                    "FTP": "北京丰台",
                    "YLP": "杨柳青",
                    "BJP": "北京",
                    "TXP": "天津西",
                },
            },
        })


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_store = catalog._store
        catalog._store = JSONStore(Path(self.temp.name) / "catalog.json", default={})

    def tearDown(self):
        catalog._store = self.old_store
        self.temp.cleanup()

    def test_refresh_discovers_stations_and_filters_non_emu(self):
        self.assertEqual(catalog.sample_dates(date(2026, 10, 8)),
                         ["2026-10-09", "2026-10-10", "2026-10-14"])
        data = catalog.refresh(session=_Session(), today=date(2026, 10, 8))
        beijing, tianjin = catalog.station_lists()
        self.assertIn("亦庄", beijing)
        self.assertIn("北京通州", beijing)
        self.assertIn("北辰", tianjin)
        self.assertIn("滨海西", tianjin)
        self.assertNotIn("杨柳青", tianjin)
        self.assertEqual(len(data["trains_by_date"]), 3)
        self.assertEqual(
            [r["train_no"] for r in data["trains_by_date"]["2026-10-09"]["BJP-TJP"]],
            ["C2001", "D1001", "T1083", "K6285", "X1"],
        )
        self.assertEqual(
            [r["train_no"] for r in data["trains_by_date"]["2026-10-09"]["TJP-BJP"]],
            ["G8907"],
        )
        self.assertNotIn("routes", data)

    def test_failed_refresh_preserves_previous_snapshot(self):
        previous = catalog.refresh(session=_Session(), today=date(2026, 10, 8))
        with self.assertRaises(RuntimeError):
            catalog.refresh(session=_Session(fail=True), today=date(2026, 10, 8))
        self.assertEqual(catalog.snapshot(), previous)


if __name__ == "__main__":
    unittest.main()
