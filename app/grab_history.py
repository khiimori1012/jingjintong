"""抢票历史：记录每次 run_route 的结果，按 target_date 索引（per-user）。

存储 data/users/<user_id>/grab_history.json，跟随 routes.json 一起持久化在 Docker volume。

schema 跟单租户期一致（见 module 底部 docstring 历史记录），仅文件路径变化。
"""
from __future__ import annotations

import re
import secrets
import threading
from datetime import datetime
from typing import Optional

from . import config as cfg
from .store import JSONStore

MAX_ENTRIES = 500

_stores: dict[str, JSONStore] = {}
_stores_lock = threading.Lock()
_migrated_users: set[str] = set()


def _store_for(user_id: str) -> JSONStore:
    with _stores_lock:
        s = _stores.get(user_id)
        if s is None:
            s = JSONStore(
                cfg.user_grab_history_file(user_id),
                default={"version": 1, "history": []},
            )
            _stores[user_id] = s
    _maybe_migrate_legacy_status(user_id, s)
    return s


def _maybe_migrate_legacy_status(user_id: str, store: JSONStore) -> None:
    """v0.7 以前所有 returncode!=0 都被记成 status='error'，用 summary 重新分类一次。
    幂等：跑过一次就跳。"""
    if user_id in _migrated_users:
        return
    with store.lock:
        if user_id in _migrated_users:
            return
        data = store.read()
        if not isinstance(data, dict) or "history" not in data:
            _migrated_users.add(user_id)
            return
        changed = False
        for e in data["history"]:
            if e.get("status") != "error":
                continue
            summary = e.get("summary") or ""
            if _RE_FAIL_TIMEOUT.search(summary) or "[ORDER_RESULT_UNCERTAIN]" in summary:
                continue
            if _RE_FAIL_MAX.search(summary) or _RE_FAIL_STOP.search(summary):
                e["status"] = "failed"
                changed = True
            elif _RE_LOGIN_QR_EXPIRED.search(summary):
                e["status"] = "login_required"
                changed = True
        if changed:
            store.write(data)
        _migrated_users.add(user_id)


def _read_raw(user_id: str) -> dict:
    data = _store_for(user_id).read()
    if not isinstance(data, dict) or "history" not in data:
        return {"version": 1, "history": []}
    return data


def _write_raw(user_id: str, data: dict) -> None:
    data["version"] = 1
    h = data.get("history", [])
    if len(h) > MAX_ENTRIES:
        h.sort(key=lambda e: e.get("finished_at") or e.get("started_at") or "", reverse=True)
        data["history"] = h[:MAX_ENTRIES]
    _store_for(user_id).write(data)


def _new_id() -> str:
    return datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(2)


# ---- 从 FairTicket 日志中抽信息 ----

_RE_FOUND = re.compile(
    r"发现票源:\s*(\S+)\s+(\d{1,2}:\d{2})-(\d{1,2}:\d{2})\s+(\S+)\s+(\S+)\s+余票:(\S+)"
)
_RE_SUBMIT = re.compile(r"开始提交订单:\s*(\S+)\s+(\S+)")
_RE_SUCCESS = re.compile(r"抢票成功，订单号:\s*([A-Za-z0-9]+)")
_RE_FAIL_MAX = re.compile(r"已达到最大重试次数")
_RE_FAIL_STOP = re.compile(r"已到 STOP_AT|\[EARLY_STOP_FOR_CANDIDATE\]")
_RE_FAIL_TIMEOUT = re.compile(r"出票等待超时")
_RE_LOGIN_QR_EXPIRED = re.compile(r"二维码已过期|需要扫码登录|登录已失效")
_RE_RETRY_COUNT = re.compile(r"第\s*(\d+)\s*/\s*\d+\s*次查询余票")
_ORDER_PAGE_FAILED = "[ORDER_PAGE_PARSE_FAILED]"
_FINAL_CONFIRM_STARTED = "[FINAL_CONFIRM_STARTED]"
_FINAL_CONFIRM_REJECTED = "[FINAL_CONFIRM_REJECTED]"
_ORDER_PRECONFIRM_FAILED = "[ORDER_PRECONFIRM_FAILED]"
_ORDER_RESULT_UNCERTAIN = "[ORDER_RESULT_UNCERTAIN]"


