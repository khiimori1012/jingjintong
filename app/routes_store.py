"""routes.json 的 CRUD（多租户）。

存储位置 v0.7+：data/users/<user_id>/routes.json，每个 user_id 独立一份。

routes.json schema (v6)：见 README / 模块底部 schema 注释；schema 本身没改，
只是文件路径从全局 `data/routes.json` 变成了 per-user。

调度基于 chinese_calendar 智能日历，按 mode 分叉：
  - mode=holiday + direction=home → 仅在『工作日 → 休息日』触发（节前回家）
  - mode=holiday + direction=work → 仅在『休息日 → 工作日』触发（节后返京）
  - mode=daily   + 任意 direction → 仅在工作日触发（每天通勤）
  - mode=oneshot                  → 自然日永远不触发；仅 calendar_overrides force 时触发
"""
from __future__ import annotations

import re
import threading
from datetime import date, timedelta
from typing import Optional

from . import config as cfg
from .fairticket_config import format_choose_seats
from .store import JSONStore

VALID_NAME = re.compile(r"^[a-z0-9_-]{1,40}$")
RESERVED_NAMES = {"seed", "query", "probe"}
ALLOWED_FIELDS = {
    "name", "mode", "direction", "from", "to", "trains",
    "start_at", "lead_minutes", "seats", "choose_seats",
    "passengers", "use_candidate", "expires_at", "enabled",
    "schedule",
}
ALLOWED_MODES = {"holiday", "daily", "oneshot"}
TRAIN_PREFIX = cfg.EMU_TRAIN_PREFIX_RE
HHMM = re.compile(r"^\d{2}:\d{2}$")
ALLOWED_SEAT_TYPES = {"二等座", "一等座", "无座"}
CHOOSE_SEATS_PATTERN = re.compile(r"^([A-F]+|([1-9][A-F])+)?$")

_stores: dict[str, JSONStore] = {}
_stores_lock = threading.Lock()


class StoreError(Exception):
    pass


def _store_for(user_id: str) -> JSONStore:
    with _stores_lock:
        s = _stores.get(user_id)
        if s is None:
            s = JSONStore(cfg.user_routes_file(user_id), default={"version": 6, "routes": []})
            _stores[user_id] = s
        return s


def _read_raw(user_id: str) -> dict:
    data = _store_for(user_id).read()
    if not isinstance(data, dict) or "routes" not in data:
        return {"version": 6, "routes": []}
    return data


def _write_raw(user_id: str, data: dict) -> None:
    data["version"] = 6
    _store_for(user_id).write(data)


def _migrate(r: dict) -> dict:
    """给老数据补默认值 + 字段迁移（持续追加）。"""
    r.setdefault("seats", ["二等座"])
    r.setdefault("choose_seats", "")
    r.setdefault("lead_minutes", 5)
    r.setdefault("enabled", True)
    r.setdefault("use_candidate", False)
    r.setdefault("expires_at", None)
    r.setdefault("schedule", {})
    if "passengers" not in r:
        old = r.get("passenger")
        r["passengers"] = [old] if old else []
    r.pop("passenger", None)
    if "direction" not in r:
        old_d = r.pop("smart_direction", None)
        if old_d == "return":
            r["direction"] = "work"
        elif old_d == "outbound":
            r["direction"] = "home"
        else:
            from_st = r.get("from", "")
            r["direction"] = "home" if from_st.startswith("北京") else "work"
    r.pop("smart_direction", None)
    r.pop("weekdays", None)
    if r.get("mode") not in ALLOWED_MODES:
        r["mode"] = "holiday"
    return r


def list_routes(user_id: str) -> list[dict]:
    return [_migrate(r) for r in _read_raw(user_id)["routes"]]


def get_route(user_id: str, name: str) -> Optional[dict]:
    for r in list_routes(user_id):
        if r["name"] == name:
            return r
    return None


def oneshot_finished(route: dict, today: date | None = None) -> bool:
    """临时任务的起售日已经结束。"""
    if route.get("mode") != "oneshot":
        return False
    try:
        target = date.fromisoformat(route.get("expires_at") or "")
    except (TypeError, ValueError):
        return False
    from . import presale
    return target - timedelta(days=presale.advance_days()) < (today or date.today())


