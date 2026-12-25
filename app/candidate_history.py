"""候补购票尝试历史：每次 try_book_for_route 都落盘一条记录（per-user）。

存储 data/users/<user_id>/candidate_history.json。

设计目标：让"抢票失败后候补到底做了什么"在重启 / 通知漏失 / 内存丢失之后仍可追溯。
candidate_purchase 的 _attempted_keys 是内存 dedup，本模块独立于 dedup，专门做审计落盘。

attempt 与 grab_history.entry 通过 attempt_id 关联（grab_history.entry.candidate_attempt_id）。
"""
from __future__ import annotations

import secrets
import threading
from datetime import datetime
from typing import Optional

from . import config as cfg
from .store import JSONStore

MAX_ENTRIES = 500

_stores: dict[str, JSONStore] = {}
_stores_lock = threading.Lock()


def _store_for(user_id: str) -> JSONStore:
    with _stores_lock:
        s = _stores.get(user_id)
        if s is None:
            s = JSONStore(
                cfg.user_candidate_history_file(user_id),
                default={"version": 1, "attempts": []},
            )
            _stores[user_id] = s
    return s


def _read_raw(user_id: str) -> dict:
    data = _store_for(user_id).read()
    if not isinstance(data, dict) or "attempts" not in data:
        return {"version": 1, "attempts": []}
    return data


def _write_raw(user_id: str, data: dict) -> None:
    data["version"] = 1
    a = data.get("attempts", [])
    if len(a) > MAX_ENTRIES:
        a.sort(key=lambda e: e.get("finished_at") or e.get("started_at") or "", reverse=True)
        data["attempts"] = a[:MAX_ENTRIES]
    _store_for(user_id).write(data)


def _new_id() -> str:
    return datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(2)


def describe_result(attempt: dict) -> tuple[str, str]:
    """用本次候补留下的回执生成网页和通知共用的文字。"""
    step = attempt.get("step")
    if attempt.get("dry_run"):
        return "候补试跑（未下单）", ""
    if attempt.get("ok") is True:
        return "候补已提交", ""
    if attempt.get("ok") is False:
        # 老版本的 confirmHB 同时记录明确拒绝和网络异常。
        rejected = step in {"submitOrderRequest", "confirmHB"} and str(attempt.get("msg") or "").startswith("12306 拒绝")
        if step == "queryQueue" or rejected:
            return "候补未成功", ""
        if step in {"config", "stations_map", "auth", "query_tickets", "submitOrderRequest",
                    "getPassengerDTOs", "build_passengers", "passengerInitApi", "verification",
                    "order_check", "dedup"}:
            return "候补暂未提交", ""
    return "候补待核实", "请先到 12306 查看「候补订单」，暂勿重复提交。"


def record(
    *,
    user_id: str,
    route: dict,
    target_date: str,
    started_at: str,
    finished_at: str,
    result: dict,
    trigger: str,
    dry_run: bool,
    exception: Optional[str] = None,
) -> dict:
    """落盘一条 candidate attempt。

    result 是 candidate_purchase.try_book_for_route 的返回 dict（包含 ok / step / msg /
    order_no? / train_no?）。exception 仅在 try_book_for_route 自身抛异常时由调用方传入。
    """
    result = result or {}
    entry = {
        "id": _new_id(),
        "route_name": route.get("name"),
        "direction": route.get("direction"),
        "from": route.get("from"),
        "to": route.get("to"),
        "trains": list(route.get("trains") or []),
        "passengers": list(route.get("passengers") or []),
        "target_date": target_date,
        "started_at": started_at,
        "finished_at": finished_at,
        "ok": bool(result.get("ok")),
        "step": result.get("step"),
        "msg": result.get("msg"),
        "order_no": result.get("order_no"),
        "train_no": result.get("train_no"),
        "trigger": trigger,
        "dry_run": bool(dry_run),
        "exception": exception,
    }
    store = _store_for(user_id)
    with store.lock:
        data = _read_raw(user_id)
        data["attempts"].append(entry)
        _write_raw(user_id, data)
    return entry


def submitted_order_ids(user_id: str) -> set[str]:
    return {e["order_no"] for e in _read_raw(user_id)["attempts"]
            if e.get("ok") is True and not e.get("dry_run") and e.get("order_no")}


def get(user_id: str, attempt_id: str) -> Optional[dict]:
    for e in _read_raw(user_id)["attempts"]:
        if e.get("id") == attempt_id:
            return e
    return None


def list_all(user_id: str) -> list[dict]:
    """返回某用户的全部候补尝试记录快照。"""
    return list(_read_raw(user_id).get("attempts") or [])


def list_in_range(
    user_id: str, start: str, end: str, *, include_dry_run: bool = False,
) -> list[dict]:
    rows = _read_raw(user_id)["attempts"]
    out = []
    for e in rows:
        td = e.get("target_date")
        if not td or td < start or td > end:
            continue
        if not include_dry_run and e.get("dry_run"):
            continue
        out.append(e)
    out.sort(key=lambda e: e.get("finished_at") or "")
    return out


def for_route_target(user_id: str, route_name: str, target_date: str) -> list[dict]:
    """同一路线 + 目标日的所有候补尝试，按时间升序。用于调试与 dedup 校验。"""
    rows = [
        e for e in _read_raw(user_id)["attempts"]
        if e.get("route_name") == route_name and e.get("target_date") == target_date
    ]
    rows.sort(key=lambda e: e.get("started_at") or "")
    return rows
