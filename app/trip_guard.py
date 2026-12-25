"""已有行程保护：按乘车人检查当天计划，未知结果不当作订单取消。"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import re
import threading
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config as cfg
from .store import JSONStore

log = logging.getLogger("train.trip_guard")
WINDOW = timedelta(minutes=60)
TEST_PAYMENT_ROUTE = "example-daily-test"
PAYMENT_RECHECK_DELAY = timedelta(minutes=30)
DEFERRED_SCHEDULE_REASON = "已有其他行程，时刻将在抢票前核对；确认无冲突才会下单。"


def is_deferred_schedule_check(check: dict) -> bool:
    """识别日常查单生成的延迟时刻预检占位（区分真正开抢前查时刻失败导致的暂停抢票）。"""
    if not isinstance(check, dict) or check.get("code") != "schedule_unknown":
        return False
    return "暂停抢票" not in str(check.get("reason") or "")
_RAILWAY_TZ = ZoneInfo("Asia/Shanghai")
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()

# 明确列举归属，不用站名包含某个字或不在京津列表来猜外地。
CITY_STATIONS = {
    "北京": "北京 北京西 北京南 北京东 北京北 北京丰台 北京大兴 北京朝阳 北京通州 清河 亦庄",
    "天津": "天津 天津南 天津西 天津北 塘沽 滨海 滨海北 滨海西 武清 军粮城北 北辰 宝坻 蓟州 蓟州北",
    "杭州": "杭州 杭州东 杭州西 杭州南",
    "宁波": "宁波",
    "上海": "上海 上海南 上海虹桥 上海西",
    "南京": "南京 南京南",
    "广州": "广州 广州南 广州东 广州北",
    "深圳": "深圳 深圳北 深圳东 福田",
    "成都": "成都 成都东 成都南 成都西",
    "重庆": "重庆 重庆北 重庆西 重庆东 沙坪坝",
    "武汉": "武汉 武昌 汉口",
    "西安": "西安 西安北",
    "郑州": "郑州 郑州东",
    "济南": "济南 济南西 济南东",
    "青岛": "青岛 青岛北 青岛西",
    "长沙": "长沙 长沙南",
    "合肥": "合肥 合肥南",
}


def station_cities() -> dict[str, str]:
    from . import jingjin_catalog
    mapping = {station: city for city, names in CITY_STATIONS.items() for station in names.split()}
    beijing, tianjin = jingjin_catalog.station_lists()
    for city, stations in (("北京", beijing), ("天津", tianjin)):
        mapping.update({station: city for station in stations})
    return mapping


@contextmanager
def _file_lock(user_id: str, purpose: str):
    path = cfg.user_data_dir(user_id) / ("trip_guard_" + purpose + ".lock")
    with _locks_guard:
        lock = _locks.setdefault(str(path), threading.Lock())
    with lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def submission_lock(user_id: str):
    """普通抢票子进程和候补共用；核对到结果确认期间不允许另一任务提交。"""
    return _file_lock(user_id, "submission")


_stores: dict[Path, JSONStore] = {}
_stores_guard = threading.Lock()


def _store(user_id: str) -> JSONStore:
    path = cfg.user_data_dir(user_id) / "trip_guard.json"
    with _stores_guard:
        store = _stores.get(path)
        if store is None:
            store = JSONStore(path, default={"seen": {}, "checks": {}})
            _stores[path] = store
        return store


def _route_passengers(route: dict) -> list[str]:
    configured = [p for p in (route.get("passengers") or []) if p]
    if configured:
        return configured
    return [cfg.PASSENGER_NAME_DEFAULT] if cfg.PASSENGER_NAME_DEFAULT else []


def _read_state(user_id: str) -> dict:
    path = _store(user_id).path
    if not path.exists():
        return {"seen": {}, "checks": {}}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("seen"), dict) or not isinstance(value.get("checks"), dict):
        raise ValueError("行程保护记录损坏，不能当作没有已有订单")
    return value


def snapshot(user_id: str) -> dict:
    with _file_lock(user_id, "state"):
        return _read_state(user_id)


def ticket_key(ticket: dict) -> str:
    values = [ticket.get(k) for k in ("is_candidate", "order_no", "date", "train_code",
                                     "from_station", "to_station", "passenger_name")]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def ended(ticket: dict) -> bool:
    status = ticket.get("status") or ""
    if ticket.get("is_candidate"):
        if ticket.get("resolved_to_ticket"):
            return True
        return (ticket.get("candidate_stage") == "processed"
                and ticket.get("candidate_outcome") == "ended"
                and any(w in status for w in ("未兑现", "已撤销", "已退单", "已过期", "已取消", "失败", "已结束")))
    return any(w in status for w in ("已退票", "已取消", "已作废", "已改签", "支付失败", "付款失败"))


def known_active(ticket: dict) -> bool:
    if ended(ticket):
        return False
    if ticket.get("is_candidate"):
        return ticket.get("candidate_stage") in ("payment", "waiting")
    return bool(ticket.get("is_pending") or any(w in (ticket.get("status") or "") for w in
                ("已支付", "已付款", "已出票", "已检票", "已出站", "已使用", "已乘车", "改签票", "未出行")))


def complete(result: dict) -> bool:
    return (result.get("from_cache") is False and result.get("partial") is False
            and result.get("guard_complete") is not False
            and not result.get("warnings") and isinstance(result.get("tickets"), list))


def _matches_submission(ticket: dict, pending: dict) -> bool:
    return (bool(ticket.get("is_candidate")) == (pending["kind"] == "candidate")
            and (not pending.get("order_no") or ticket.get("order_no") == pending["order_no"])
            and ticket.get("date") == pending["target"]
            and str(ticket.get("train_code") or "").upper() in pending["trains"]
            and ticket.get("from_station") == pending["from"] and ticket.get("to_station") == pending["to"]
            and ticket.get("passenger_name") in pending["passengers"])


def _is_daily_test(route: dict | None) -> bool:
    return bool(route and route.get("enabled", True) and route.get("name") == TEST_PAYMENT_ROUTE
                and route.get("mode") == "daily" and route.get("from") == "天津" and route.get("to") == "北京南")


def _daily_test_enabled(user_id: str) -> bool:
    from . import routes_store

    return _is_daily_test(routes_store.get_route(user_id, TEST_PAYMENT_ROUTE))


def payment_deadline(order: dict) -> datetime | None:
    """只接受响应里明确的付款截止时间。排队时间和剩余秒数不是截止时间。"""
    for key in ("lose_time", "loseTime", "pay_end_time", "payEndTime", "pay_limit_time", "payLimitTime"):
        value = order.get(key)
        if value is None:
            continue
        text = str(value).strip()
        try:
            if text.isdigit() and len(text) in (10, 13):
                seconds = int(text) / (1000 if len(text) == 13 else 1)
                deadline = datetime.fromtimestamp(seconds, _RAILWAY_TZ)
            elif len(text) >= 16 and text[10] in ("T", " "):
                deadline = datetime.fromisoformat(text)
            else:
                continue
        except (ValueError, OverflowError, OSError):
            continue
        return deadline.astimezone(_RAILWAY_TZ).replace(tzinfo=None) if deadline.tzinfo else deadline
    return None


def track_test_payment(user_id: str, route: dict, train_code: str, receipt: dict) -> None:
    """把真实回执绑到本轮最终确认。付款提醒是否存在与到期核对无关。"""
    order_no = receipt.get("orderId")
    if not _is_daily_test(route) or not isinstance(order_no, str) or not re.fullmatch(r"[A-Za-z0-9]+", order_no):
        return
    with _file_lock(user_id, "state"):
        state = _read_state(user_id)
        pending = state.get("pending_submission")
        if (not pending or pending["kind"] != "ordinary" or train_code not in pending["trains"]
                or pending.get("order_no")):
            return
        if not pending["passengers"] or not all(pending["passengers"]):
            return
        started_at = datetime.fromisoformat(pending["started_at"])
        deadline = payment_deadline(receipt)
        if deadline is None or deadline < started_at:
            deadline = datetime.now() + PAYMENT_RECHECK_DELAY
        order = {key: pending[key] for key in ("kind", "target", "from", "to", "passengers", "started_at")}
        order.update(order_no=order_no, trains=[train_code], recheck_at=deadline.isoformat())
        pending["order_no"] = order_no
        state.setdefault("test_payment_orders", {})[order_no] = order
        _store(user_id).write(state)


def test_payment_recheck_due(user_id: str, now: datetime, last_query: datetime) -> bool:
    """在截止后的第一个后台检查唤醒查单，其后沿用原有间隔。"""
    try:
        if not _daily_test_enabled(user_id) or not _store(user_id).exists():
            return False
        return any(last_query < datetime.fromisoformat(order["recheck_at"]) <= now
                   for order in snapshot(user_id).get("test_payment_orders", {}).values())
    except (KeyError, TypeError, ValueError, OSError):
        log.warning("无法读取测试单复查时间，保留保护 user=%s", user_id, exc_info=True)
        return False


def review_test_payments(user_id: str, tickets: list[dict], *, checked_at: str, query_started: datetime,
                         start: date, end: date, complete: bool, ordinary_ids: set[str | None],
                         deadlines: dict[str, datetime]) -> None:
    """只用完整查单解除保护。查到同号原始订单时，可以记录其明确的付款截止时间。"""
    if not _store(user_id).exists():
        return
    with _file_lock(user_id, "state"):
        state = _read_state(user_id)
        tracked = state.get("test_payment_orders")
        if not tracked or checked_at < state.get("checked_at", "") or not _daily_test_enabled(user_id):
            return
        changed = False
        released = []
        ordinary = [ticket for ticket in tickets if not ticket.get("is_candidate")]
        for order_no, order in list(tracked.items()):
            submitted = datetime.fromisoformat(order["started_at"])
            if not (start <= submitted.date() <= end and start.isoformat() <= order["target"] <= end.isoformat()):
                continue
            official = deadlines.get(order_no)
            if official and official >= submitted and order["recheck_at"] != official.isoformat():
                order["recheck_at"] = official.isoformat()
                changed = True
            if not complete or query_started < datetime.fromisoformat(order["recheck_at"]):
                continue

            same = [ticket for ticket in ordinary if ticket.get("order_no") == order_no]
            if same:
                if (any(not _matches_submission(ticket, order) or ticket.get("is_pending")
                        or not (known_active(ticket) or ended(ticket)) for ticket in same)
                        or {ticket.get("passenger_name") for ticket in same} != set(order["passengers"])):
                    continue
            elif order_no in ordinary_ids or None in ordinary_ids:
                # 有无法归属或无法展示的原始订单，不能把它当成查无此单。
                continue

            seen = state["seen"]
            for key, old in list(seen.items()):
                if (old.get("order_no") == order_no and old.get("date") == order["target"]
                        and not old.get("is_candidate") and old.get("is_pending")):
                    del seen[key]
            for ticket in same:
                seen[ticket_key(ticket)] = {**ticket, "missing": False, "checked_at": checked_at}
            pending = state.get("pending_submission") or {}
            if pending.get("order_no") == order_no and pending.get("started_at") == order["started_at"]:
                state.pop("pending_submission")
            del tracked[order_no]
            changed = True
            released.append((order_no[-4:], "已按有效车票或结束状态核对" if same else "完整查单无此订单"))
        if released:
            state["checked_at"] = checked_at
        if changed:
            _store(user_id).write(state)
        for tail, reason in released:
            log.info("测试单付款到期复查 user=%s 尾号=%s 时间=%s %s，解除该单旧的下单保护",
                     user_id, tail, checked_at, reason)


def _reconcile_paid_tickets(seen: dict, tickets: list[dict]) -> None:
    """用本次查到的普通车票替换旧待付记录。新旧两端都必须能唯一对应。"""
    identity_fields = ("train_code", "from_station", "to_station", "passenger_name")
    old_matches = Counter()
    replacements = {}
    for key, old in seen.items():
        if (not old.get("missing") or not old.get("is_pending") or old.get("is_candidate")
                or not old.get("order_no") or not old.get("date") or ended(old)):
            continue
        same_order = [t for t in tickets if not t.get("is_candidate") and t.get("order_no") == old["order_no"]]
        if any(t.get("is_pending") for t in same_order):
            continue
        # 缺字段的同号记录也可能属于这张票，不能先筛掉再误认只有一个匹配。
        fields = (*identity_fields, "departure_time") if old.get("departure_time") else identity_fields
        matches = [t for t in same_order if t.get("date") == old["date"] and
                   all(not old.get(f) or not t.get(f) or old[f] == t[f] for f in fields)]
        old_matches.update(ticket_key(t) for t in matches)
        if len(matches) != 1:
            continue
        paid = matches[0]
        if known_active(paid) and all(paid.get(f) for f in fields):
            replacements[key] = ticket_key(paid)

    for old_key, paid_key in replacements.items():
        if old_matches[paid_key] == 1:
            del seen[old_key]


def _apply_observed_orders(state: dict, result: dict) -> bool:
    """将完整查询结果合并进内存中的 state；未达到更新条件返回 False。"""
    if not complete(result):
        return False
    tickets = result.get("fresh_tickets", result["tickets"])
    now = result.get("fetched_at") or datetime.now().isoformat(timespec="seconds")
    if now < state.get("checked_at", ""):
        return False
    seen = state.setdefault("seen", {})
    cutoff = (date.today() - timedelta(days=7)).isoformat()
    for old in result["tickets"]:
        if not old.get("date") or old["date"] >= cutoff:
            seen.setdefault(ticket_key(old), dict(old))
    fresh = {ticket_key(t): t for t in tickets if not t.get("date") or t["date"] >= cutoff}
    for key, old in list(seen.items()):
        if (old.get("date") or "") < cutoff:
            del seen[key]
        elif key not in fresh and not ended(old):
            old["missing"] = True
    for key, ticket in fresh.items():
        resolved = seen.get(key, {}).get("resolved_to_ticket", False)
        seen[key] = {**ticket, "missing": False, "checked_at": now, "resolved_to_ticket": resolved}
    # 候补兑现后以查到的实际车票为准（含完整查单证实已退票/已改签等明确结束态）；未查到实际车票时仍保留未知状态。
    for ticket in seen.values():
        if (ticket.get("is_candidate") and ticket.get("candidate_outcome") == "fulfilled"
                and all(ticket.get(k) for k in ("date", "train_code", "from_station", "to_station", "passenger_name"))):
            if any(not t.get("is_candidate") and (known_active(t) or ended(t)) and all(t.get(k) == ticket.get(k)
                   for k in ("date", "train_code", "from_station", "to_station", "passenger_name"))
                   for t in fresh.values()):
                ticket["resolved_to_ticket"] = True
    pending = state.get("pending_submission")
    if pending:
        # 一张下单前就有的同类型票，状态/字段补全后也不能算作新单。
        before = set(pending["before_keys"])
        is_cand = pending.get("kind") == "candidate"
        old_orders = {t["order_no"] for key, t in seen.items()
                      if key in before and bool(t.get("is_candidate")) == is_cand and t.get("order_no")}
        pending["before_keys"].extend(key for key, t in fresh.items() if key not in before
                                      and bool(t.get("is_candidate")) == is_cand and t.get("order_no") in old_orders)
        matches = [t for key, t in fresh.items() if key not in pending["before_keys"]
                   and _matches_submission(t, pending)]
        if set(pending["passengers"]) <= {t.get("passenger_name") for t in matches}:
            if pending.get("kind") == "ordinary":
                known_oids = list(state.get("confirmed_submission_orders") or [])
                for t in matches:
                    oid = t.get("order_no")
                    if oid and oid not in known_oids:
                        known_oids.append(oid)
                state["confirmed_submission_orders"] = known_oids[-30:]
            elif pending.get("kind") == "candidate":
                matched_oids = {t.get("order_no") for t in matches if t.get("order_no")}
                if len(matched_oids) == 1:
                    oid = next(iter(matched_oids))
                    known_cands = list(state.get("confirmed_candidate_orders") or [])
                    if oid not in known_cands:
                        known_cands.append(oid)
                    state["confirmed_candidate_orders"] = known_cands[-30:]
            state.pop("pending_submission", None)
    _reconcile_paid_tickets(seen, tickets)
    state["checked_at"] = now
    return True


def observe_orders(user_id: str, result: dict) -> None:
    """只用本次完整查询更新依据；合并缓存中的旧票不能冒充刚刚查到的票。"""
    if not complete(result):
        return
    with _file_lock(user_id, "state"):
        state = _read_state(user_id)
        if _apply_observed_orders(state, result):
            _store(user_id).write(state)


def submission_order_ids_for_pending(user_id: str, tickets: list[dict]) -> set[str]:
    """识别由本程序发起确认、但等待结果时超时或中断的普通待支付订单号（手动单不会命中）。"""
    if not _store(user_id).exists():
        return set()
    try:
        state = snapshot(user_id)
    except Exception:
        return set()
    matched_ids = set(state.get("confirmed_submission_orders") or [])
    pending = state.get("pending_submission")
    if pending and pending.get("kind") == "ordinary":
        before = set(pending.get("before_keys") or ())
        for t in tickets:
            if (not t.get("is_candidate") and t.get("is_pending") and t.get("order_no")
                    and ticket_key(t) not in before and _matches_submission(t, pending)):
                matched_ids.add(t["order_no"])
    return matched_ids


def submission_candidate_ids(user_id: str, tickets: list[dict] | None = None) -> set[str]:
    """识别由本程序发起确认、但回执缺失或超时的候补单号（手动 12306 候补绝不命中）。"""
    if not _store(user_id).exists():
        return set()
    try:
        state = snapshot(user_id)
    except Exception:
        return set()
    matched_ids = set(state.get("confirmed_candidate_orders") or [])
    pending = state.get("pending_submission")
    if tickets and pending and pending.get("kind") == "candidate":
        before = set(pending.get("before_keys") or ())
        matches = [
            t for t in tickets
            if t.get("is_candidate") and t.get("order_no")
            and ticket_key(t) not in before and _matches_submission(t, pending)
        ]
        if set(pending.get("passengers") or ()) <= {t.get("passenger_name") for t in matches}:
            oids = {t["order_no"] for t in matches}
            if len(oids) == 1:
                matched_ids.update(oids)
    return matched_ids


def begin_confirmation(user_id: str, route: dict, target: str, kind: str) -> None:
    """先落盘再发送最终确认；程序中断、超时和服务重启也不会放开下一次下单。"""
    with _file_lock(user_id, "state"):
        state = _read_state(user_id)
        if state.get("pending_submission"):
            raise RuntimeError("前次提交结果尚未核实，已停止再次提交")
        state["pending_submission"] = {
            "kind": kind, "target": target, "from": route["from"], "to": route["to"],
            "trains": [str(t).upper() for t in route["trains"]],
            "passengers": _route_passengers(route),
            "before_keys": list(state.get("seen", {})),
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }
        _store(user_id).write(state)


def confirmation_rejected(user_id: str) -> None:
    """仅在 12306 明确拒绝最终提交时调用；查不到订单不能调用。"""
    with _file_lock(user_id, "state"):
        state = _read_state(user_id)
        state.pop("pending_submission", None)
        _store(user_id).write(state)


def _decision(state: str, code: str, reason: str, ticket: dict | None = None) -> dict:
    return {"state": state, "code": code, "reason": reason,
            "order_no": (ticket or {}).get("order_no")}


def _departure(row: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(row["date"] + "T" + row["departure_time"])
    except (KeyError, TypeError, ValueError):
        return None


def arrival(row: dict) -> datetime | None:
    dep = _departure(row)
    if not dep:
        return None
    try:
        value = datetime.fromisoformat(row.get("arrival_at") or "")
        if value > dep:
            return value
    except (TypeError, ValueError):
        pass
    duration = re.fullmatch(r"(\d{1,3}):([0-5]\d)", str(row.get("duration") or ""))
    if duration:
        elapsed = timedelta(hours=int(duration[1]), minutes=int(duration[2]))
        if timedelta(0) < elapsed <= timedelta(days=7):
            return dep + elapsed
    return None


def _relevant(ticket: dict, target: str, passengers: set[str]) -> bool:
    if ticket.get("passenger_name") and ticket["passenger_name"] not in passengers:
        return False
    try:
        day = date.fromisoformat(ticket["date"])
        wanted = date.fromisoformat(target)
    except (KeyError, ValueError, TypeError):
        return True
    if day > wanted:
        dep = _departure(ticket)
        midnight = datetime.combine(wanted + timedelta(days=1), datetime.min.time())
        return day == wanted + timedelta(days=1) and (dep is None or dep <= midnight + WINDOW)
    end = arrival(ticket)
    if end and end + WINDOW < datetime.combine(wanted, datetime.min.time()):
        # 当天的外地行程即使早已到站，也应跳过当天固定往返。
        return day == wanted
    return wanted - timedelta(days=7) <= day <= wanted + timedelta(days=1)


def evaluate(route: dict, target: str, tickets: list[dict], journeys: list[dict], cities: dict[str, str],
             *, timetable_complete: bool = False) -> dict:
    """无网络、无写入的业务判断；任何一个乘客或备选车次冲突都停止整项任务。"""
    passengers = set(route.get("passengers") or ([cfg.PASSENGER_NAME_DEFAULT] if cfg.PASSENGER_NAME_DEFAULT else []))
    if not passengers:
        return _decision("hold", "passenger_unknown", "乘车人尚未确认，暂停本次抢票。")
    relevant = [t for t in tickets if not ended(t) and _relevant(t, target, passengers)]
    for t in relevant:
        if t.get("missing"):
            return _decision("hold", "order_missing", "此前的车票或候补本次未查到，尚未确认取消，暂停抢票。", t)
        if not t.get("passenger_name") or not known_active(t):
            return _decision("hold", "order_unknown", "已有订单的乘车人或状态尚未核实，暂停抢票。", t)
        if not all(t.get(k) for k in ("date", "train_code", "from_station", "to_station")):
            return _decision("hold", "journey_unknown", "已有订单的日期、车次或站点不完整，暂停抢票。", t)
        if t["date"] == target:
            if (str(t["train_code"]).upper() in {str(n).upper() for n in route.get("trains", [])}
                    and t["from_station"] == route.get("from") and t["to_station"] == route.get("to")):
                return _decision("skip", "same_train", "已有计划内车次的车票或有效候补，已跳过当天本项计划。", t)
            if route.get("mode", "holiday") != "oneshot":
                base = {cities.get(route.get("from")), cities.get(route.get("to"))}
                other = {cities.get(t["from_station"]), cities.get(t["to_station"])}
                if None not in base and any(city is not None and city not in base for city in other):
                    return _decision("skip", "outside_city", f"当天已有 {t['from_station']}→{t['to_station']} 的车票或有效候补，已跳过当天固定往返。", t)
                if None in base or None in other:
                    return _decision("hold", "city_unknown", "站点所属城市尚未核实，暂缓当天固定往返。", t)
    if not relevant:
        return _decision("allow", "clear", "已核实，未发现与本项计划冲突的行程。")
    selected_trains = {str(t).upper() for t in route.get("trains", [])}
    if not journeys or (not timetable_complete and len(journeys) != len(selected_trains)):
        return _decision("hold", "schedule_unknown", "尚未查全乘车当天所有备选车次的时刻，暂停抢票。")
    for planned in journeys:
        dep = _departure(planned)
        for ticket in relevant:
            other_dep = _departure(ticket)
            if not dep or not other_dep:
                return _decision("hold", "time_unknown", "已有行程或计划的发车时间尚未核实，暂停抢票。", ticket)
            if abs(dep - other_dep) <= WINDOW:
                return _decision("skip", "near_departure", f"与已有 {ticket['train_code']} 的发车时间相差不超过60分钟，已跳过当天本项计划（同向、反向均检查）。", ticket)
            finish, other_finish = arrival(planned), arrival(ticket)
            if not finish or not other_finish:
                return _decision("hold", "arrival_unknown", "到达时间尚未核实，不能确认两段行程是否重叠，暂停抢票。", ticket)
            if dep < other_finish and other_dep < finish:
                return _decision("skip", "overlap", "已有行程尚未结束就需要乘坐另一趟车，已跳过当天本项计划。", ticket)
            earlier, later, end = (ticket, planned, other_finish) if other_dep < dep else (planned, ticket, finish)
            # 不推测跨站、跨城交通；跨日期且间隔足够时不扩大为全天停抢。
            gap = _departure(later) - end
            if gap < WINDOW:
                return _decision("hold", "transfer_short", "两段行程之间不足60分钟，衔接时间需要核实，暂停抢票。", ticket)
            if earlier["to_station"] != later["from_station"] and gap < timedelta(days=1):
                return _decision("hold", "transfer_unknown", "上一程到达站与下一程出发站不同，跨站或跨城衔接尚未核实，暂停抢票。", ticket)
    return _decision("allow", "clear", "已核实，未发现与本项计划冲突的行程。")


def _journeys(user_id: str, route: dict, target: str, tickets: list[dict]) -> tuple[list[dict], list[dict], bool]:
    """只查询实际乘车日；原先保存的其他日期时刻不能用来放行下单。"""
    from . import train_query
    queries: dict[tuple, tuple[bool, list[dict]]] = {}

    def rows(day, origin, destination) -> tuple[bool, list[dict]]:
        key = (day, origin, destination)
        if key not in queries:
            try:
                res = train_query.list_trains(user_id, origin, destination, day, all_trains=True)
                train_rows = res.get("trains") if isinstance(res, dict) else None
                if not isinstance(train_rows, list):
                    queries[key] = (False, [])
                else:
                    queries[key] = (True, train_rows)
            except Exception:
                queries[key] = (False, [])
        return queries[key]

    selected = {str(n).upper() for n in route.get("trains", [])}
    target_ok, target_rows = rows(target, route.get("from"), route.get("to"))
    planned = []
    if target_ok:
        seen_trains: set[str] = set()
        for row in target_rows:
            code = str(row.get("train_no") or "").upper()
            if code in selected and code not in seen_trains:
                seen_trains.add(code)
                planned.append({"date": target, "train_code": code,
                                "departure_time": row.get("from_time"), "duration": row.get("duration"),
                                "from_station": row.get("from_station"), "to_station": row.get("to_station")})
    enriched = []
    passengers = set(_route_passengers(route))
    for original in tickets:
        ticket = dict(original)
        if not ended(ticket) and _relevant(ticket, target, passengers) and (not _departure(ticket) or not arrival(ticket)):
            if all(ticket.get(k) for k in ("date", "from_station", "to_station", "train_code")):
                ok_t, t_rows = rows(ticket["date"], ticket["from_station"], ticket["to_station"])
                if ok_t:
                    matches = [r for r in t_rows
                               if str(r.get("train_no") or "").upper() == str(ticket["train_code"]).upper()]
                    if len(matches) == 1:
                        row = matches[0]
                        # 已购票时间与新时刻不一致时保持未知，不覆盖成看似可靠的行程。
                        if not ticket.get("departure_time") or ticket["departure_time"] == row.get("from_time"):
                            ticket["departure_time"] = row.get("from_time")
                            ticket["duration"] = row.get("duration")
        enriched.append(ticket)
    return planned, enriched, target_ok


def _record_check(state: dict, route: dict, target: str, decision: dict, *, now_iso: str | None = None) -> dict:
    value = {**decision, "date": target, "route_name": route.get("name"),
             "checked_at": now_iso or datetime.now().isoformat(timespec="seconds")}
    checks = state.setdefault("checks", {})
    checks[target + "::" + str(route.get("name"))] = value
    cutoff = (date.today() - timedelta(days=30)).isoformat()
    state["checks"] = {key: item for key, item in checks.items() if item["date"] >= cutoff}
    return value


def _save_check(user_id: str, route: dict, target: str, decision: dict) -> dict:
    with _file_lock(user_id, "state"):
        state = _read_state(user_id)
        value = _record_check(state, route, target, decision)
        _store(user_id).write(state)
    return value


def _evaluate_route_from_state(user_id: str, state: dict, route: dict, target: str, *,
                               result_complete: bool, query_schedule: bool,
                               cities: dict[str, str] | None = None) -> dict:
    from . import calendar_overrides
    if not result_complete:
        return _decision("hold", "query_incomplete", "12306 订单未完整核实，暂停本次抢票和候补。")
    if state.get("pending_submission"):
        return _decision("hold", "submission_unknown", "前次最终提交尚未核实结果，暂停再次抢票和候补，请先查看12306订单。")
    if not route.get("enabled", True) or calendar_overrides.get_for(user_id, target, route.get("name") or "") == "skip":
        return _decision("skip", "manual_skip", "任务已停用或你已设置当天跳过。")
    tickets = list(state.get("seen", {}).values())
    if any(t.get("is_pending") and not t.get("is_candidate") and not ended(t) and not t.get("missing") for t in tickets):
        return _decision("hold", "pending_payment", "12306 已有普通待支付订单，暂停新下单，请先处理现有订单。")
    cities = station_cities() if cities is None else cities
    decision = evaluate(route, target, tickets, [], cities)
    if decision["code"] == "schedule_unknown":
        if query_schedule:
            journeys, enriched, timetable_ok = _journeys(user_id, route, target, tickets)
            decision = evaluate(route, target, enriched, journeys, cities, timetable_complete=timetable_ok)
        else:
            decision = _decision("hold", "schedule_unknown", DEFERRED_SCHEDULE_REASON)
    return decision


def check_route(user_id: str, route: dict, target: str, *, result: dict | None = None,
                client=None, query_schedule: bool = True) -> dict:
    from . import order_history
    try:
        if result is None:
            target_day = date.fromisoformat(target)
            start = min(date.today() - timedelta(days=30), target_day - timedelta(days=7))
            end = max(date.today() + timedelta(days=30), target_day + timedelta(days=1))
            if client is not None:
                result = order_history.query_guard_orders(client, start, end, user_id)
                result = order_history.supplement_guard_result(client, user_id, result, start, end)
            else:
                result = order_history.query_history(user_id, start, end, force=True, include_pending=True, merge=True)
        result_complete = complete(result)
        if not result_complete:
            return _save_check(user_id, route, target, _decision("hold", "query_incomplete", "12306 订单未完整核实，暂停本次抢票和候补。"))
        observe_orders(user_id, result)
        state = snapshot(user_id)
        decision = _evaluate_route_from_state(
            user_id, state, route, target, result_complete=True, query_schedule=query_schedule,
        )
        return _save_check(user_id, route, target, decision)
    except Exception:
        log.warning("行程核对未完成 user=%s route=%s", user_id, route.get("name"), exc_info=True)
        decision = _decision("hold", "check_failed", "行程核对未完成，暂停本次抢票和候补；请刷新订单后再检查。")
        try:
            return _save_check(user_id, route, target, decision)
        except Exception:
            return {**decision, "code": "state_unavailable", "date": target, "route_name": route.get("name")}


def checks_in_range(user_id: str, start: str, end: str) -> list[dict]:
    from . import routes_store
    names = {r["name"] for r in routes_store.list_routes(user_id) if r.get("enabled", True)}
    return [c for c in snapshot(user_id).get("checks", {}).values()
            if start <= c["date"] <= end and c.get("route_name") in names
            and c["state"] != "allow" and not is_deferred_schedule_check(c)]


def refresh_plans(user_id: str, result: dict | None) -> None:
    """用已有订单更新日历，不额外查车次；实际抢票前再核对当天时刻。"""
    try:
        _refresh_plans(user_id, result)
    except Exception:
        # 保护记录异常不能打断原有付款提醒；真正下单时仍须重新核对并暂停。
        log.warning("日历行程保护暂未更新 user=%s", user_id, exc_info=True)


def _refresh_plans(user_id: str, result: dict | None) -> None:
    from . import grab_runner, presale, routes_store
    result = result or {}
    result_complete = complete(result)
    routes = routes_store.list_routes(user_id)
    cities = station_cities()
    advance = presale.advance_days()
    latest_sale = presale.latest_sale_date().isoformat()
    today = date.today()
    now_iso = datetime.now().isoformat(timespec="seconds")
    with _file_lock(user_id, "state"):
        state = _read_state(user_id)
        dirty = False
        if result_complete:
            dirty = _apply_observed_orders(state, result) or dirty
        dates = {t.get("date") for t in state.get("seen", {}).values() if t.get("date")}
        dates.update(c["date"] for c in state.get("checks", {}).values())
        dates.add(latest_sale)
        for day in list(dates):
            for offset in (-1, 1):
                dates.add((date.fromisoformat(day) + timedelta(days=offset)).isoformat())
        for route in routes:
            for target in sorted(dates):
                target_day = date.fromisoformat(target)
                if not today <= target_day <= today + timedelta(days=30):
                    continue
                try:
                    reason = grab_runner.scheduled_skip_reason(user_id, route, target_day,
                                                              target_day - timedelta(days=advance))
                except NotImplementedError:
                    continue
                if not reason:
                    try:
                        decision = _evaluate_route_from_state(
                            user_id, state, route, target,
                            result_complete=result_complete, query_schedule=False, cities=cities,
                        )
                    except Exception:
                        log.warning("行程核对未完成 user=%s route=%s", user_id, route.get("name"), exc_info=True)
                        decision = _decision("hold", "check_failed", "行程核对未完成，暂停本次抢票和候补；请刷新订单后再检查。")
                    _record_check(state, route, target, decision, now_iso=now_iso)
                    dirty = True
        if dirty:
            _store(user_id).write(state)
