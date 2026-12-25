"""按日期 + 路线的抢票行为覆盖（per-user）。

存储 data/users/<user_id>/calendar_overrides.json，结构 (v2)：
{
  "version": 2,
  "overrides": {
    "2026-05-23": {"home-1": "skip"},
    "2026-05-30": {"work-1": "force"}
  }
}

语义：
  - 未配置 → 走 grab_runner 中 mode/方向自然 classify 判断
  - "skip"  → 该 (date, route_name) 不抢
  - "force" → 该 (date, route_name) 必抢（绕过 holiday/daily 模式的自然判断）
"""
from __future__ import annotations

import re
import threading
from typing import Optional

from . import config as cfg
from .store import JSONStore

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ROUTE_NAME_RE = re.compile(r"^[a-z0-9_-]{1,40}$")
ALLOWED_ACTIONS = {"skip", "force"}
CURRENT_VERSION = 2

_stores: dict[str, JSONStore] = {}
_stores_lock = threading.Lock()


def _store_for(user_id: str) -> JSONStore:
    with _stores_lock:
        s = _stores.get(user_id)
        if s is None:
            s = JSONStore(
                cfg.user_calendar_overrides_file(user_id),
                default={"version": CURRENT_VERSION, "overrides": {}},
                sort_keys=True,
            )
            _stores[user_id] = s
        return s


def _read_raw(user_id: str) -> dict:
    data = _store_for(user_id).read()
    if not isinstance(data, dict) or "overrides" not in data:
        return {"version": CURRENT_VERSION, "overrides": {}}
    if not isinstance(data["overrides"], dict):
        data["overrides"] = {}
    if data.get("version", 1) < CURRENT_VERSION:
        data = _migrate_v1_to_v2(user_id, data)
    return data


def _migrate_v1_to_v2(user_id: str, data: dict) -> dict:
    """v1 (direction-keyed) → v2 (route_name-keyed)，仅在 per-user 旧数据迁移时跑。"""
    if not data.get("overrides"):
        data["version"] = CURRENT_VERSION
        return data
    try:
        from . import routes_store
        routes = routes_store.list_routes(user_id)
    except Exception:
        routes = []
    by_dir: dict[str, list[str]] = {"home": [], "work": []}
    for r in routes:
        if r.get("enabled", True):
            d = r.get("direction")
            if d in by_dir:
                by_dir[d].append(r["name"])
    new_overrides: dict[str, dict[str, str]] = {}
    for date, cell in data["overrides"].items():
        if not isinstance(cell, dict):
            continue
        new_cell: dict[str, str] = {}
        for k, action in cell.items():
            if k in ("home", "work"):
                for name in by_dir[k]:
                    new_cell[name] = action
            elif ROUTE_NAME_RE.match(k):
                new_cell[k] = action
        if new_cell:
            new_overrides[date] = new_cell
    data["overrides"] = new_overrides
    data["version"] = CURRENT_VERSION
    return data


def _write_raw(user_id: str, data: dict) -> None:
    data["version"] = CURRENT_VERSION
    _store_for(user_id).write(data)


def get_all(user_id: str) -> dict[str, dict[str, str]]:
    return dict(_read_raw(user_id)["overrides"])


def _validate_iso_date(value: str, label: str = "date") -> str:
    from datetime import date as _date
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise ValueError(f"{label} 必须是 YYYY-MM-DD")
    try:
        _date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{label} 不是有效的日历日期") from None
    return value


def get_in_range(user_id: str, start: str, end: str) -> dict[str, dict[str, str]]:
    _validate_iso_date(start, "start")
    _validate_iso_date(end, "end")
    out = {}
    for d, v in _read_raw(user_id)["overrides"].items():
        if start <= d <= end:
            out[d] = dict(v)
    return out


def get_for(user_id: str, target_date: str, route_name: str) -> Optional[str]:
    cell = _read_raw(user_id)["overrides"].get(target_date) or {}
    return cell.get(route_name)


def set_override(user_id: str, date: str, route_name: str, action: str) -> dict:
    _validate_iso_date(date)
    if not route_name or not ROUTE_NAME_RE.match(route_name):
        raise ValueError(f"route_name 不合法：{route_name!r}")
    if action not in ALLOWED_ACTIONS:
        raise ValueError(f"action 必须是 {sorted(ALLOWED_ACTIONS)}")
    store = _store_for(user_id)
    with store.lock:
        data = _read_raw(user_id)
        cell = data["overrides"].setdefault(date, {})
        cell[route_name] = action
        _write_raw(user_id, data)
        return {"date": date, **cell}


def set_oneshot_date(user_id: str, date: str, route_name: str) -> None:
    """临时任务只保留一个强制触发日期。"""
    _validate_iso_date(date)
    if not route_name or not ROUTE_NAME_RE.match(route_name):
        raise ValueError(f"route_name 不合法：{route_name!r}")
    store = _store_for(user_id)
    with store.lock:
        data = _read_raw(user_id)
        for day, cell in list(data["overrides"].items()):
            cell.pop(route_name, None)
            if not cell:
                data["overrides"].pop(day)
        data["overrides"].setdefault(date, {})[route_name] = "force"
        _write_raw(user_id, data)


def clear_override(user_id: str, date: str, route_name: str) -> bool:
    _validate_iso_date(date)
    if not route_name or not ROUTE_NAME_RE.match(route_name):
        raise ValueError(f"route_name 不合法：{route_name!r}")
    store = _store_for(user_id)
    with store.lock:
        data = _read_raw(user_id)
        cell = data["overrides"].get(date)
        if not cell or route_name not in cell:
            return False
        cell.pop(route_name, None)
        if not cell:
            data["overrides"].pop(date, None)
        _write_raw(user_id, data)
        return True


def purge_before(user_id: str, cutoff: str) -> int:
    if not DATE_RE.match(cutoff):
        raise ValueError("cutoff 必须是 YYYY-MM-DD")
    store = _store_for(user_id)
    with store.lock:
        data = _read_raw(user_id)
        before = len(data["overrides"])
        data["overrides"] = {d: v for d, v in data["overrides"].items() if d >= cutoff}
        removed = before - len(data["overrides"])
        if removed:
            _write_raw(user_id, data)
        return removed


def drop_for_route(user_id: str, route_name: str) -> int:
    if not ROUTE_NAME_RE.match(route_name):
        raise ValueError(f"route_name 不合法：{route_name!r}")
    store = _store_for(user_id)
    with store.lock:
        data = _read_raw(user_id)
        removed = 0
        empty_dates = []
        for d, cell in data["overrides"].items():
            if route_name in cell:
                cell.pop(route_name)
                removed += 1
                if not cell:
                    empty_dates.append(d)
        for d in empty_dates:
            data["overrides"].pop(d, None)
        if removed:
            _write_raw(user_id, data)
        return removed
