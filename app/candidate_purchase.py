"""12306 候补购票流程封装（per-user）。

接口序列与单租户期相同；变化仅是把 user_id 串到所有 login_service / cookies 调用上。
"""
from __future__ import annotations

import logging
import re
import sys
import threading
import time
import urllib.parse
from contextlib import contextmanager
from typing import Any, Optional

from . import config as cfg
from . import login_service
from . import sale_query

sys.path.insert(0, str(cfg.FAIRTICKET_DIR))
from ticket_app.client import RailwayClient  # noqa: E402
from ticket_app.configuration import BASE_URL  # noqa: E402

log = logging.getLogger("train.candidate")

_attempted_keys: dict[tuple[str, str, str], float] = {}
_attempted_lock = threading.Lock()
_ATTEMPT_DEDUP_SECONDS = 24 * 3600
_submission_locks: dict[str, threading.Lock] = {}
_deferred_notice_local = threading.local()
_guard_checked_local = threading.local()

CANDIDATE_QUEUE_POLL_ATTEMPTS = 12
CANDIDATE_QUEUE_POLL_INTERVAL = 0.35


@contextmanager
def deferred_notification():
    """在抢票失败自动转候补时暂存成功通知，保证先向 12306 锁住候补排位、再按顺序发微信提醒。"""
    previous = getattr(_deferred_notice_local, "queue", None)
    bucket: list[tuple[str, str, str, str]] = []
    _deferred_notice_local.queue = bucket
    try:
        yield bucket
    finally:
        _deferred_notice_local.queue = previous


def _attempted_recently(user_id: str, route_name: str, target_date: str) -> bool:
    key = (user_id, route_name, target_date)
    with _attempted_lock:
        ts = _attempted_keys.get(key)
        if ts is None:
            return False
        if time.time() - ts > _ATTEMPT_DEDUP_SECONDS:
            _attempted_keys.pop(key, None)
            return False
        return True


def _claim_confirmation(user_id: str, route_name: str, target_date: str) -> bool:
    """真正确认候补前占位；即使确认请求超时，也避免立刻重复提交。"""
    key = (user_id, route_name, target_date)
    with _attempted_lock:
        now = time.time()
        ts = _attempted_keys.get(key)
        if ts is not None and now - ts <= _ATTEMPT_DEDUP_SECONDS:
            return False
        _attempted_keys[key] = now
        return True


def _release_confirmation(user_id: str, route_name: str, target_date: str) -> None:
    with _attempted_lock:
        _attempted_keys.pop((user_id, route_name, target_date), None)


def _result(ok: bool, step: str, msg: str, **extra: Any) -> dict:
    out = {"ok": ok, "step": step, "msg": msg}
    out.update(extra)
    return out


def _submitted_order_no(confirmation: dict, queue: dict) -> Optional[str]:
    """只用本次提交回执里的候补单号。兑现后的普通票号不能用来认领候补。"""
    numbers = set()
    for reply in (confirmation, queue):
        for row in (reply, reply.get("order")):
            if isinstance(row, dict):
                for key in ("reserve_no", "reserveNo"):
                    value = row.get(key)
                    if isinstance(value, str) and value.strip():
                        numbers.add(value.strip())
    return numbers.pop() if len(numbers) == 1 else None


def _stations_map(user_id: str) -> dict[str, str]:
    return login_service.load_station_codes(user_id)


MAX_CANDIDATE_PLANS = 60


