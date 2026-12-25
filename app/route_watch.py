"""每天核对已开放预售的路线车次；只提醒，不改路线或候补。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import logging
from zoneinfo import ZoneInfo

import requests

from . import config as cfg
from . import grab_history, grab_runner, jingjin_catalog, notifier, presale
from . import routes_store, whitelist_store
from .store import JSONStore

log = logging.getLogger("train.route_watch")

_TZ = ZoneInfo("Asia/Shanghai")
_store = JSONStore(cfg.ROUTE_WATCH_FILE, default={"items": {}})


def needs_refresh(today: date | None = None) -> bool:
    current = (today or datetime.now(_TZ).date()).isoformat()
    data = _store.read()
    return not str(data.get("updated_at") or "").startswith(current)


def _watched_routes(today: date) -> list[tuple[str, dict, str]]:
    """昨天开售的目标日，以及尚未乘车且曾抢票未成功的目标日。"""
    lower = today + timedelta(days=1)
    latest_open = today + timedelta(days=max(0, presale.advance_days() - 1))
    if latest_open < lower:
        return []
    sale_day = today - timedelta(days=1)
    latest_target = latest_open.isoformat()
    seen: set[tuple[str, str, str]] = set()
    out: list[tuple[str, dict, str]] = []
    for user_id in whitelist_store.all_user_ids():
        history = grab_history.list_in_range(user_id, lower.isoformat(), latest_target)
        failed_dates: dict[str, set[str]] = {}
        for entry in history:
            if entry.get("status") == "failed":
                failed_dates.setdefault(entry.get("route_name") or "", set()).add(entry["target_date"])
        for route in routes_store.list_routes(user_id):
            if not route.get("enabled", True):
                continue
            dates = set(failed_dates.get(route["name"], set()))
            if route.get("mode") == "oneshot":
                target = route.get("expires_at") or ""
                if lower.isoformat() <= target <= latest_target:
                    dates.add(target)
            else:
                try:
                    if grab_runner.scheduled_skip_reason(user_id, route, latest_open, sale_day) is None:
                        dates.add(latest_target)
                except NotImplementedError:
                    pass
            for target in sorted(dates):
                key = (user_id, route["name"], target)
                if key not in seen:
                    seen.add(key)
                    out.append((user_id, route, target))
    return out


def _jingjin_direction(route: dict) -> str | None:
    """按实际出发/到达站所属城市确定京津查询方向；非京津跨城路线不走京津监控，避免误报车次缺失。"""
    beijing, tianjin = jingjin_catalog.station_lists()
    bj_set, tj_set = set(beijing), set(tianjin)
    origin, dest = route.get("from"), route.get("to")
    if origin in bj_set and dest in tj_set:
        return "BJP-TJP"
    if origin in tj_set and dest in bj_set:
        return "TJP-BJP"
    if origin or dest:
        return None
    return "BJP-TJP" if route.get("direction") == "home" else "TJP-BJP"


def refresh(session: requests.Session | None = None, today: date | None = None) -> dict:
    current = today or datetime.now(_TZ).date()
    watch = [(u, r, t) for u, r, t in _watched_routes(current) if _jingjin_direction(r) is not None]
    if not watch:
        previous = _store.read()
        _store.write({"updated_at": datetime.now(_TZ).isoformat(timespec="seconds"),
                      "items": previous.get("items") or {}})
        return {"checked": 0, "alerts": 0}
    own_session = session is None
    s = session or requests.Session()
    s.headers.update({
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://kyfw.12306.cn/otn/leftTicket/init?linktypeid=dc",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    })
    try:
        response = s.get("https://kyfw.12306.cn/otn/leftTicket/init", timeout=12)
        response.raise_for_status()
        queries: dict[tuple[str, str], list[dict]] = {}
        for _, route, target in watch:
            direction = _jingjin_direction(route)
            assert direction is not None
            key = (target, direction)
            if key not in queries:
                fc, tc = jingjin_catalog._CITY_CODES[0 if direction == "BJP-TJP" else 1]
                queries[key] = jingjin_catalog._query(s, target, fc, tc)

        previous = _store.read()
        old_items = previous.get("items") or {}
        items = {key: value for key, value in old_items.items()
                 if isinstance(value, dict) and value.get("date", "") >= current.isoformat()}
        alert_count = 0
        all_delivered = True

        def _deliver(uid: str, title: str, body: str) -> bool:
            try:
                sent = notifier.push(uid, "train_update", title, body)
            except Exception:
                log.warning("route_watch 推送失败 user=%s title=%s", uid, title, exc_info=True)
                return False
            return notifier.was_accepted(sent) or notifier.skip_reason(uid, "train_update") is not None

        for user_id, route, target in watch:
            direction = _jingjin_direction(route)
            assert direction is not None
            rows = [r for r in queries[(target, direction)]
                    if r["from_station"] == route.get("from") and r["to_station"] == route.get("to")]
            current_trains = {r["train_no"]: r for r in rows}
            key = "|".join((user_id, route["name"], target, route["from"], route["to"]))
            prior = old_items.get(key) or {}
            former = prior.get("trains") or {}
            selected = {str(no).upper() for no in route.get("trains") or []}
            scheduled = {str(no).upper(): start for no, start in (route.get("schedule") or {}).items()}
            missing = sorted(selected - current_trains.keys())
            moved = sorted(
                f"{no} {scheduled[no]}→{current_trains[no]['from_time']}"
                for no in selected & current_trains.keys()
                if scheduled.get(no) and scheduled[no] != current_trains[no]["from_time"]
            )
            changed_arrival = sorted(
                f"{no} {former[no]['to_time']}→{current_trains[no]['to_time']}"
                for no in selected & current_trains.keys() & former.keys()
                if former[no].get("to_time") and former[no]["to_time"] != current_trains[no]["to_time"]
            )
            added = sorted(current_trains.keys() - former.keys() - selected) if former else []
            problem = "；".join(filter(None, [
                f"未查到所选车次：{'、'.join(missing)}" if missing else "",
                f"发车时间有变化：{'、'.join(moved)}" if moved else "",
                f"到站时间有变化：{'、'.join(changed_arrival)}" if changed_arrival else "",
            ]))
            saved_problem = problem
            saved_trains = current_trains
            if problem and problem != prior.get("problem"):
                ok = _deliver(
                    user_id,
                    f"⚠️ 目标车次有变化 · {target} {route['name']}",
                    f"{route['from']}→{route['to']}：{problem}。请到 12306 核实；路线未自动修改。",
                )
                if ok:
                    alert_count += 1
                else:
                    saved_problem = prior.get("problem") or ""
                    all_delivered = False
            if added:
                shown = "、".join(added[:6])
                suffix = f"等 {len(added)} 趟" if len(added) > 6 else ""
                ok = _deliver(
                    user_id,
                    f"🚆 查询中新出现车次 · {target} {route['name']}",
                    f"{route['from']}→{route['to']}：{shown}{suffix}。这不代表有余票，请到 12306 查看；路线和候补未自动修改。",
                )
                if ok:
                    alert_count += 1
                else:
                    saved_trains = former
                    all_delivered = False
            items[key] = {"date": target, "trains": saved_trains, "problem": saved_problem}
        updated_at = (
            datetime.now(_TZ).isoformat(timespec="seconds")
            if all_delivered else previous.get("updated_at")
        )
        _store.write({"updated_at": updated_at, "items": items})
        return {"checked": len(watch), "alerts": alert_count}
    finally:
        if own_session:
            s.close()