def expire_oneshot_routes(user_id: str, today: date | None = None) -> list[str]:
    """起售日过后停用临时任务，保留任务和抢票历史。"""
    store = _store_for(user_id)
    ended: list[str] = []
    with store.lock:
        data = _read_raw(user_id)
        for route in data["routes"]:
            if route.get("enabled", True) and oneshot_finished(route, today):
                route["enabled"] = False
                ended.append(route["name"])
        if ended:
            _write_raw(user_id, data)
    return ended


def _validate(user_id: str, route: dict) -> dict:
    if not route.get("from") or not route.get("to"):
        raise StoreError("from / to 不能为空")
    if route["from"] == route["to"]:
        raise StoreError("from 和 to 不能相同")

    mode = route.get("mode") or "holiday"
    if mode not in ALLOWED_MODES:
        raise StoreError(f"mode 必须是 {sorted(ALLOWED_MODES)} 之一")
    route["mode"] = mode

    direction = route.get("direction", "home")
    if direction not in ("home", "work"):
        raise StoreError("direction 必须是 home 或 work")
    route["direction"] = direction

    name = (route.get("name") or "").strip()
    if not name:
        existing = {r["name"] for r in _read_raw(user_id)["routes"]}
        n = 1
        while True:
            candidate = f"{direction}-{n}"
            if candidate not in existing:
                name = candidate
                break
            n += 1
    if not VALID_NAME.match(name):
        raise StoreError(f"name 必须匹配 {VALID_NAME.pattern}")
    if name in RESERVED_NAMES:
        raise StoreError(f"任务名称 {name!r} 为系统保留名称，请换一个名称")
    route["name"] = name

    trains = route.get("trains") or []
    if not isinstance(trains, list) or not trains:
        raise StoreError("trains 至少 1 个车次")
    for t in trains:
        if not isinstance(t, str) or not TRAIN_PREFIX.match(t):
            raise StoreError(f"车次 {t!r} 不符合规范：仅支持 C/G/D/T/K/X 字头（城际/高铁/动车）")

    from . import sale_time
    start_at = (route.get("start_at") or "").strip()
    if not start_at:
        try:
            start_at = sale_time.resolve_start_at(route["from"])
        except ValueError as e:
            raise StoreError(str(e))
    if not re.match(r"^\d{2}:\d{2}(:\d{2})?$", start_at):
        raise StoreError("start_at 必须是 HH:MM 或 HH:MM:SS")
    if len(start_at) == 5:
        start_at = start_at + ":00"
    from datetime import datetime
    try:
        datetime.strptime(start_at, "%H:%M:%S")
    except ValueError:
        raise StoreError("start_at 不是有效时间") from None
    route["start_at"] = start_at

    lead = route.get("lead_minutes", 5)
    if isinstance(lead, bool) or not isinstance(lead, int) or not 0 <= lead <= 60:
        raise StoreError("lead_minutes 必须是 0-60 的整数")

    seats = route.get("seats") or ["二等座"]
    invalid = [s for s in seats if s not in ALLOWED_SEAT_TYPES]
    if invalid:
        raise StoreError(f"席别只允许 {sorted(ALLOWED_SEAT_TYPES)}，不支持 {invalid}")
    route["seats"] = seats

    choose_seats = (route.get("choose_seats") or "").upper()
    if not CHOOSE_SEATS_PATTERN.match(choose_seats):
        raise StoreError("choose_seats 格式错误，应是 'ACF' 这样的字母组合或 '1A2B' 排号+字母")
    route["choose_seats"] = choose_seats

    passengers = route.get("passengers") or []
    if not isinstance(passengers, list):
        raise StoreError("passengers 必须是数组")
    if len(passengers) > 5:
        raise StoreError("passengers 最多 5 人")
    route["passengers"] = [p.strip() for p in passengers if p and p.strip()]
    passenger_count = len(route["passengers"]) or (1 if cfg.PASSENGER_NAME_DEFAULT else 0)
    if passenger_count:
        try:
            format_choose_seats(choose_seats, passenger_count)
        except ValueError as exc:
            raise StoreError(str(exc)) from None

    route["use_candidate"] = bool(route.get("use_candidate", False))

    sched = route.get("schedule") or {}
    if not isinstance(sched, dict):
        raise StoreError("schedule 必须是 {车次: HH:MM} 字典")
    train_set = set(trains)
    cleaned: dict[str, str] = {}
    for k, v in sched.items():
        if k not in train_set:
            continue
        if not isinstance(v, str) or not HHMM.match(v):
            raise StoreError(f"schedule[{k}] 必须是 HH:MM 字符串")
        try:
            datetime.strptime(v, "%H:%M")
        except ValueError:
            raise StoreError(f"schedule[{k}] 不是有效时间") from None
        cleaned[k] = v
    route["schedule"] = cleaned

    duration = route.pop("duration_days", None)
    if duration is not None and duration != "":
        from datetime import date, timedelta
        try:
            days_val = int(duration)
            if isinstance(duration, bool) or not 1 <= days_val <= 3660:
                raise ValueError
            route["expires_at"] = (date.today() + timedelta(days=days_val)).isoformat()
        except (TypeError, ValueError, OverflowError):
            raise StoreError("duration_days 必须是 1-3660 的整数") from None
    elif "expires_at" in route and route["expires_at"]:
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(route["expires_at"])):
            raise StoreError("expires_at 必须是 YYYY-MM-DD 或 null")
        from datetime import date
        try:
            date.fromisoformat(str(route["expires_at"]))
        except ValueError:
            raise StoreError("expires_at 不是有效日期") from None
    else:
        route["expires_at"] = None

    route.setdefault("enabled", True)
    return {k: route[k] for k in ALLOWED_FIELDS if k in route}


