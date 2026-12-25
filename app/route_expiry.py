"""路线过期预警（per-user）：每天扫一次，剩 7 / 3 / 1 天的发 1 条 route_expiring 通知。

state 存在 data/users/<user_id>/route_expiry_state.json，跟 route 表同侧。
"""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime
from typing import Optional

from . import config as cfg
from . import notifier
from . import routes_store as rs
from .store import JSONStore

log = logging.getLogger("train.expiry")

_THRESHOLDS = (7, 3, 1)

_stores: dict[str, JSONStore] = {}
_stores_lock = threading.Lock()


def _store_for(user_id: str) -> JSONStore:
    with _stores_lock:
        s = _stores.get(user_id)
        if s is None:
            s = JSONStore(
                cfg.user_route_expiry_file(user_id),
                default={"version": 1, "notified": {}},
            )
            _stores[user_id] = s
        return s


def _read(user_id: str) -> dict:
    data = _store_for(user_id).read()
    if not isinstance(data, dict) or "notified" not in data:
        return {"version": 1, "notified": {}}
    return data


def _write(user_id: str, data: dict) -> None:
    data["version"] = 1
    _store_for(user_id).write(data)


def _key(route_name: str, expires_at: str, threshold: int) -> str:
    return f"{route_name}::{expires_at}::{threshold}"


def _parse_date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def check_for_user(user_id: str) -> None:
    """扫某 user 所有启用路线，按阈值推通知。"""
    today = date.today()
    routes = rs.list_routes(user_id)
    if not routes:
        return

    store = _store_for(user_id)
    with store.lock:
        data = _read(user_id)
        notified = data.get("notified") or {}
        to_send: list[tuple[dict, int, int, str]] = []

        for r in routes:
            if not r.get("enabled", True):
                continue
            exp_dt = _parse_date(r.get("expires_at"))
            if not exp_dt:
                continue
            days_left = (exp_dt - today).days
            if days_left < 0:
                continue
            for th in _THRESHOLDS:
                if days_left > th:
                    continue
                k = _key(r.get("name") or "?", r.get("expires_at"), th)
                if k in notified:
                    continue
                to_send.append((r, th, days_left, k))
                break

    delivered_keys: list[str] = []
    for r, threshold, days_left, k in to_send:
        title = f"⏰ 路线即将过期 · {r.get('name')} (剩 {days_left} 天)"
        if days_left == 0:
            urgency = "今天即过期"
        elif days_left == 1:
            urgency = "明天过期"
        else:
            urgency = f"还有 {days_left} 天"
        body = (
            f"路线：{r.get('name')} ({r.get('from')}→{r.get('to')})\n"
            f"车次：{'/'.join(r.get('trains') or []) or '-'}\n"
            f"过期日期：{r.get('expires_at')}（{urgency}）\n"
            f"过期后路线自动停止抢票。如需继续，请到 Web UI 续期或修改 expires_at。"
        )
        try:
            sent = notifier.push(user_id, "route_expiring", title, body)
            if notifier.was_accepted(sent) or notifier.skip_reason(user_id, "route_expiring") is not None:
                delivered_keys.append(k)
        except Exception:
            log.warning(
                "route_expiring 推送失败 user=%s route=%s threshold=%d",
                user_id, r.get("name"), threshold,
                exc_info=True,
            )

    if delivered_keys:
        with store.lock:
            data = _read(user_id)
            notified = data.get("notified") or {}
            now_iso = datetime.now().isoformat(timespec="seconds")
            for k in delivered_keys:
                notified[k] = now_iso
            data["notified"] = notified
            _write(user_id, data)


def check_all() -> None:
    """供 apscheduler 每天 09:00 调用：迭代所有用户跑 check_for_user。"""
    from . import whitelist_store
    for uid in whitelist_store.all_user_ids():
        try:
            check_for_user(uid)
        except Exception:
            log.warning("route_expiry.check_for_user user=%s 失败", uid, exc_info=True)