def parse_log(text: str) -> dict:
    out = {
        "train_no": None,
        "seat_label": None,
        "departure_time": None,
        "arrive_time": None,
        "duration": None,
        "order_id": None,
        "outcome": None,
        "retry_count": None,
        "no_matching_ticket": False,
        "candidate_allowed": False,
        "reason": None,
    }
    for m in _RE_FOUND.finditer(text):
        out["train_no"] = m.group(1)
        out["departure_time"] = m.group(2)
        out["arrive_time"] = m.group(3)
        out["seat_label"] = m.group(4)
        out["duration"] = m.group(5)
    for m in _RE_SUBMIT.finditer(text):
        out["train_no"] = m.group(1)
        out["seat_label"] = m.group(2)

    retries = [int(m.group(1)) for m in _RE_RETRY_COUNT.finditer(text)]
    if retries:
        out["retry_count"] = max(retries)
    out["no_matching_ticket"] = (
        bool(re.search(r"结果\s+[1-9]\d*\s+条", text))
        and "候选 0 个" in text
        and not _RE_FOUND.search(text)
    )

    m = _RE_SUCCESS.search(text)
    if m:
        out["order_id"] = m.group(1)
        out["outcome"] = "success"
        return out
    # 未知出票结果不能按普通无票处理，也不能继续提交候补。
    if _ORDER_RESULT_UNCERTAIN in text or _RE_FAIL_TIMEOUT.search(text):
        out["outcome"] = "error"
        out["reason"] = "最终提交后未确认出票结果，请到 12306 核实订单；本次未自动候补。"
        return out
    protected = re.search(r"\[TRIP_GUARD_(SKIP|HOLD)\]\s*([^\n]+)", text)
    if protected:
        out["outcome"] = "skipped" if protected[1] == "SKIP" else "paused"
        out["reason"] = protected[2]
        return out
    confirmation_pending = False
    for line in text.splitlines():
        if _FINAL_CONFIRM_STARTED in line:
            confirmation_pending = True
        elif _FINAL_CONFIRM_REJECTED in line:
            confirmation_pending = False
    if _ORDER_PAGE_FAILED in text or _ORDER_PRECONFIRM_FAILED in text:
        out["outcome"] = "error"
        out["candidate_allowed"] = not confirmation_pending
        out["reason"] = (
            "最近一次请求异常，尚未发送最终购票确认；将先核实订单再尝试候补。"
            if out["candidate_allowed"] else
            "最终购票确认结果不明，请到 12306 核实订单；本次未自动候补。"
        )
        return out
    if confirmation_pending:
        out["outcome"] = "error"
        out["reason"] = "最终购票确认后程序异常，订单结果不明，请到 12306 核实订单；本次未自动候补。"
        return out
    if _RE_FAIL_MAX.search(text) or _RE_FAIL_STOP.search(text):
        out["outcome"] = "failed"
        return out
    login_check = re.search(r"\[(LOGIN_REQUIRED|LOGIN_CHECK_FAILED)\]\s*([^\n]+)", text)
    if login_check:
        out["outcome"] = "login_required" if login_check[1] == "LOGIN_REQUIRED" else "error"
        out["reason"] = login_check[2]
        return out
    if _RE_LOGIN_QR_EXPIRED.search(text):
        out["outcome"] = "login_required"
    return out


def tail_summary(text: str, lines: int = 8) -> str:
    rows = [r for r in text.splitlines() if r.strip()]
    return "\n".join(rows[-lines:])


# ---- 写入 / 查询 ----

def record(
    *,
    user_id: str,
    route: dict,
    target_date: str,
    started_at: str,
    finished_at: str,
    status: str,
    dry_run: bool,
    log_file: Optional[str],
    log_text: Optional[str],
    reason: Optional[str] = None,
) -> dict:
    parsed = parse_log(log_text or "") if log_text else {}
    summary = tail_summary(log_text, lines=8) if log_text else None

    candidate_allowed = status == "auto" and parsed.get("candidate_allowed", False) and not dry_run
    if status == "auto":
        reason = parsed.get("reason") or reason
        oc = parsed.get("outcome")
        if oc == "success":
            status = "success"
        elif oc == "failed":
            status = "failed"
        elif oc == "login_required":
            status = "login_required"
        elif oc in ("skipped", "paused"):
            status = oc
        else:
            status = "error"

    entry = {
        "id": _new_id(),
        "route_name": route.get("name"),
        "direction": route.get("direction"),
        "from": route.get("from"),
        "to": route.get("to"),
        "target_date": target_date,
        "started_at": started_at,
        "finished_at": finished_at,
        "status": status,
        "train_no": parsed.get("train_no"),
        "seat_label": parsed.get("seat_label"),
        "departure_time": parsed.get("departure_time"),
        "arrive_time": parsed.get("arrive_time"),
        "duration": parsed.get("duration"),
        "order_id": parsed.get("order_id"),
        "retry_count": parsed.get("retry_count"),
        "no_matching_ticket": parsed.get("no_matching_ticket", False),
        "candidate_allowed": candidate_allowed,
        "passengers": list(route.get("passengers") or []),
        "use_candidate": bool(route.get("use_candidate")),
        "dry_run": bool(dry_run),
        "log_file": log_file,
        "reason": reason,
        "summary": summary,
    }
    store = _store_for(user_id)
    with store.lock:
        data = _read_raw(user_id)
        data["history"].append(entry)
        _write_raw(user_id, data)
    return entry


def submitted_order_ids(user_id: str) -> set[str]:
    return {e["order_id"] for e in _read_raw(user_id)["history"]
            if e.get("status") == "success" and not e.get("dry_run") and e.get("order_id")}


def list_in_range(user_id: str, start: str, end: str, *, include_dry_run: bool = False) -> list[dict]:
    rows = _read_raw(user_id)["history"]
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


def get(user_id: str, entry_id: str) -> Optional[dict]:
    for e in _read_raw(user_id)["history"]:
        if e.get("id") == entry_id:
            return e
    return None


def attach_candidate_attempt(user_id: str, entry_id: str, attempt_id: str) -> bool:
    """把一次 candidate_history attempt 关联到一条 grab_history entry。

    用于 grab_runner 在 failed → 自动候补 之后回写关联，
    让前端能在抢票记录卡片下直接读出候补结果。
    """
    if not entry_id or not attempt_id:
        return False
    store = _store_for(user_id)
    with store.lock:
        data = _read_raw(user_id)
        for e in data["history"]:
            if e.get("id") == entry_id:
                e["candidate_attempt_id"] = attempt_id
                _write_raw(user_id, data)
                return True
    return False


def for_date(user_id: str, target_date: str, *, include_dry_run: bool = True) -> list[dict]:
    rows = [e for e in _read_raw(user_id)["history"] if e.get("target_date") == target_date]
    if not include_dry_run:
        rows = [e for e in rows if not e.get("dry_run")]
    rows.sort(key=lambda e: e.get("started_at") or "")
    return rows