def upsert_route(user_id: str, route: dict) -> dict:
    store = _store_for(user_id)
    with store.lock:
        route = _validate(user_id, dict(route))
        data = _read_raw(user_id)
        for i, r in enumerate(data["routes"]):
            if r["name"] == route["name"]:
                data["routes"][i] = route
                _write_raw(user_id, data)
                return route
        data["routes"].append(route)
        _write_raw(user_id, data)
    return route


def set_enabled(user_id: str, name: str, enabled: bool) -> Optional[dict]:
    store = _store_for(user_id)
    with store.lock:
        data = _read_raw(user_id)
        for i, r in enumerate(data["routes"]):
            if r["name"] == name:
                if enabled and oneshot_finished(r):
                    raise StoreError("临时任务的起售日已结束，请编辑或新建任务并选择新的乘车日期")
                data["routes"][i]["enabled"] = bool(enabled)
                _write_raw(user_id, data)
                return _migrate(data["routes"][i])
        return None


def delete_route(user_id: str, name: str) -> bool:
    store = _store_for(user_id)
    with store.lock:
        data = _read_raw(user_id)
        before = len(data["routes"])
        data["routes"] = [r for r in data["routes"] if r["name"] != name]
        _write_raw(user_id, data)
        return len(data["routes"]) < before


def cron_for(route: dict) -> str:
    """智能日历模式 → cron 每天 * 触发，是否真抢由 grab_runner 内部判定。"""
    from datetime import datetime, timedelta
    t = datetime.strptime(route["start_at"], "%H:%M:%S") - timedelta(minutes=route.get("lead_minutes", 5))
    return f"{t.minute} {t.hour} * * *"


def sync_station_sale_times(changes: list[dict[str, str]]) -> dict[str, list[str]]:
    """只调整仍使用原车站开售时间的路线；自定时间保持不动。"""
    from . import whitelist_store

    by_station = {
        row["station"]: (f"{row['from']}:00", f"{row['to']}:00")
        for row in changes if row.get("from") and row.get("to")
    }
    updated: dict[str, list[str]] = {}
    for user_id in whitelist_store.all_user_ids():
        store = _store_for(user_id)
        with store.lock:
            data = _read_raw(user_id)
            names: list[str] = []
            for route in data["routes"]:
                times = by_station.get(route.get("from"))
                if times and route.get("start_at") == times[0]:
                    route["start_at"] = times[1]
                    names.append(route["name"])
            if names:
                _write_raw(user_id, data)
                updated[user_id] = names
    return updated