def _norm_date(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return text[:10]


def _find_target_tickets(
    client: RailwayClient,
    target_date: str,
    from_telecode: str,
    to_telecode: str,
    train_codes: list[str],
) -> list[dict]:
    """按任务勾选顺序查出目标日期所有匹配车次，供合并提交同一笔候补订单。"""
    client.cfg.train_date = target_date
    tickets = client.query_tickets(from_telecode, to_telecode)
    priority: dict[str, int] = {}
    for index, code in enumerate(train_codes):
        priority.setdefault(code.upper(), index)
    by_train: dict[str, dict] = {}
    for row in tickets:
        code = (row.get("station_train_code") or "").upper()
        if (code in priority
                and row.get("from_station_telecode") == from_telecode
                and row.get("to_station_telecode") == to_telecode
                and row.get("secret_str")
                and code not in by_train):
            by_train[code] = row
    ordered = sorted(by_train.values(), key=lambda row: priority[row["station_train_code"].upper()])
    # 若 12306 返回了明确不可候补标记（如 houbu_train_flag == '0'/'N'），优先剔除不可候补车次；全无标记时全部保留。
    eligible = [
        row for row in ordered
        if str(row.get("houbu_train_flag", "1")).upper() not in ("0", "N", "FALSE")
    ]
    return (eligible or ordered)[:MAX_CANDIDATE_PLANS]


def _find_target_ticket(
    client: RailwayClient,
    target_date: str,
    from_telecode: str,
    to_telecode: str,
    train_codes: list[str],
) -> Optional[dict]:
    client.cfg.train_date = target_date
    tickets = client.query_tickets(from_telecode, to_telecode)
    priority = {}
    for index, code in enumerate(train_codes):
        priority.setdefault(code.upper(), index)
    matches = (
        row for row in tickets
        if (row.get("station_train_code") or "").upper() in priority
        and row.get("from_station_telecode") == from_telecode
        and row.get("to_station_telecode") == to_telecode
    )
    return min(matches, key=lambda row: priority[row["station_train_code"].upper()], default=None)


_DEFAULT_FIND_TARGET_TICKET = _find_target_ticket


_CANDIDATE_SEAT_CODE_MAP = {
    "二等座": "O",
    "一等座": "M",
    "商务座": "9",
    "特等座": "P",
    "高级软卧": "6",
    "软卧": "4",
    "硬卧": "3",
    "软座": "2",
    "硬座": "1",
}
_CANDIDATE_SEAT_STOCK_KEY = {
    "O": "edz",
    "M": "ydz",
    "9": "swz",
    "P": "tz",
    "6": "gr",
    "4": "rw",
    "3": "yw",
    "2": "rz",
    "1": "yz",
}


def _select_seat_type_codes(seats: list[str]) -> list[str]:
    """按路线配置顺序解析全部可候补席别编码并去重（无座通过 if_receive_wseat 控制）。"""
    codes: list[str] = []
    seen: set[str] = set()
    for seat in seats or []:
        code = _CANDIDATE_SEAT_CODE_MAP.get(seat)
        if code and code not in seen:
            seen.add(code)
            codes.append(code)
    return codes or ["O"]


def _select_seat_type_code(seats: list[str]) -> str:
    return _select_seat_type_codes(seats)[0]


def _build_candidate_plans(
    target_tickets: list[dict],
    seat_type_codes: list[str],
) -> list[tuple[dict, str]]:
    """按车次优先级与席别优先级展开候补组合，自动去重并遵守 12306 60 项上限。"""
    plans: list[tuple[dict, str]] = []
    seen: set[tuple[str, str]] = set()
    for ticket in target_tickets:
        train_code = str(ticket.get("station_train_code") or "").upper()
        stock_map = ticket.get("seats") if isinstance(ticket.get("seats"), dict) else None
        per_train_codes: list[str] = []
        if stock_map is not None:
            for code in seat_type_codes:
                stock_key = _CANDIDATE_SEAT_STOCK_KEY.get(code)
                if stock_key and stock_key in stock_map:
                    val = str(stock_map.get(stock_key) or "").strip()
                    if val in ("", "--"):
                        continue
                per_train_codes.append(code)
        effective_codes = per_train_codes or list(seat_type_codes)
        for code in effective_codes:
            key = (train_code, code)
            if key in seen:
                continue
            seen.add(key)
            plans.append((ticket, code))
            if len(plans) >= MAX_CANDIDATE_PLANS:
                return plans
    return plans


def _parse_passengers_from_init(html_or_payload: Any) -> list[dict]:
    if isinstance(html_or_payload, dict):
        data = html_or_payload.get("data") or {}
        rows = data.get("normal_passengers") or data.get("normalPassengers")
        if rows:
            return rows
        rows = data.get("normal_passenger")
        if rows:
            return rows
    elif isinstance(html_or_payload, str):
        m = re.search(
            r"normal_passengers\s*[=:]\s*(\[[\s\S]+?\])\s*[;,]",
            html_or_payload,
        )
        if m:
            try:
                import json
                return json.loads(m.group(1))
            except Exception:
                return []
    return []


def _build_passenger_strs(
    passenger_dicts: list[dict],
    wanted_names: list[str],
    seat_type_code: str,
) -> Optional[dict]:
    matched: list[dict] = []
    for n in wanted_names:
        for p in passenger_dicts:
            if (p.get("passenger_name") or "").strip() == n.strip():
                matched.append(p)
                break
    if len(matched) != len(wanted_names):
        return None

    pt_parts: list[str] = []
    op_parts: list[str] = []
    for p in matched:
        ticket_type = p.get("passenger_type") or "1"
        pt_parts.append(
            f"{seat_type_code},0,{ticket_type},{p.get('passenger_name', '')},"
            f"{p.get('passenger_id_type_code', '1')},{p.get('passenger_id_no', '')},"
            f"{p.get('mobile_no', '')},N,{p.get('allEncStr', '')}"
        )
        op_parts.append(
            f"{p.get('passenger_name', '')},{p.get('passenger_id_type_code', '1')},"
            f"{p.get('passenger_id_no', '')},{ticket_type}_"
        )
    return {
        "passenger_ticket_str": "_".join(pt_parts),
        "old_passenger_str": "".join(op_parts),
        "count": len(matched),
    }


def _candidate_passenger_info(passengers: list[dict], wanted_names: list[str]) -> Optional[str]:
    """按 12306 候补确认页的 passengerInfo 格式填写已选乘车人。"""
    by_name = {str(p.get("passenger_name") or "").strip(): p for p in passengers}
    parts: list[str] = []
    for name in wanted_names:
        p = by_name.get(name.strip())
        if not p or str(p.get("passenger_type") or "1") != "1":
            return None
        fields = (
            "1", p.get("passenger_name"), p.get("passenger_id_type_code"),
            p.get("passenger_id_no"), p.get("allEncStr"), "0",
        )
        if any(not value for value in fields):
            return None
        parts.append("#".join(str(value) for value in fields))
    return ";".join(parts) + ";" if parts else None


def _realize_limit_minutes(options: object) -> Optional[str]:
    """优先等到开车前 20 分钟，只从铁路实际提供的时间中选择。"""
    if not isinstance(options, list):
        return None
    minutes = []
    for value in options:
        if not isinstance(value, (str, int)) or not str(value).isdecimal():
            continue
        try:
            minute = int(value)
        except ValueError:
            continue
        if minute > 0:
            minutes.append(minute)
    if not minutes:
        return None
    return str(min((m for m in minutes if m >= 20), default=max(minutes)))


def try_book_for_route(
    user_id: str,
    route: dict,
    target_date: str,
    *,
    dry_run: bool = False,
) -> dict:
    """所有真实候补共用订单核对；同一账号按顺序核对并提交。"""
    if dry_run:
        return _submit_for_route(user_id, route, target_date, dry_run=True)
    with _attempted_lock:
        lock = _submission_locks.setdefault(user_id, threading.Lock())
    from . import trip_guard
    with lock, trip_guard.submission_lock(user_id):
        if _attempted_recently(user_id, route.get("name") or "?", target_date):
            return _result(False, "dedup", "24h 内已尝试确认候补，跳过避免重复提交")
        if not route.get("trains"):
            return _result(False, "config", "route 未配置 trains")
        from . import order_history
        blocked = order_history.candidate_block_reason(user_id, route, target_date)
        if blocked:
            return _result(False, "order_check", blocked)
        guard_key = (user_id, route.get("name") or "?", target_date)
        previous_guard_key = getattr(_guard_checked_local, "key", None)
        _guard_checked_local.key = guard_key
        try:
            return _submit_for_route(user_id, route, target_date)
        finally:
            _guard_checked_local.key = previous_guard_key


def _submit_for_route(
    user_id: str, route: dict, target_date: str, *, dry_run: bool = False,
) -> dict:
    """对一条 route 抢失败的目标日期发起候补订单（per-user）。"""
    name = route.get("name") or "?"
    if not dry_run and _attempted_recently(user_id, name, target_date):
        return _result(False, "dedup", "24h 内已尝试确认候补，跳过避免重复提交")

    train_codes = list(route.get("trains") or [])
    if not train_codes:
        return _result(False, "config", "route 未配置 trains")
    from . import owner_store
    passengers = [p for p in (route.get("passengers") or []) if p]
    if not passengers:
        if cfg.PASSENGER_NAME_DEFAULT and owner_store.is_owner(user_id):
            passengers = [cfg.PASSENGER_NAME_DEFAULT]
        else:
            return _result(False, "config", "未配置乘车人（请在任务中勾选乘车人）")

    try:
        sm = _stations_map(user_id)
    except Exception as e:
        return _result(False, "stations_map", str(e))
    fc = sm.get(route.get("from"))
    tc = sm.get(route.get("to"))
    if not fc or not tc:
        return _result(
            False, "stations_map",
            f"未知车站: from={route.get('from')} to={route.get('to')}",
        )

    fast_ip_cache_path = cfg.user_runtime_dir(user_id) / "fast_ip_cache.json"
    with login_service.authed_session(user_id) as client:
        # 先绑定最快节点再做登录复核，使 checkUser 与后续候补请求共用同一条温 TLS 连接。
        sale_query.pin_session_to_fastest_ip(client.session, BASE_URL, cache_path=fast_ip_cache_path)
        if not login_service.check_session_with_recovery(client, user_id):
            login_service.mark_business_failed(user_id, "candidate_purchase: check_session=False")
            return _result(False, "auth", "登录已失效，请重新扫码")

        lcquery_url = f"{BASE_URL}/lcquery/init"
        try:
            client.session.get(
                lcquery_url,
                timeout=sale_query.timeout_for_url(lcquery_url, client.cfg.request_timeout_seconds),
            )
        except Exception as e:
            log.info("lcquery/init 警告: %s", e)

        if _find_target_ticket is not _DEFAULT_FIND_TARGET_TICKET:
            single = _find_target_ticket(client, target_date, fc, tc, train_codes)
            target_tickets = [single] if single else []
        else:
            target_tickets = _find_target_tickets(client, target_date, fc, tc, train_codes)
        if not target_tickets:
            return _result(
                False, "query_tickets",
                f"目标日期 {target_date} 未查到匹配车次 {train_codes}",
            )

        configured_seats = route.get("seats") or ["二等座"]
        seat_type_codes = _select_seat_type_codes(configured_seats)
        selected_plans = _build_candidate_plans(target_tickets, seat_type_codes)
        accept_wseat = "Y" if "无座" in configured_seats else "N"
        secret_list = "".join(
            f"{urllib.parse.quote(t['secret_str'])}#{code}|"
            for t, code in selected_plans
        )
        selected_train_codes = list(
            dict.fromkeys(str(t.get("station_train_code") or "").upper() for t, _ in selected_plans)
        )
        trains_display = "/".join(selected_train_codes)
        submit_data = {
            "secretList": secret_list,
            "_json_att": "",
        }
        submit_url = f"{BASE_URL}/otn/afterNate/submitOrderRequest"
        try:
            r = client.session.post(
                submit_url,
                data=submit_data,
                headers={"Referer": f"{BASE_URL}/lcquery/init"},
                timeout=sale_query.timeout_for_url(submit_url, client.cfg.request_timeout_seconds),
            )
            payload = r.json() or {}
        except Exception as e:
            return _result(False, "submitOrderRequest", f"网络/解析异常: {e}")
        if not payload.get("status") or not payload.get("data", {}).get("flag"):
            msg = payload.get("messages") or payload.get("data", {}).get("msg") or payload
            return _result(False, "submitOrderRequest", f"12306 拒绝: {msg}")

        if dry_run:
            return _result(True, "submitOrderRequest", "dry_run OK（已通过 12306 提交校验，未真实确认）")

        # 官网候补页分别从 getPassengerDTOs 取联系人、从 passengerInitApi
        # 取待候补车次。后者不返回普通购票流程使用的提交 token。
        headers = {"Referer": f"{BASE_URL}/otn/view/lineUp_toPay.html"}
        passengers_url = f"{BASE_URL}/otn/confirmPassenger/getPassengerDTOs"
        try:
            r = client.session.post(
                passengers_url,
                data={"_json_att": ""}, headers=headers,
                timeout=sale_query.timeout_for_url(passengers_url, client.cfg.request_timeout_seconds),
            )
            payload = r.json() or {}
        except Exception as e:
            return _result(False, "getPassengerDTOs", f"网络/解析异常: {e}")
        passenger_dicts = (payload.get("data") or {}).get("normal_passengers") or []
        if payload.get("status") is not True or not isinstance(passenger_dicts, list):
            return _result(False, "getPassengerDTOs", "12306 未返回可用的常用联系人列表")
        ambiguous = [name for name in passengers if sum(p.get("passenger_name") == name for p in passenger_dicts) > 1]
        if ambiguous:
            return _result(False, "build_passengers", f"乘车人存在同名联系人：{'、'.join(ambiguous)}，请先核实，暂不提交候补")
        passenger_info = _candidate_passenger_info(passenger_dicts, passengers)
        if not passenger_info:
            found = {str(p.get("passenger_name") or "").strip() for p in passenger_dicts}
            missing = [name for name in passengers if name.strip() not in found]
            reason = (
                f"以下乘车人未在常用联系人里找到：{'、'.join(missing)}"
                if missing else "所选乘车人的资料不完整或票种需要人工确认"
            )
            return _result(False, "build_passengers", reason)

        init_api_url = f"{BASE_URL}/otn/afterNate/passengerInitApi"
        try:
            r = client.session.post(
                init_api_url,
                data={"_json_att": ""}, headers=headers,
                timeout=sale_query.timeout_for_url(init_api_url, client.cfg.request_timeout_seconds),
            )
            payload = r.json() or {}
        except Exception as e:
            return _result(False, "passengerInitApi", f"网络/解析异常: {e}")
        data = payload.get("data") or {}
        hb_trains = data.get("hbTrainList") or []
        if payload.get("status") is not True or not isinstance(hb_trains, list):
            return _result(False, "passengerInitApi", "12306 未返回候补车次")
        expected_plans = {
            (str(t.get("station_train_code") or "").upper(), _norm_date(target_date), code)
            for t, code in selected_plans
        }
        returned_plans = {
            (str(t.get("station_train_code") or "").upper(), _norm_date(t.get("train_date")), t.get("seat_type_code"))
            for t in hb_trains
        }
        if len(hb_trains) != len(expected_plans) or returned_plans != expected_plans:
            return _result(False, "passengerInitApi", "12306 返回的候补车次与本次路线不一致，已停止提交")
        if str(data.get("if_check_slide_passcode")) == "1" or str(data.get("checkcode")) == "94":
            return _result(False, "verification", "12306 要求滑块或扫码核验，请到官网完成候补")
        realize_limit = _realize_limit_minutes(data.get("jzdhDiffSelect"))
        if not realize_limit:
            return _result(False, "passengerInitApi", "12306 未返回有效的候补截止时间")

        confirm_data = {
            "passengerInfo": passenger_info,
            "jzParam": "",
            "hbTrain": "",
            "lkParam": "",
            "sessionId": "",
            "sig": "",
            "scene": "nc_login",
            "encryptedData": "",
            "if_receive_wseat": accept_wseat,
            "realize_limit_time_diff": realize_limit,
            "plans": "",
            "tmp_train_date": "",
            "tmp_train_time": "",
            "add_train_flag": "N",
            "add_train_seat_type_code": "",
        }
        from . import trip_guard
        if getattr(_guard_checked_local, "key", None) == (user_id, name, target_date):
            if trip_guard.snapshot(user_id).get("pending_submission"):
                return _result(
                    False,
                    "order_check",
                    "前次最终提交尚未核实结果，暂停再次抢票和候补，请先查看12306订单。",
                )
        else:
            check = trip_guard.check_route(user_id, route, target_date, client=client)
            if check["state"] != "allow":
                return _result(False, "order_check", check["reason"])
        if not _claim_confirmation(user_id, name, target_date):
            return _result(False, "dedup", "24h 内已尝试确认候补，跳过避免重复提交")
        trip_guard.begin_confirmation(user_id, route, target_date, "candidate")
        confirm_url = f"{BASE_URL}/otn/afterNate/confirmHB"
        try:
            r = client.session.post(
                confirm_url,
                data=confirm_data,
                headers=headers,
                timeout=sale_query.timeout_for_url(confirm_url, client.cfg.request_timeout_seconds),
            )
            r.raise_for_status()
            payload = r.json() or {}
        except Exception as e:
            return _result(False, "confirm_uncertain", f"确认请求结果不明，请到 12306 核实：{e}")
        confirm_result = payload.get("data") if isinstance(payload, dict) else None
        if (isinstance(confirm_result, dict) and payload.get("status") is True
                and confirm_result.get("flag") is False):
            msg = payload.get("messages") or confirm_result.get("msg") or "12306 未接受候补请求"
            _release_confirmation(user_id, name, target_date)
            trip_guard.confirmation_rejected(user_id)
            return _result(False, "confirmHB", f"12306 拒绝: {msg}")
        if (not isinstance(confirm_result, dict) or payload.get("status") is not True
                or confirm_result.get("flag") is not True or confirm_result.get("msg")):
            return _result(False, "confirm_uncertain", "确认回复不完整，结果待核实，请先到 12306 查看订单，暂不重复提交")

        # 官网在确认后继续轮询排队接口；不能只凭 confirmHB 的 HTTP 200 报成功。
        import requests as _requests
        transient_net_errors = 0
        queue_url = f"{BASE_URL}/otn/afterNate/queryQueue"
        for attempt_idx in range(CANDIDATE_QUEUE_POLL_ATTEMPTS):
            try:
                r = client.session.post(
                    queue_url,
                    data={}, headers=headers,
                    timeout=sale_query.timeout_for_url(queue_url, client.cfg.request_timeout_seconds),
                )
                r.raise_for_status()
                queue_payload = r.json()
                if not isinstance(queue_payload, dict) or queue_payload.get("status") is not True:
                    return _result(False, "queue_uncertain", "候补排队查询未确认成功，请到 12306 核实，暂不重复提交")
                queue = queue_payload.get("data")
                if not isinstance(queue, dict):
                    return _result(False, "queue_uncertain", "候补排队回复不完整，请到 12306 核实，暂不重复提交")
            except _requests.RequestException as e:
                transient_net_errors += 1
                if transient_net_errors <= 2 and attempt_idx < CANDIDATE_QUEUE_POLL_ATTEMPTS - 1:
                    time.sleep(1)
                    continue
                return _result(False, "queue_uncertain", f"候补排队结果不明，请到 12306 核实：{e}")
            except Exception as e:
                return _result(False, "queue_uncertain", f"候补排队结果不明，请到 12306 核实：{e}")
            if str(queue.get("status")) == "1" and queue.get("flag") is True:
                login_service.mark_business_ok(user_id)
                from . import order_history
                order_history.watch_payments(user_id)
                order_no = _submitted_order_no(confirm_result, queue)
                receipt = f"候补订单号：{order_no}" if order_no else "这次未能核对候补单号，后续状态请在 12306 查看。"
                notice_args = (
                    user_id, "candidate_submitted",
                    f"📝 候补待支付 · {target_date} {name}",
                    (
                        f"路线：{name}({route.get('from')}→{route.get('to')})\n"
                        f"车次：{trains_display}\n"
                        f"目标日期：{target_date}\n"
                        "12306 已确认候补请求。请尽快到 12306 完成支付；"
                        f"支付后才会等待兑现。\n{receipt}"
                    ),
                )
                deferred_queue = getattr(_deferred_notice_local, "queue", None)
                if isinstance(deferred_queue, list):
                    deferred_queue.append(notice_args)
                else:
                    try:
                        from . import notifier
                        notifier.push(*notice_args)
                    except Exception:
                        log.warning("候补已确认，但待支付通知发送异常 user=%s", user_id, exc_info=True)
                return _result(
                    True, "queryQueue", "12306 已确认候补请求，请尽快完成支付",
                    order_no=order_no,
                    train_no=trains_display,
                    target_date=target_date,
                )
            if str(queue.get("status")) == "-1" or queue.get("flag") is False:
                _release_confirmation(user_id, name, target_date)
                trip_guard.confirmation_rejected(user_id)
                return _result(False, "queryQueue", str(queue.get("msg") or "12306 候补排队失败"))
            time.sleep(CANDIDATE_QUEUE_POLL_INTERVAL)
        return _result(False, "queue_uncertain", "候补仍在排队，请到 12306 核实，暂不重复提交")
