"""未支付订单二次提醒（per-user）。

首次通知后约 3 分钟补提醒，之后每 5 分钟提醒；通知发送失败时 1 分钟后重试。
每分钟核对待支付状态，只有 12306 仍确认待支付才继续提醒。
付款截止时间以 12306 当前订单页面为准，不自行假定 30 分钟。

每个 user_id 独立一份 data/users/<user_id>/pending_payment.json。
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Iterable, Optional

from . import config as cfg
from . import notifier
from .store import JSONStore

log = logging.getLogger("train.payment")

_FIRST_DELAY = timedelta(minutes=3)
_REMIND_INTERVAL = timedelta(minutes=5)
_RETRY_DELAY = timedelta(minutes=1)

_stores: dict[str, JSONStore] = {}
_stores_lock = threading.Lock()


def _store_for(user_id: str) -> JSONStore:
    with _stores_lock:
        s = _stores.get(user_id)
        if s is None:
            s = JSONStore(
                cfg.user_pending_payment_file(user_id),
                default={"version": 1, "items": []},
            )
            _stores[user_id] = s
        return s


def _read(user_id: str) -> dict:
    data = _store_for(user_id).read()
    if not isinstance(data, dict) or "items" not in data:
        return {"version": 1, "items": []}
    return data


def _write(user_id: str, data: dict) -> None:
    data["version"] = 1
    _store_for(user_id).write(data)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _parse(iso: Optional[str]) -> Optional[datetime]:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso)
    except ValueError:
        return None


def list_items(user_id: str) -> list[dict]:
    return list(_read(user_id).get("items") or [])


def add(
    *,
    user_id: str,
    order_id: str,
    source: str,
    route_name: Optional[str],
    train_no: Optional[str],
    from_station: Optional[str],
    to_station: Optional[str],
    target_date: Optional[str],
    departure_time: Optional[str],
    seat_label: Optional[str],
    passenger: Optional[str],
    initial_notified: bool = True,
) -> dict:
    if not order_id:
        log.warning("payment_reminder.add: 缺少 order_id，跳过")
        return {}
    now = datetime.now()
    item = {
        "order_id": order_id,
        "source": source,
        "route_name": route_name,
        "train_no": train_no,
        "from": from_station,
        "to": to_station,
        "target_date": target_date,
        "departure_time": departure_time,
        "seat_label": seat_label,
        "passenger": passenger,
        "added_at": now.isoformat(timespec="seconds"),
        "next_remind_at": (now + (_FIRST_DELAY if initial_notified else _RETRY_DELAY)).isoformat(timespec="seconds"),
        "remind_count": 0,
        "schedule_version": 2,
    }
    store = _store_for(user_id)
    with store.lock:
        data = _read(user_id)
        items = data.get("items") or []
        existing = next((x for x in items if x.get("order_id") == order_id
                         and (x.get("source") == "candidate") == (source == "candidate")), None)
        if existing:
            return dict(existing)
        items.append(item)
        data["items"] = items
        _write(user_id, data)
    log.info("payment_reminder 登记 user=%s: %s (%s)", user_id, order_id, source)
    return item


def remove(user_id: str, order_id: str) -> bool:
    if not order_id:
        return False
    store = _store_for(user_id)
    with store.lock:
        data = _read(user_id)
        items = data.get("items") or []
        new_items = [x for x in items if x.get("order_id") != order_id]
        if len(new_items) == len(items):
            return False
        data["items"] = new_items
        _write(user_id, data)
    return True


def _format_body(item: dict, elapsed_min: int) -> tuple[str, str]:
    label = "候补订单" if item.get("source") == "candidate" else "购票订单"
    title = f"⚠️ {label}待支付 · {item.get('train_no') or '?'} {item.get('target_date') or ''}"
    od = f"{item.get('from') or '?'}→{item.get('to') or '?'}"
    body = (
        f"订单号：{item.get('order_id')}\n"
        f"路线：{item.get('route_name') or '-'}({od})\n"
        f"车次：{item.get('train_no') or '?'} "
        f"{item.get('departure_time') or ''} {item.get('seat_label') or ''}\n"
        f"乘车人：{item.get('passenger') or '-'}\n"
        f"{label}已生成 {elapsed_min} 分钟仍未支付，请尽快到 12306 完成支付。\n"
        "付款截止时间以 12306 订单页面显示为准，请立即查看。"
    )
    return title, body


def tick(user_id: str, pending_order_ids: Iterable[str], *, pending_candidate_ids: Optional[Iterable[str]] = None) -> None:
    """只处理已核实由工具下单且待支付的单号。候补查询不完整时保留其提醒。"""
    ordinary_pending = set(pending_order_ids)
    candidate_pending = None if pending_candidate_ids is None else set(pending_candidate_ids)
    now = datetime.now()

    store = _store_for(user_id)
    with store.lock:
        data = _read(user_id)
        items = data.get("items") or []
        kept: list[dict] = []
        to_notify: list[tuple[dict, int]] = []
        dirty = False

        for item in items:
            pending = candidate_pending if item.get("source") == "candidate" else ordinary_pending
            if pending is None:
                # 候补查询失败时保留其原提醒，不误删、不按旧状态催付款。
                kept.append(item)
                continue
            oid = item.get("order_id")
            if oid not in pending:
                log.info("payment_reminder 移除 user=%s %s（不在程序待支付订单中）", user_id, oid)
                dirty = True
                continue

            added = _parse(item.get("added_at"))
            if not added:
                kept.append(item)
                continue

            next_at = _parse(item.get("next_remind_at"))
            if item.get("schedule_version") != 2:
                if next_at and not item.get("remind_count"):
                    next_at = min(next_at, added + _FIRST_DELAY)
                    item = {**item, "next_remind_at": next_at.isoformat(timespec="seconds")}
                item = {**item, "schedule_version": 2}
                dirty = True
            if next_at and now >= next_at:
                elapsed_min = max(0, int((now - added).total_seconds() // 60))
                to_notify.append((dict(item), elapsed_min))
                item = {
                    **item,
                    "next_remind_at": (now + _REMIND_INTERVAL).isoformat(timespec="seconds"),
                }
                dirty = True

            kept.append(item)

        if dirty:
            data["items"] = kept
            _write(user_id, data)

    for item, elapsed_min in to_notify:
        accepted = False
        retry = False
        try:
            title, body = _format_body(item, elapsed_min)
            result = notifier.push(user_id, "payment_pending", title, body)
            accepted = notifier.was_accepted(result)
            retry = bool(result.get("results")) and not accepted
        except Exception:
            retry = True
            log.warning("payment_pending 推送失败 user=%s oid=%s",
                        user_id, item.get("order_id"), exc_info=True)
        with store.lock:
            data = _read(user_id)
            for current in data.get("items") or []:
                if current.get("order_id") == item.get("order_id") and current.get("source") == item.get("source"):
                    if accepted:
                        current["remind_count"] = int(current.get("remind_count") or 0) + 1
                    if retry:
                        current["next_remind_at"] = (now + _RETRY_DELAY).isoformat(timespec="seconds")
                    break
            _write(user_id, data)
