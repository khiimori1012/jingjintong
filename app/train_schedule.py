"""抢票前的车次发车时间补全（per-user）。"""
from __future__ import annotations

import logging
from datetime import date, timedelta

from . import routes_store as rs
from . import train_query

log = logging.getLogger("train.schedule")


def backfill_route(user_id: str, route: dict) -> None:
    """补单条路线缺失的车次发车时间。只向最新配置合并时刻，不覆盖用户刚改的开关或路线设置。"""
    sched = dict(route.get("schedule") or {})
    missing = [tn for tn in (route.get("trains") or []) if tn not in sched]
    if not missing:
        return

    query_date = (date.today() + timedelta(days=7)).isoformat()
    try:
        res = train_query.list_trains(user_id, route["from"], route["to"], query_date)
    except Exception as e:
        log.warning("backfill_route user=%s %s→%s 查询失败: %s",
                    user_id, route["from"], route["to"], e)
        return

    time_map = {t["train_no"]: t["from_time"] for t in res.get("trains", [])}
    add = {tn: time_map[tn] for tn in missing if time_map.get(tn)}
    if not add:
        return

    sched.update(add)
    route["schedule"] = sched
    name = route.get("name")
    if not name:
        return
    try:
        store = rs._store_for(user_id)
        with store.lock:
            latest = rs.get_route(user_id, name)
            if not latest:
                return
            if latest.get("from") != route.get("from") or latest.get("to") != route.get("to"):
                return
            merged_sched = dict(latest.get("schedule") or {})
            changed = False
            for tn, dep_time in add.items():
                if tn in (latest.get("trains") or []) and tn not in merged_sched:
                    merged_sched[tn] = dep_time
                    changed = True
            if changed:
                latest["schedule"] = merged_sched
                rs.upsert_route(user_id, latest)
    except Exception as e:
        log.warning("backfill_route user=%s %s 写回失败: %s", user_id, name, e)
