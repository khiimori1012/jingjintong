"""12306 历史订单 / 未完成订单查询 + 文件缓存（per-user）。

每个用户独立一份：
  data/users/<user_id>/orders_cache.json

12306 三个相关接口（基于会话 cookie 鉴权）：
  - POST /otn/queryOrder/queryMyOrder        已完成历史
  - POST /otn/queryOrder/queryMyOrderNoComplete  未完成（待支付 / 排队中）
  - POST /otn/afterNateOrder/queryQueue       候补待支付
  - POST /otn/afterNateOrder/queryUnHonourHOrder / queryProcessedHOrder
                                               候补待兑现 / 已处理
"""
from __future__ import annotations

import logging
import random
import re
import threading
from datetime import date, datetime, timedelta
from typing import Any

import requests

from . import config as cfg
from . import login_service
from . import order_query_diagnostics
from . import grab_history
from . import candidate_history
from . import booking_session
from .store import JSONStore

log = logging.getLogger("train.orders")

_NETWORK_FAIL_THRESHOLD = 3
_BASE_URL = "https://kyfw.12306.cn"
_CACHE_TTL_SECONDS = 600
_MAX_PAGE_SIZE = 50
_CHUNK_DAYS = 180


# ---- per-user 状态 ----

class _UserState:
    """auto_refresh 内部计数器，per-user。

    - lock：query_history 内部对 cache 的读改写互斥（单 user）
    - network_state：连续网络故障计数（≥3 推 network 通知）
    - candidate_seen：本进程已处理的待支付 order_no 集合（防重）
    - cold_start_done：进程刚起的第一次完整查询是否完成
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.network_state = {"fail_streak": 0, "notified": False, "last_reason": "", "first_fail_at": None}
        self.network_lock = threading.Lock()
        self.candidate_seen: set[tuple[bool, str]] = set()
        self.candidate_seen_lock = threading.Lock()
        self.notice_send_lock = threading.Lock()
        self.cold_start_done = False
        self.payment_watch_until = datetime.min
        self.refresh_deferred = False
        self.next_background_refresh_at = datetime.min
        self.last_background_query_started_at = datetime.min
        self.next_night_account_check = False


_user_states: dict[str, _UserState] = {}
_user_states_lock = threading.Lock()


def _state_for(user_id: str) -> _UserState:
    with _user_states_lock:
        s = _user_states.get(user_id)
        if s is None:
            s = _UserState()
            _user_states[user_id] = s
        return s


# ---- file cache ----

def watch_payments(user_id: str) -> None:
    """候补刚确认但尚未拿到订单号时，尽快查出待支付订单。"""
    _state_for(user_id).payment_watch_until = datetime.now() + timedelta(minutes=5)


def _cache_path(user_id: str):
    return cfg.user_orders_cache_file(user_id)


_cache_stores: dict[object, JSONStore] = {}
_cache_stores_lock = threading.Lock()


def _cache_store(user_id: str) -> JSONStore:
    path = _cache_path(user_id)
    with _cache_stores_lock:
        store = _cache_stores.get(path)
        if store is None:
            store = JSONStore(path, default={})
            _cache_stores[path] = store
        return store


def _read_cache(user_id: str) -> dict:
    data = _cache_store(user_id).read()
    if not isinstance(data, dict):
        raise ValueError("订单记录格式异常，无法安全更新")
    return data


def _write_cache(user_id: str, data: dict) -> None:
    _cache_store(user_id).write(data)


def _is_cache_fresh(cache: dict, start: date, end: date) -> bool:
    fetched_at = cache.get("fetched_at")
    if not fetched_at:
        return False
    try:
        ts = datetime.fromisoformat(fetched_at)
    except Exception:
        return False
    if (datetime.now() - ts).total_seconds() > _CACHE_TTL_SECONDS:
        return False
    cached_start = cache.get("range", [None, None])[0]
    cached_end = cache.get("range", [None, None])[1]
    if not cached_start or not cached_end:
        return False
    return cached_start <= start.isoformat() and cached_end >= end.isoformat()


# ---- 12306 调用 ----

def _first(d: dict, *keys: str) -> Any:
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return None


def _ordinary_order_id(row: dict) -> str | None:
    value = _first(row, "sequence_no", "order_id", "sequenceNo", "orderSequenceNo", "sequence_no_str")
    return value if isinstance(value, str) and value.strip() else None


def _preflight_orders(client, user_id: str) -> None:
    """假设 client 已通过 authed_session 拿到（持锁）。只做前置登录检查，直接调用真正订单接口。

    不再访问已跳转登录页的老入口 /otn/queryOrder/init，避免误触发换票据循环和 502。
    lenient=True：fresh-ok 宽限窗口内 check_session 假阴性也放过，避免扫码完跳主页时
    loadOrders 触发的 401 → 前端把 12306 cookies 失效误判成 webapp 会话失效跳 /auth.html →
    再跳 / 的"画面闪变"循环。
    """
    if not login_service.check_session_with_recovery(client, user_id, lenient=True):
        login_service.mark_business_failed(user_id, "12306 确认未登录，现有凭证未能恢复，请重新扫码")
        raise login_service.LoginRequiredError("12306 登录未能恢复，请重新扫码")


def _order_data(response, *, allow_empty: bool = False) -> dict:
    payload = login_service.response_json(response, "订单查询")
    if payload.get("status") is not True:
        raise login_service.RailwayResponseError("12306 未确认订单查询成功，保留上次完整结果")
    data = payload.get("data")
    # 已实测：没有待支付订单时，12306 返回 status=true、httpstatus=200、
    # messages=[]，且省略 data。仅这个端点接受该正常空结果。
    if allow_empty and data is None and payload.get("httpstatus") == 200 and payload.get("messages") == []:
        return {}
    if not isinstance(data, dict):
        raise login_service.RailwayResponseError("订单查询返回的数据格式异常，保留上次完整结果")
    return data


def _validate_rows(rows) -> None:
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise login_service.RailwayResponseError("订单列表格式异常，保留上次完整结果")


def _fetch_history_chunk(client, start: date, end: date, *, query_where: str = "G") -> list[dict]:
    rows: list[dict] = []
    page = 0
    while True:
        r = order_query_diagnostics.post(
            client, f"{_BASE_URL}/otn/queryOrder/queryMyOrder",
            data={
                "come_from_flag": "my_order",
                "query_where": query_where,
                "queryStartDate": start.isoformat(),
                "queryEndDate": end.isoformat(),
                "queryType": "2",
                "query_type": "2",
                "pageIndex": page,
                "pageSize": _MAX_PAGE_SIZE,
                "sequeue_train_name": "",
                "_json_att": "",
            },
            headers={"Referer": f"{_BASE_URL}/otn/queryOrder/init"},
            timeout=client.cfg.request_timeout_seconds,
        )
        data = _order_data(r)
        page_rows = (
            data.get("OrderDTODataList")
            or data.get("orderDTODataList")
            or data.get("orders")
            or []
        )
        _validate_rows(page_rows)
        if not page_rows:
            break
        rows.extend(page_rows)
        if len(page_rows) < _MAX_PAGE_SIZE:
            break
        page += 1
        if page > 20:
            raise login_service.RailwayResponseError("订单查询超过分页上限，保留上次完整结果")
    return rows


_PENDING_QUEUE_BLOCK_MSG = "12306 仍有订单在排队，未完成订单暂无法核实"
_STRICT_INT_RE = re.compile(r"^(?:0|-?[1-9][0-9]{0,5})$")
_CACHE_MESSAGE_KEYS = ("message", "msg", "errMsg", "errorMsg")
_CONFIRMED_FAILED_WAIT_TIMES = frozenset({-2, -3})


def _parse_strict_int(value: Any) -> int | None:
    """严格解析整数或去空白后的纯十进制整数字符串；拒绝 bool、float 及其他类型。"""
    if isinstance(value, bool):
        return None
    if type(value) is int:
        return value
    if isinstance(value, str):
        text = value.strip()
        if _STRICT_INT_RE.fullmatch(text):
            return int(text)
    return None


def _has_only_empty_order_lists(mapping: dict) -> bool:
    """校验 orderDBList / orderCacheDTOList 均为缺失、None 或空列表（非列表或元素非 dict 一律 fail-closed）。"""
    for key in ("orderDBList", "orderCacheDTOList"):
        value = mapping.get(key)
        if value is None:
            continue
        try:
            _validate_rows(value)
        except login_service.RailwayResponseError:
            return False
        if value:
            return False
    return True


def _extract_cache_failure_messages(cache_dto: dict) -> list[str]:
    """提取 orderCacheDTO.message 中的非空提示文本（仅用于校验存在性与脱敏过滤，严禁原文落日志）。"""
    msg = cache_dto.get("message")
    if isinstance(msg, str):
        text = msg.strip()
        return [text] if text else []
    if isinstance(msg, dict):
        return [
            value.strip()
            for key in _CACHE_MESSAGE_KEYS
            for value in (msg.get(key),)
            if isinstance(value, str) and value.strip()
        ]
    return []


def _is_confirmed_failed_order_cache(data: dict) -> bool:
    """闸门 A：本地严格核验 queryMyOrderNoComplete 的已失败排队缓存特征，任一不满足即 fail-closed。"""
    if not isinstance(data, dict):
        return False
    if not _has_only_empty_order_lists(data):
        return False
    if order_query_diagnostics.has_order_number(data):
        return False
    cache_dto = data.get("orderCacheDTO")
    if not isinstance(cache_dto, dict) or not cache_dto:
        return False
    if order_query_diagnostics.has_order_number(cache_dto):
        return False
    if _parse_strict_int(cache_dto.get("status")) != 3:
        return False
    if _parse_strict_int(cache_dto.get("waitTime")) not in _CONFIRMED_FAILED_WAIT_TIMES:
        return False
    if "waitCount" in cache_dto and cache_dto.get("waitCount") is not None:
        if _parse_strict_int(cache_dto.get("waitCount")) != 0:
            return False
    if not _extract_cache_failure_messages(cache_dto):
        return False
    return True


def _confirm_failed_order_cache(client) -> dict | None:
    """闸门 B：调用 12306 官网只读接口 initNoCompleteQueueApi 二次确认出票已失败（LoginRequiredError 原样透传）。"""
    url = f"{_BASE_URL}/otn/queryOrder/initNoCompleteQueueApi"
    try:
        r_queue = order_query_diagnostics.post(
            client,
            url,
            headers={"Referer": f"{_BASE_URL}/otn/view/train_order.html"},
            timeout=client.cfg.request_timeout_seconds,
        )
        order_query_diagnostics.check_queue_reply(r_queue, url)
        queue_data = _order_data(r_queue, allow_empty=False)
    except login_service.LoginRequiredError:
        raise
    except (requests.RequestException, OSError, login_service.RailwayResponseError, ValueError):
        return None
    if queue_data.get("current_page") != "fail":
        return None
    if order_query_diagnostics.has_order_number(queue_data):
        return None
    if not _has_only_empty_order_lists(queue_data):
        return None
    nested_cache = queue_data.get("orderCacheDTO")
    if nested_cache is not None:
        if not isinstance(nested_cache, dict):
            return None
        if order_query_diagnostics.has_order_number(nested_cache):
            return None
        if nested_cache.get("status") is not None and _parse_strict_int(nested_cache.get("status")) != 3:
            return None
        if (
            nested_cache.get("waitTime") is not None
            and _parse_strict_int(nested_cache.get("waitTime")) not in _CONFIRMED_FAILED_WAIT_TIMES
        ):
            return None
        if (
            nested_cache.get("waitCount") is not None
            and _parse_strict_int(nested_cache.get("waitCount")) != 0
        ):
            return None
    return queue_data


def _fetch_pending(client) -> list[dict]:
    r = order_query_diagnostics.post(
        client, f"{_BASE_URL}/otn/queryOrder/queryMyOrderNoComplete",
        data={"_json_att": ""},
        headers={"Referer": f"{_BASE_URL}/otn/queryOrder/init"},
        timeout=client.cfg.request_timeout_seconds,
    )
    data = _order_data(r, allow_empty=True)
    if data.get("to_page") == "cache" or data.get("orderCacheDTO"):
        if _is_confirmed_failed_order_cache(data):
            queue_data = _confirm_failed_order_cache(client)
            if queue_data is not None:
                cache_dto = data["orderCacheDTO"]
                status_val = _parse_strict_int(cache_dto.get("status"))
                wait_time_val = _parse_strict_int(cache_dto.get("waitTime"))
                notices = order_query_diagnostics._notices([
                    *_extract_cache_failure_messages(cache_dto),
                    queue_data.get("errorMsgInfo"),
                ])
                log.info(
                    "未完成订单排队缓存经 12306 服务端确认已出票失败，按无未完成订单继续："
                    "status=%d waitTime=%d current_page=%s notices=%s",
                    status_val,
                    wait_time_val,
                    queue_data["current_page"],
                    notices,
                )
                return []
        raise login_service.RailwayResponseError(_PENDING_QUEUE_BLOCK_MSG)
    rows = data.get("orderDBList")
    cached_rows = data.get("orderCacheDTOList")
    for value in (rows, cached_rows):
        if value is not None:
            _validate_rows(value)
    if data and rows is None and cached_rows is None:
        raise login_service.RailwayResponseError("12306 未返回可核实的未完成订单列表")
    return rows or cached_rows or []


def _fetch_candidate(client, start: date, end: date) -> list[dict]:
    # 与官网 /otn/view/lineUp_order.html 使用同样的三个只读查询。
    # 官网候补日期选择器只提供今天前后 29 天；更早记录保留在本地缓存。
    headers = {"Referer": f"{_BASE_URL}/otn/view/lineUp_order.html"}
    base = f"{_BASE_URL}/otn/afterNateOrder"
    data = _order_data(order_query_diagnostics.post(
        client, f"{base}/queryQueue", headers=headers,
        timeout=client.cfg.request_timeout_seconds,
    ))
    rows: list[dict] = []
    queue_order_missing = False
    if data.get("flag") is True:
        queue_status = data.get("status")
        if queue_status in (2, -1):
            pass  # 官网：没有待支付订单，或此前的提交失败。
        elif queue_status == 1 or data.get("isAsync") is False:
            order = data.get("order")
            if not isinstance(order, dict) or not order:
                if queue_status == 1 and data.get("isAsync") is True:
                    queue_order_missing = True
                else:
                    raise login_service.RailwayResponseError("候补待支付查询缺少订单内容")
            else:
                rows.append({**order, "_candidate_stage": "payment"})
        else:
            raise login_service.RailwayResponseError("候补提交仍在排队或状态不明确，保留上次候补结果")
    elif not (data.get("flag") is False and data.get("isAsync") is False and not data.get("msg")):
        raise login_service.RailwayResponseError("未能确认候补待支付查询结果")
    counts = {"payment": len(rows), "waiting": 0, "processed": 0}
    today = date.today()
    start, end = max(start, today - timedelta(days=29)), min(end, today + timedelta(days=29))
    if start <= end:
        for endpoint, stage in (("queryUnHonourHOrder", "waiting"), ("queryProcessedHOrder", "processed")):
            page = 0
            while True:
                data = _order_data(order_query_diagnostics.post(
                    client, f"{base}/{endpoint}",
                    data={"page_no": page, "query_start_date": start.isoformat(), "query_end_date": end.isoformat()},
                    headers=headers, timeout=client.cfg.request_timeout_seconds,
                ))
                page_rows = data.get("list")
                _validate_rows(page_rows)
                if not page_rows:
                    if page:
                        raise login_service.RailwayResponseError("候补分页结果不完整，保留上次候补结果")
                    break
                try:
                    total_pages = int(page_rows[0]["total_page"])
                except (KeyError, TypeError, ValueError):
                    raise login_service.RailwayResponseError("候补订单缺少有效分页信息") from None
                if total_pages <= page or total_pages > 21:
                    raise login_service.RailwayResponseError("候补订单分页信息异常或超过查询上限")
                rows.extend({**row, "_candidate_stage": stage} for row in page_rows)
                counts[stage] += len(page_rows)
                page += 1
                if page >= total_pages:
                    break
    if queue_order_missing and not any(
        row.get("_candidate_stage") == "waiting"
        and str(row.get("reserve_time") or "").startswith(today.isoformat())
        for row in rows
    ):
        raise login_service.RailwayResponseError("候补待支付查询缺少订单内容")
    log.info("候补查询完成：待支付=%d，待兑现=%d，已处理=%d", counts["payment"], counts["waiting"], counts["processed"])
    return rows


_DATE_RE = re.compile(r"(\d{4})[-/]?(\d{2})[-/]?(\d{2})")


def _parse_iso_date(value: Any) -> str | None:
    if not value:
        return None
    m = _DATE_RE.search(str(value))
    if not m:
        return None
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"


def _parse_time(value: Any) -> str | None:
    if not value:
        return None
    m = re.search(r"(\d{2}):(\d{2})", str(value))
    if not m:
        return None
    return f"{m.group(1)}:{m.group(2)}"


def _arrival_fields(*rows: dict) -> dict:
    """只保存明确的到达日期或历时；只有钟点时不猜是否跨天。"""
    out = {}
    for row in rows:
        value = _first(row, "arrive_train_date_page", "arriveTrainDatePage", "arrival_datetime", "arrival_at")
        day, clock = _parse_iso_date(value), _parse_time(value)
        if day and clock:
            out["arrival_at"] = day + "T" + clock
        duration = _first(row, "duration", "lishi", "run_time")
        if isinstance(duration, str) and re.fullmatch(r"\d{1,3}:[0-5]\d", duration):
            out["duration"] = duration
    return out


def _normalize_history(orders: list[dict]) -> list[dict]:
    out: list[dict] = []
    for order in orders:
        order_no = _first(order, "sequence_no", "order_id", "sequenceNo")
        order_date = _first(order, "order_date", "orderDate")
        tickets = order.get("tickets") or order.get("ticketList") or []
        for t in tickets:
            station_dto = t.get("stationTrainDTO") or {}
            train_dto = station_dto.get("trainDTO") or {}
            passenger_dto = t.get("passengerDTO") or {}
            status_dto = t.get("ticketStatusDTO") or {}
            train_code = (
                _first(train_dto, "train_code", "trainCode", "station_train_code")
                or _first(station_dto, "station_train_code", "stationTrainCode", "train_code")
                or _first(t, "train_code_name", "stationTrainCode", "train_code")
            )
            from_station = (
                _first(station_dto, "from_station_name", "fromStationName", "start_station_name")
                or _first(t, "from_station_name", "fromStationName")
            )
            to_station = (
                _first(station_dto, "to_station_name", "toStationName")
                or _first(t, "to_station_name", "toStationName")
            )
            travel_dt = (
                _first(station_dto, "start_train_date_page", "startTrainDatePage", "train_date")
                or _first(t, "start_train_date_page", "startTrainDatePage", "train_date_page")
            )
            travel_date = _parse_iso_date(travel_dt)
            departure_time = _parse_time(travel_dt) or _parse_time(
                _first(station_dto, "start_time", "startTime")
            )
            seat_name = (
                _first(t, "ticket_type_name", "seat_type_name", "seatTypeName", "ticketTypeName")
                or _first(status_dto, "seat_type_name", "seatTypeName", "ticket_type_name")
            )
            coach = (
                _first(t, "coach_name", "coachName")
                or _first(status_dto, "coach_name", "coachName")
            )
            seat_no = (
                _first(t, "seat_no", "seatNo")
                or _first(status_dto, "seat_no", "seatNo")
            )
            seat_label_parts = []
            if coach:
                seat_label_parts.append(f"{coach}车")
            if seat_no:
                seat_label_parts.append(seat_no)
            seat_label = "".join(seat_label_parts) if seat_label_parts else None
            ticket_status = (
                _first(t, "ticket_status_name", "ticketStatusName")
                or _first(status_dto, "ticket_status_name", "ticketStatusName")
            )
            price = (
                _first(t, "str_ticket_price_page", "ticket_price", "ticketPrice")
                or _first(status_dto, "ticket_price_str", "str_ticket_price_page")
            )
            passenger = (
                _first(t, "passenger_name", "passengerName")
                or _first(passenger_dto, "passenger_name", "passengerName")
            )
            if not travel_date:
                continue
            out.append({
                "date": travel_date,
                "train_code": train_code,
                "from_station": from_station,
                "to_station": to_station,
                "departure_time": departure_time,
                "seat_name": seat_name,
                "seat_label": seat_label,
                "passenger_name": passenger,
                "status": ticket_status,
                "price": price,
                "order_no": order_no,
                "order_date": order_date,
                "is_pending": False,
                **_arrival_fields(t, station_dto),
            })
    return out


def _normalize_candidate(orders: list[dict]) -> list[dict]:
    out: list[dict] = []
    for order in orders:
        order_no = order.get("reserve_no")
        stage = order.get("_candidate_stage")
        segments, passengers = order.get("needs"), order.get("passengers")
        _validate_rows(segments)
        _validate_rows(passengers)
        if not order_no or not segments or not passengers or stage not in ("payment", "waiting", "processed"):
            raise login_service.RailwayResponseError("候补订单缺少车次、乘客或状态信息")
        for seg in segments:
            travel_date = _parse_iso_date(seg.get("train_date"))
            train_code = seg.get("board_train_code")
            status = {"payment": "待支付", "waiting": "待兑现"}.get(stage) or order.get("status_name")
            if stage == "processed" and str(order.get("status_code")) == "07":
                status = "已兑现（车票状态见普通订单）" if "1" in str(seg.get("batch_status", "")) else "未兑现（同单其他车次已兑现）"
            if not travel_date or not train_code or not status:
                raise login_service.RailwayResponseError("候补车次缺少日期、车次或状态")
            for passenger in passengers:
                if not passenger.get("passenger_name"):
                    raise login_service.RailwayResponseError("候补订单缺少乘客姓名")
                out.append({
                    "date": travel_date,
                    "train_code": train_code,
                    "from_station": seg.get("from_station_name"),
                    "to_station": seg.get("to_station_name"),
                    "departure_time": _parse_time(seg.get("start_time")),
                    "seat_name": seg.get("seat_name"),
                    "seat_label": None,
                    "passenger_name": passenger["passenger_name"],
                    "status": f"候补·{status}",
                    "price": None,
                    "order_no": order_no,
                    "order_date": order.get("reserve_time"),
                    "is_pending": stage != "processed",
                    "requires_payment": stage == "payment",
                    "is_candidate": True,
                    "candidate_stage": stage,
                    "candidate_outcome": (
                        "fulfilled" if stage == "processed" and str(order.get("status_code")) == "07"
                        and "1" in str(seg.get("batch_status", "")) else
                        "ended" if stage == "processed" else None
                    ),
                    **_arrival_fields(seg),
                })
    return out


def _scalar(value: Any) -> Any:
    if isinstance(value, list):
        non_empty = [v for v in value if v not in (None, "")]
        return non_empty[0] if len(non_empty) == 1 else None
    return value


def _normalize_pending(orders: list[dict]) -> list[dict]:
    out: list[dict] = []
    for order in orders:
        order_no = _first(order, "sequence_no", "orderSequenceNo", "sequence_no_str")
        order_date = _first(order, "order_date", "orderDate")
        tickets = order.get("tickets") or order.get("ticketList")
        if isinstance(tickets, list) and tickets:
            for t in tickets:
                if not isinstance(t, dict):
                    continue
                station_dto = t.get("stationTrainDTO") or {}
                train_dto = station_dto.get("trainDTO") or {}
                passenger_dto = t.get("passengerDTO") or {}
                status_dto = t.get("ticketStatusDTO") or {}
                train_code = (
                    _first(train_dto, "train_code", "trainCode", "station_train_code")
                    or _first(station_dto, "station_train_code", "stationTrainCode", "train_code")
                    or _first(t, "train_code_name", "stationTrainCode", "train_code")
                    or _scalar(_first(order, "train_code_name", "stationTrainCode", "train_code_page"))
                )
                from_station = (
                    _first(station_dto, "from_station_name", "fromStationName", "start_station_name")
                    or _first(t, "from_station_name", "fromStationName")
                    or _scalar(_first(order, "from_station_name", "fromStationName", "from_station_name_page"))
                )
                to_station = (
                    _first(station_dto, "to_station_name", "toStationName")
                    or _first(t, "to_station_name", "toStationName")
                    or _scalar(_first(order, "to_station_name", "toStationName", "to_station_name_page"))
                )
                travel_dt = (
                    _first(station_dto, "start_train_date_page", "startTrainDatePage", "train_date")
                    or _first(t, "start_train_date_page", "startTrainDatePage", "train_date_page")
                    or _first(order, "start_train_date_page", "startTrainDatePage", "train_date")
                )
                travel_date = _parse_iso_date(travel_dt)
                departure_time = (
                    _parse_time(travel_dt)
                    or _parse_time(_first(station_dto, "start_time", "startTime"))
                    or _parse_time(_first(order, "start_time", "startTime"))
                )
                seat_name = (
                    _first(t, "ticket_type_name", "seat_type_name", "seatTypeName", "ticketTypeName")
                    or _first(status_dto, "seat_type_name", "seatTypeName", "ticket_type_name")
                )
                coach = _first(t, "coach_name", "coachName") or _first(status_dto, "coach_name", "coachName")
                seat_no = _first(t, "seat_no", "seatNo") or _first(status_dto, "seat_no", "seatNo")
                seat_label = f"{coach}车{seat_no}" if coach and seat_no else (f"{coach}车" if coach else seat_no)
                status = (
                    _first(t, "ticket_status_name", "ticketStatusName")
                    or _first(status_dto, "ticket_status_name", "ticketStatusName")
                    or _first(order, "ticket_status_name", "ticketStatusName")
                    or "待支付"
                )
                price = (
                    _first(t, "str_ticket_price_page", "ticket_price", "ticketPrice")
                    or _first(status_dto, "ticket_price_str", "str_ticket_price_page")
                )
                passenger = (
                    _first(t, "passenger_name", "passengerName")
                    or _first(passenger_dto, "passenger_name", "passengerName")
                    or (_scalar(_first(order, "passenger_name", "passengerName", "array_passser_name_page"))
                        if len(tickets) == 1 else None)
                )
                if not travel_date:
                    continue
                out.append({
                    "date": travel_date,
                    "train_code": train_code,
                    "from_station": from_station,
                    "to_station": to_station,
                    "departure_time": departure_time,
                    "seat_name": seat_name,
                    "seat_label": seat_label,
                    "passenger_name": passenger,
                    "status": status,
                    "price": price,
                    "order_no": order_no,
                    "order_date": order_date,
                    "is_pending": True,
                    **_arrival_fields(t, station_dto, order),
                })
            continue
        if "tickets" in order or "ticketList" in order:
            continue
        train_code = _scalar(_first(order, "train_code_name", "stationTrainCode", "train_code_page"))
        from_station = _scalar(_first(order, "from_station_name", "fromStationName", "from_station_name_page"))
        to_station = _scalar(_first(order, "to_station_name", "toStationName", "to_station_name_page"))
        travel_dt = _first(
            order, "start_train_date_page", "startTrainDatePage", "train_date"
        )
        travel_date = _parse_iso_date(travel_dt)
        departure_time = _parse_time(travel_dt) or _parse_time(
            _first(order, "start_time", "startTime")
        )
        status = _first(order, "ticket_status_name", "ticketStatusName") or "待支付"
        passenger = _scalar(_first(order, "passenger_name", "passengerName", "array_passser_name_page"))
        if not travel_date:
            continue
        out.append({
            "date": travel_date,
            "train_code": train_code,
            "from_station": from_station,
            "to_station": to_station,
            "departure_time": departure_time,
            "seat_name": None,
            "seat_label": None,
            "passenger_name": passenger,
            "status": status,
            "price": None,
            "order_no": order_no,
            "order_date": order_date,
            "is_pending": True,
            **_arrival_fields(order),
        })
    return out


def _history_view(cache: dict, start: date, end: date, *, from_cache: bool) -> dict:
    s, e = start.isoformat(), end.isoformat()
    return {
        "tickets": [t for t in (cache.get("tickets") or []) if s <= (t.get("date") or "") <= e],
        "fetched_at": cache.get("fetched_at"),
        "from_cache": from_cache,
        "partial": bool(cache.get("partial")),
        "warnings": cache.get("warnings") or [],
        "guard_complete": cache.get("guard_complete", False),
        "fresh_tickets": [t for t in (cache.get("fresh_tickets") or []) if s <= (t.get("date") or "") <= e],
        "order_checks": {key: check for key, check in (cache.get("order_checks") or {}).items()
                         if s <= (check.get("date") or "") <= e},
    }


_NIGHT_PAUSE_NOTICE = (
    "当前为 12306 夜间维护时段（01:00–05:15），后台已切换为每 12～15 分钟轻量查单保活，"
    "当前展示上次查询结果；如需立刻核对可点击「刷新订单」（维护期可能遇拦截），05:15 后自动恢复全量查单。"
)


def cached_history(user_id: str, start: date, end: date) -> dict:
    """网页轮询只读取后台已保存的结果，不重复查询 12306。"""
    with booking_session.order_queries(user_id) as allowed:
        if not allowed:
            return _deferred_history(user_id, start, end)
        result = _history_view(_read_cache(user_id), start, end, from_cache=True)
        if _state_for(user_id).refresh_deferred:
            result["refresh_deferred"] = True
            result["warnings"] = [*result["warnings"], "抢票已结束，订单等待自动更新；当前显示上次查询结果。"]
        elif _should_pause_night_refresh(user_id, datetime.now()):
            result["night_paused"] = True
            if _NIGHT_PAUSE_NOTICE not in result["warnings"]:
                result["warnings"] = [*result["warnings"], _NIGHT_PAUSE_NOTICE]
        return result


def _deferred_history(user_id: str, start: date, end: date) -> dict:
    state = _state_for(user_id)
    if not state.refresh_deferred:
        log.info("[ORDER_REFRESH_DEFERRED] user=%s 正在抢票，订单查询暂停，结束后自动恢复", user_id)
    state.refresh_deferred = True
    result = _history_view(_read_cache(user_id), start, end, from_cache=True)
    result.update(refresh_deferred=True, guard_complete=False, fresh_tickets=[])
    result["warnings"] = [*result["warnings"], "正在抢票，订单刷新已暂停；当前显示上次结果，抢票结束后自动更新。"]
    return result


def _reconcile_submissions(cache, attempts, tickets, raw_orders, start, end,
                           query_started, checked_at, *, incomplete_reason="") -> dict:
    """有明确查询证据时更新结果，查询不完整时保留上次已核实的记录。"""
    checks = dict(cache.get("order_checks") or {})
    raw_ids = {_ordinary_order_id(row) for row in raw_orders}
    for attempt in attempts:
        if attempt.get("dry_run") or attempt.get("status") != "success" or not attempt.get("id"):
            continue
        oid, target = attempt.get("order_id"), attempt.get("target_date")
        check = {"order_no": oid, "date": target, "train_code": attempt.get("train_no"),
                 "state": "unverified", "checked_at": None, "attempted_at": checked_at}
        reason = incomplete_reason
        try:
            submitted = datetime.fromisoformat(attempt.get("finished_at") or "")
            in_range = start <= submitted.date() <= end and submitted <= query_started
        except (TypeError, ValueError):
            in_range = False
        matches = [t for t in tickets if not t.get("is_candidate") and t.get("order_no") == oid
                   and t.get("date") == target
                   and (not attempt.get("train_no") or t.get("train_code") == attempt["train_no"])]
        if oid and matches and all(t.get("status") for t in matches):
            check.update(state="found", checked_at=checked_at)
            reason = "已查询到对应的 12306 订单。"
        elif not reason:
            if not oid:
                reason = "旧提交记录缺少订单号，无法核对对应订单。"
            elif not in_range:
                reason = "本次查询未覆盖订单提交时间，等待重新核对。"
            elif oid in raw_ids or None in raw_ids:
                reason = "12306 返回的订单信息不完整，暂时无法确认对应车票。"
            else:
                check.update(state="not_found", checked_at=checked_at)
                reason = "本次完整查询未查到对应订单或车票，具体原因未知。"
        check["reason"] = reason
        previous = checks.get(attempt["id"]) or {}
        if (check["state"] == "unverified" and previous.get("state") == "found"
                and previous.get("checked_at")
                and previous.get("order_no") == oid and previous.get("date") == target
                and previous.get("train_code") == check["train_code"]):
            check.update(state="found", checked_at=previous["checked_at"],
                         reason=previous.get("reason"), refresh_error=reason)
        checks[attempt["id"]] = check
    return checks


# ---- 对外 API ----

def _guard_rows_complete(history: list[dict], pending: list[dict], history_norm: list[dict], pending_norm: list[dict]) -> bool:
    """被显示层略过的缺日期订单，不能被下单保护当成没有订单。"""
    rows = [o.get("tickets") or o.get("ticketList") for o in history]
    if not (all(isinstance(items, list) and items for items in rows)
            and len(history_norm) == sum(len(items) for items in rows)):
        return False
    expected_pending = 0
    for o in pending:
        if "tickets" in o or "ticketList" in o:
            items = o.get("tickets") or o.get("ticketList")
            if not isinstance(items, list) or not items or any(not isinstance(x, dict) for x in items):
                return False
            expected_pending += len(items)
        else:
            expected_pending += 1
    return len(pending_norm) == expected_pending


def _trip_sig(ticket: dict) -> tuple | None:
    sig = tuple(ticket.get(k) for k in ("date", "train_code", "from_station", "to_station", "passenger_name"))
    return sig if all(sig) else None


def _supplement_historical_orders(
    client,
    user_id: str | None,
    g_orders: list[dict],
    pending_orders: list[dict],
    start: date,
    end: date,
    *,
    known_tickets: list[dict] | None = None,
) -> list[dict]:
    """当行程保护已记录的普通出票（含部分退票/改签同单号）或已兑现未核对候补不在未出行列表（G）中时，按需补查历史列表（H）。"""
    from . import trip_guard

    if not user_id:
        return g_orders
    seen_candidates: list[dict] = []
    if trip_guard._store(user_id).exists():
        try:
            seen_candidates = list(trip_guard.snapshot(user_id).get("seen", {}).values())
        except Exception:
            seen_candidates = []
    if known_tickets is not None:
        base_ordinary = [t for t in known_tickets if not t.get("is_candidate")]
        extra_fulfilled = [
            t for t in known_tickets
            if t.get("is_candidate") and t.get("candidate_outcome") == "fulfilled" and not t.get("resolved_to_ticket")
        ]
    else:
        base_ordinary = _normalize_history(g_orders) + _normalize_pending(pending_orders)
        extra_fulfilled = []
    candidates = [*seen_candidates, *extra_fulfilled]
    if not candidates:
        return g_orders

    found_ticket_keys = {trip_guard.ticket_key(t) for t in base_ordinary}
    found_trip_sigs = {sig for t in base_ordinary if (sig := _trip_sig(t)) is not None}
    cutoff = (datetime.now().date() - timedelta(days=7)).isoformat()
    s_iso, e_iso = start.isoformat(), end.isoformat()
    missing_dates: list[date] = []
    for t in candidates:
        if trip_guard.ended(t):
            continue
        d_str = t.get("date") or ""
        if not (cutoff <= d_str <= e_iso) or d_str < s_iso:
            continue
        need_h = False
        if t.get("is_candidate"):
            if t.get("candidate_outcome") == "fulfilled" and not t.get("resolved_to_ticket"):
                sig = _trip_sig(t)
                if sig is not None and sig not in found_trip_sigs:
                    need_h = True
        elif not t.get("is_pending"):
            oid = t.get("order_no")
            if oid and trip_guard.ticket_key(t) not in found_ticket_keys:
                need_h = True
        if need_h:
            try:
                missing_dates.append(date.fromisoformat(d_str))
            except ValueError:
                continue
    if not missing_dates:
        return g_orders

    h_start, h_end = min(missing_dates), max(missing_dates)
    merged = list(g_orders)
    seen_keys = set(found_ticket_keys)
    cur = h_start
    while cur <= h_end:
        chunk_end = min(cur + timedelta(days=28), h_end)
        for row in _fetch_history_chunk(client, cur, chunk_end, query_where="H"):
            list_key = "tickets" if row.get("tickets") is not None else ("ticketList" if row.get("ticketList") is not None else None)
            raw_items = row.get(list_key) if list_key else None
            if not isinstance(raw_items, list) or not raw_items:
                merged.append(row)
                continue
            kept_items: list[dict] = []
            for raw_t in raw_items:
                if not isinstance(raw_t, dict):
                    kept_items.append(raw_t)
                    continue
                probe_order = {k: v for k, v in row.items() if k not in ("tickets", "ticketList")}
                probe_order["tickets"] = [raw_t]
                norm_list = _normalize_history([probe_order])
                if not norm_list:
                    kept_items.append(raw_t)
                    continue
                tk = trip_guard.ticket_key(norm_list[0])
                if tk in seen_keys:
                    continue
                seen_keys.add(tk)
                kept_items.append(raw_t)
            if kept_items:
                filtered_row = {k: v for k, v in row.items() if k not in ("tickets", "ticketList")}
                filtered_row[list_key] = kept_items
                merged.append(filtered_row)
        cur = chunk_end + timedelta(days=1)
    return merged


def query_history(
    user_id: str, start: date, end: date, *,
    force: bool = False, include_pending: bool = True, merge: bool = False,
) -> dict:
    """按订票日期窗口拉取已完成订单 + 当前未完成订单，结果按乘车日期返回（per-user）。"""
    if end < start:
        raise ValueError("end 不得早于 start")
    # 在缓存锁和登录连接之前取得许可，避免开始查询后与抢票子进程交错。
    with booking_session.order_queries(user_id) as allowed:
        if not allowed:
            return _deferred_history(user_id, start, end)
        state = _state_for(user_id)
        was_deferred = state.refresh_deferred
        succeeded = False
        try:
            result = _query_history(user_id, start, end, force=force or was_deferred,
                                    include_pending=include_pending, merge=merge)
            succeeded = True
            return result
        finally:
            state.refresh_deferred = False
            if was_deferred:
                if succeeded:
                    log.info("[ORDER_REFRESH_RESUMED] user=%s 抢票结束，已恢复订单查询", user_id)
                else:
                    log.warning("[ORDER_REFRESH_RESUMED] user=%s 抢票后补查未完整完成，已恢复常规检查间隔", user_id)


def _save_failed_order_check(user_id, cache, attempts, start, end, query_started, reason):
    cache.update(
        order_checks=_reconcile_submissions(
            cache, attempts, [], [], start, end, query_started,
            datetime.now().isoformat(timespec="seconds"), incomplete_reason=reason,
        ),
        partial=True, guard_complete=False, fresh_tickets=[], warnings=[reason],
    )
    _write_cache(user_id, cache)


def _query_history(
    user_id: str, start: date, end: date, *,
    force: bool = False, include_pending: bool = True, merge: bool = False,
) -> dict:
    state = _state_for(user_id)
    with state.lock:
        cache = _read_cache(user_id)
        if not force and _is_cache_fresh(cache, start, end):
            log.info(
                "orders cache hit user=%s %s ~ %s (fetched_at=%s)",
                user_id, start, end, cache.get("fetched_at"),
            )
            return _history_view(cache, start, end, from_cache=True)

        query_started = datetime.now()
        attempts = grab_history.list_in_range(user_id, start.isoformat(), end.isoformat())

        warnings: list[str] = []
        login_confirmed = True
        try:
            with login_service.authed_session(user_id) as client, order_query_diagnostics.observe(client, user_id) as trace:
                _preflight_orders(client, user_id)
                all_history: list[dict] = []
                cur = start
                while cur <= end:
                    chunk_end = min(cur + timedelta(days=_CHUNK_DAYS - 1), end)
                    log.info("fetching orders user=%s %s ~ %s", user_id, cur, chunk_end)
                    chunk = _fetch_history_chunk(client, cur, chunk_end)
                    all_history.extend(chunk)
                    cur = chunk_end + timedelta(days=1)

                pending_raw = _fetch_pending(client) if include_pending else []
                all_history = _supplement_historical_orders(
                    client, user_id, all_history, pending_raw, start, end,
                )
                history_norm = _normalize_history(all_history)
                pending_norm = _normalize_pending(pending_raw)
                candidate_norm: list[dict] = []
                if include_pending:
                    try:
                        candidate_norm = _normalize_candidate(_fetch_candidate(client, start, end))
                    except (requests.exceptions.RequestException, OSError, login_service.RailwayResponseError,
                            login_service.LoginRequiredError) as exc:
                        # 普通订单已完整查到；候补失败不能挡住这些结果，也不能冒充最新候补。
                        trace.failed(exc)
                        login_confirmed = not trace.login_redirected
                        if not login_confirmed:
                            client.login_verified = False
                        reason = str(exc) if isinstance(exc, login_service.RailwayResponseError) else type(exc).__name__
                        log.warning("候补查询未完成 user=%s：%s；保留旧候补记录", user_id, reason)
                        if isinstance(exc, login_service.LoginRequiredError):
                            warnings.append("普通订单已更新。12306 要求重新登录，请扫码后再核对候补订单。")
                        else:
                            warnings.append("普通订单已更新；候补暂时无法查询，保留上次记录，请到 12306 确认候补状态。")
                        candidate_norm = [t for t in (cache.get("tickets") or []) if t.get("is_candidate")]
                    if not warnings and any(
                        t.get("is_candidate") and t.get("candidate_outcome") == "fulfilled"
                        for t in candidate_norm
                    ):
                        extra_h = _supplement_historical_orders(
                            client, user_id, [], [], start, end,
                            known_tickets=history_norm + pending_norm + candidate_norm,
                        )
                        if extra_h:
                            all_history.extend(extra_h)
                            history_norm.extend(_normalize_history(extra_h))
        except Exception as exc:
            reason = ("12306 登录失效，订单显示上次查询结果。请重新扫码后再核对。"
                      if isinstance(exc, login_service.LoginRequiredError) else
                      "12306 订单查询失败，订单显示上次查询结果。")
            _save_failed_order_check(user_id, cache, attempts, start, end, query_started, reason)
            raise
        fresh = history_norm + pending_norm + candidate_norm
        fetched_at = datetime.now().isoformat(timespec="seconds")
        complete = include_pending and not warnings and _guard_rows_complete(
            all_history, pending_raw, history_norm, pending_norm,
        )
        checks = _reconcile_submissions(
            cache, attempts, history_norm + pending_norm, all_history + pending_raw, start, end, query_started,
            fetched_at, incomplete_reason="" if complete else "订单查询尚未完整完成，等待下次核对。",
        )
        confirmed = [checks[a["id"]] for a in attempts
                     if not a.get("dry_run") and a.get("status") == "success"
                     and a.get("id") in checks
                     and checks[a["id"]].get("checked_at") == fetched_at
                     and not checks[a["id"]].get("refresh_error")
                     and checks[a["id"]]["state"] in ("found", "not_found")]
        s_iso, e_iso = start.isoformat(), end.isoformat()
        if merge:
            old = cache.get("tickets") or []
            candidate_start = max(start, date.today() - timedelta(days=29)).isoformat()
            candidate_end = min(end, date.today() + timedelta(days=29)).isoformat()
            fresh_keys = {
                (t.get("order_no"), t.get("train_code"), t.get("passenger_name"), t.get("date"))
                for t in fresh
            }
            kept_old = [
                t for t in old
                if (t.get("order_no"), t.get("train_code"), t.get("passenger_name"), t.get("date"))
                not in fresh_keys
                # 本次已核对的普通订单，用新结果替换，避免旧有效票被保留。
                and not (not t.get("is_candidate") and any(
                    t.get("order_no") == c["order_no"] and t.get("date") == c["date"]
                    and (not c.get("train_code") or t.get("train_code") == c["train_code"])
                    for c in confirmed))
                # 未完成订单接口已完整返回；旧的普通待支付订单不再出现就不能继续当作待支付。
                and not (include_pending and t.get("is_pending") and not t.get("is_candidate"))
                and not (include_pending and not warnings and t.get("is_candidate")
                         and candidate_start <= (t.get("date") or "") <= candidate_end)
            ]
            candidates = kept_old + fresh
        else:
            candidates = fresh
        seen = set()
        merged: list[dict] = []
        for t in candidates:
            key = (t.get("order_no"), t.get("train_code"), t.get("passenger_name"), t.get("date"))
            if key in seen:
                continue
            seen.add(key)
            merged.append(t)
        merged.sort(key=lambda x: (x["date"], x.get("departure_time") or ""))
        if merge:
            cached_range = cache.get("range") or [None, None]
            new_start = min(s_iso, cached_range[0]) if cached_range[0] else s_iso
            new_end = max(e_iso, cached_range[1]) if cached_range[1] else e_iso
        else:
            new_start, new_end = s_iso, e_iso
        notices = dict(cache.get("candidate_notifications") or {})
        if include_pending and not warnings:
            _enqueue_candidate_changes(user_id, notices, cache.get("tickets") or [], merged)
        saved = {
            "fresh_tickets": fresh,
            "guard_complete": complete,
            "order_checks": checks,
            "fetched_at": fetched_at,
            "range": [new_start, new_end],
            "tickets": merged,
            "partial": bool(warnings),
            "warnings": warnings,
            "candidate_notifications": notices,
            "last_complete_fetched_at": (cache.get("last_complete_fetched_at") or
                                         (cache.get("fetched_at") if not cache.get("partial") else None)) if warnings else fetched_at,
        }
        _write_cache(user_id, saved)
        if login_confirmed:
            login_service.mark_business_ok(user_id)
        if include_pending:
            from . import trip_guard

            try:
                deadlines = {}
                for row in pending_raw:
                    order_no = _ordinary_order_id(row)
                    deadline = trip_guard.payment_deadline(row)
                    if order_no and deadline:
                        deadlines[order_no] = deadline
                if complete or deadlines:
                    trip_guard.review_test_payments(
                        user_id, fresh, checked_at=fetched_at, query_started=query_started, start=start, end=end,
                        complete=complete, ordinary_ids={_ordinary_order_id(row) for row in all_history + pending_raw},
                        deadlines=deadlines,
                    )
            except (KeyError, TypeError, ValueError, OSError):
                log.warning("测试单到期复查无法保存，保留旧保护 user=%s", user_id, exc_info=True)
        return _history_view(saved, start, end, from_cache=False)


def query_guard_orders(client, start: date, end: date, user_id: str | None = None) -> dict:
    """提交前复用当前连接只读核对，不与后台争用订单缓存或倒过来获取锁。"""
    if user_id is not None and not hasattr(client, "recovered_login"):
        client.recovered_login = False
    with order_query_diagnostics.observe(client, user_id):
        rows = []
        cur = start
        while cur <= end:
            chunk_end = min(end, cur + timedelta(days=_CHUNK_DAYS - 1))
            rows.extend(_fetch_history_chunk(client, cur, chunk_end))
            cur = chunk_end + timedelta(days=1)
        pending = _fetch_pending(client)
        history_norm, pending_norm = _normalize_history(rows), _normalize_pending(pending)
        tickets = history_norm + pending_norm + _normalize_candidate(_fetch_candidate(client, start, end))
    return {"tickets": tickets, "fresh_tickets": tickets, "from_cache": False, "partial": False,
            "guard_complete": _guard_rows_complete(rows, pending, history_norm, pending_norm),
            "warnings": [], "fetched_at": datetime.now().isoformat(timespec="seconds")}


def supplement_guard_result(client, user_id: str, result: dict, start: date, end: date) -> dict:
    """若提交前核对发现行程保护中的已出票记录或已兑现候补不在未出行结果中，补查一次历史订单（H）以识别退票、改签或完结行程。"""
    if not result.get("guard_complete") or result.get("from_cache") or result.get("partial"):
        return result
    tickets = list(result.get("tickets") or [])
    if user_id is not None and not hasattr(client, "recovered_login"):
        client.recovered_login = False
    with order_query_diagnostics.observe(client, user_id):
        new_raw = _supplement_historical_orders(
            client, user_id, [], [], start, end, known_tickets=tickets,
        )
    if not new_raw:
        return result
    extra_norm = _normalize_history(new_raw)
    if not _guard_rows_complete(new_raw, [], extra_norm, []):
        return {**result, "guard_complete": False}
    combined = tickets + extra_norm
    return {**result, "tickets": combined, "fresh_tickets": combined}


def candidate_block_reason(user_id: str, route: dict, target: str) -> str | None:
    """手动和自动候补使用与普通抢票相同的行程保护。"""
    from . import trip_guard
    result = trip_guard.check_route(user_id, route, target)
    return result["reason"] if result["state"] != "allow" else None


def _is_network_exc(exc: BaseException) -> bool:
    return isinstance(exc, (requests.exceptions.RequestException, OSError))


def _record_network_ok(user_id: str) -> None:
    state = _state_for(user_id)
    with state.network_lock:
        state.network_state["fail_streak"] = 0
        state.network_state["notified"] = False
        state.network_state["last_reason"] = ""
        state.network_state["first_fail_at"] = None


def _record_network_fail(user_id: str, reason: str) -> None:
    state = _state_for(user_id)
    now = datetime.now()
    with state.network_lock:
        if state.network_state["fail_streak"] == 0:
            state.network_state["first_fail_at"] = now
        state.network_state["fail_streak"] += 1
        state.network_state["last_reason"] = str(reason or "").strip()
        streak = state.network_state["fail_streak"]
        first_fail_at = state.network_state.get("first_fail_at")
        already = state.network_state["notified"]
        should_notify = streak >= _NETWORK_FAIL_THRESHOLD and not already
    log.warning("auto_refresh 网络异常 user=%s streak=%d: %s", user_id, streak, reason)
    if not should_notify:
        return
    accepted_or_skipped = False
    try:
        from . import notifier
        duration_text = ""
        if first_fail_at is not None:
            try:
                elapsed_secs = (now - first_fail_at).total_seconds()
            except TypeError:
                elapsed_secs = 0
            if elapsed_secs >= 60:
                duration_text = f"（已持续约 {max(1, round(elapsed_secs / 60))} 分钟）"
        sent = notifier.push(
            user_id, "network",
            "⚠️ 12306 网络或接口持续异常",
            (
                f"订单查询已连续 {streak} 次未能完整完成{duration_text}。\n"
                f"最近一次原因：{reason}\n"
                f"可能是 12306 暂时不可达、容器网络故障或 DNS 异常；"
                f"如长时间不恢复请检查容器状态。"
            ),
        )
        accepted_or_skipped = (
            notifier.was_accepted(sent)
            or notifier.skip_reason(user_id, "network") is not None
        )
    except Exception:
        log.warning("network 通知推送失败 user=%s", user_id, exc_info=True)
    if accepted_or_skipped:
        with state.network_lock:
            if state.network_state["fail_streak"] >= _NETWORK_FAIL_THRESHOLD:
                state.network_state["notified"] = True


def order_refresh_issue(user_id: str) -> str | None:
    """只读检查该账号后台订单核对是否已持续异常，不新建状态、不联网。"""
    with _user_states_lock:
        state = _user_states.get(user_id)
    if state is None:
        return None
    with state.network_lock:
        streak = int(state.network_state.get("fail_streak") or 0)
        reason = str(state.network_state.get("last_reason") or "").strip() or "未知原因"
    if streak < _NETWORK_FAIL_THRESHOLD:
        return None
    return f"后台订单核对已连续失败 {streak} 次（最近原因：{reason}），开抢前行程核对可能会暂停本次抢票"


def _tool_candidate_order_ids(user_id: str, tickets: list[dict] | None = None) -> set[str]:
    from . import trip_guard
    ids = candidate_history.submitted_order_ids(user_id)
    ids.update(trip_guard.submission_candidate_ids(user_id, tickets))
    return ids


def _candidate_change_notices(before: list[dict], after: list[dict], submitted: set[str]) -> dict:
    """完整查询证实的变化，随订单一起保存，网页刷新也不能丢掉。"""
    notices = {}

    def stage_of(ticket: dict) -> Optional[str]:
        stage = ticket.get("candidate_stage")
        if stage:
            return stage
        status = ticket.get("status") or ""
        if status in ("候补·已兑现", "候补·已过期", "候补·已撤销"):
            return "processed"
        if "排队中" in status or "待兑现" in status or "待支付" in status:
            return "waiting"
        return None

    processed_before = {
        t.get("order_no") for t in before
        if t.get("is_candidate") and t.get("order_no") in submitted and stage_of(t) == "processed"
    }
    processed: dict[str, list[dict]] = {}
    for ticket in after:
        oid = ticket.get("order_no")
        if oid in submitted and oid not in processed_before and ticket.get("is_candidate"):
            processed.setdefault(oid, []).append(ticket)

    for oid, rows in processed.items():
        if any(stage_of(t) != "processed" for t in rows):
            continue
        fulfilled = [t for t in rows if t.get("candidate_outcome") == "fulfilled" or
                     (t.get("candidate_outcome") is None and t.get("status") == "候补·已兑现")]
        event = "candidate_success" if fulfilled else "candidate_ended"
        title = "✅ 候补已兑现" if fulfilled else "⚠️ 候补已结束，请核实"
        states = "、".join(dict.fromkeys(t.get("status") or "状态不明" for t in rows))
        trains = "、".join(dict.fromkeys(t.get("train_code") or "?" for t in rows))
        body = (
            f"候补订单号：{oid}\n"
            f"车次：{trains}\n"
            f"乘车日期：{rows[0].get('date') or '?'}\n"
            f"12306 状态：{states}\n"
            "请到 12306 核对最终车票及订单状态。"
        )
        notices[f"{oid}:{event}"] = {"submitted_order_no": oid, "event": event, "title": title,
                                     "body": body, "accepted": False}
    return notices


def _enqueue_candidate_changes(user_id: str, notices: dict, before: list[dict], after: list[dict]) -> bool:
    from . import notifier
    if not after:
        return False
    submitted = _tool_candidate_order_ids(user_id, after)
    changed = False
    for key, notice in _candidate_change_notices(before, after, submitted).items():
        if key in notices:
            continue
        # 在发现变化时记录是否关闭通知，不能等到以后开启了才补发。
        try:
            reason = notifier.skip_reason(user_id, notice["event"])
        except Exception:
            # 通知设置读取异常不能丢掉已查到的订单，保存提醒后再核对设置。
            log.warning("通知设置暂时无法核对，保存候补变化待重试 user=%s", user_id, exc_info=True)
            reason = None
        if reason:
            notice["skipped_reason"] = reason
        notices[key] = notice
        changed = True
    return changed


def _process_candidate_changes(user_id: str, before: list[dict], after: list[dict]) -> None:
    """发送尚未确认接收的提醒；使用独立发送锁防并发重发，同时不长时间占用订单缓存读写锁。"""
    from . import notifier
    state = _state_for(user_id)
    with state.notice_send_lock:
        with state.lock:
            cache = _read_cache(user_id)
            notices = dict(cache.get("candidate_notifications") or {})
            changed = _enqueue_candidate_changes(user_id, notices, before, after)
            if changed:
                cache["candidate_notifications"] = notices
                _write_cache(user_id, cache)
            pending = {key: dict(n) for key, n in notices.items()
                       if not n.get("accepted") and not n.get("skipped_reason")}
            if not pending:
                return
            submitted = _tool_candidate_order_ids(user_id, after)

        updates: dict[str, dict] = {}
        for key, notice in pending.items():
            try:
                oid, _, event = key.rpartition(":")
                confirmed = oid and (oid == notice.get("submitted_order_no") or oid in submitted)
                if not confirmed or event != notice["event"]:
                    reason = "unverified_order_source"
                else:
                    reason = notifier.skip_reason(user_id, notice["event"])
                if reason:
                    updates[key] = {"skipped_reason": reason}
                    continue
                sent = notifier.push(user_id, notice["event"], notice["title"], notice["body"])
                if notifier.was_accepted(sent):
                    updates[key] = {"accepted": True}
                elif isinstance(sent, dict) and (sent.get("allowed") is False or sent.get("subscribed") is False):
                    updates[key] = {"skipped_reason": "not_allowed" if sent.get("allowed") is False else "not_subscribed"}
                elif isinstance(sent, dict) and sent.get("subscribed") is True and sent.get("results") == {}:
                    updates[key] = {"skipped_reason": "not_configured"}
            except Exception:
                log.warning("候补变化通知尚未发送成功 user=%s，保留待重试", user_id, exc_info=True)

        if updates:
            with state.lock:
                cache = _read_cache(user_id)
                notices = dict(cache.get("candidate_notifications") or {})
                dirty = False
                for key, patch_fields in updates.items():
                    if key in notices:
                        notices[key].update(patch_fields)
                        dirty = True
                if dirty:
                    cache["candidate_notifications"] = notices
                    _write_cache(user_id, cache)


def _process_pending_orders(user_id: str, tickets: list[dict], *, candidates_complete: bool = True) -> None:
    """只给本账号由工具提交、且 12306 当前仍待支付的订单发提醒。"""
    from . import payment_reminder
    from . import notifier
    from . import trip_guard

    state = _state_for(user_id)
    reminders = payment_reminder.list_items(user_id)
    known = {(r.get("source") == "candidate", r.get("order_id")) for r in reminders}
    grab_ids = grab_history.submitted_order_ids(user_id)
    # 旧版只有抢票成功的回调会登记 grab；order_refresh 和 candidate 都可能来自手动订单。
    grab_ids.update(r["order_id"] for r in reminders if r.get("source") == "grab" and r.get("order_id"))
    grab_ids.update(trip_guard.submission_order_ids_for_pending(user_id, tickets))
    candidate_ids = _tool_candidate_order_ids(user_id, tickets) if candidates_complete else set()
    pending_grabs: set[str] = set()
    pending_candidates: set[str] = set()

    grouped: dict[tuple[bool, str], list[dict]] = {}
    for t in tickets:
        oid = t.get("order_no")
        if not oid or not t.get("is_pending"):
            continue
        is_candidate = bool(t.get("is_candidate"))
        if is_candidate:
            if oid not in candidate_ids or t.get("requires_payment") is not True:
                continue
            pending_candidates.add(oid)
        else:
            if oid not in grab_ids:
                continue
            pending_grabs.add(oid)
        grouped.setdefault((is_candidate, oid), []).append(t)

    for (is_candidate, oid), rows in grouped.items():
        t = rows[0]
        passengers = "、".join(dict.fromkeys(r.get("passenger_name") for r in rows if r.get("passenger_name")))
        seats = "、".join(dict.fromkeys((r.get("seat_label") or r.get("seat_name")) for r in rows if (r.get("seat_label") or r.get("seat_name"))))
        key = (is_candidate, oid)
        with state.candidate_seen_lock:
            if key in known or key in state.candidate_seen:
                continue
            state.candidate_seen.add(key)
        label = "候补待支付" if is_candidate else "待支付订单"
        title = f"{label} · {t.get('train_code') or '?'} {t.get('date') or ''}"
        body = (
            f"订单号：{oid}\n"
            f"路线：{t.get('from_station') or '?'}→{t.get('to_station') or '?'}\n"
            f"车次：{t.get('train_code') or '?'} "
            f"{t.get('departure_time') or ''}\n"
            f"乘车人：{passengers or '-'}\n"
            f"状态：{t.get('status') or '待支付'}\n"
            "请立即到 12306 完成支付，截止时间以订单页面显示为准。"
        )
        sent = {}
        try:
            sent = notifier.push(user_id, "payment_pending", title, body)
        except Exception:
            log.warning("payment_pending 推送失败 user=%s oid=%s", user_id, oid, exc_info=True)
        try:
            payment_reminder.add(
                user_id=user_id,
                order_id=oid,
                source="candidate" if is_candidate else "grab",
                route_name=None,
                train_no=t.get("train_code"),
                from_station=t.get("from_station"),
                to_station=t.get("to_station"),
                target_date=t.get("date"),
                departure_time=t.get("departure_time"),
                seat_label=seats or None,
                passenger=passengers or None,
                initial_notified=notifier.was_accepted(sent),
            )
        except Exception:
            log.warning("payment_reminder.add 失败 user=%s oid=%s", user_id, oid, exc_info=True)
            if not notifier.was_accepted(sent):
                with state.candidate_seen_lock:
                    state.candidate_seen.discard(key)
    if candidates_complete:
        state.cold_start_done = True

    try:
        payment_reminder.tick(user_id, pending_grabs,
                              pending_candidate_ids=pending_candidates if candidates_complete else None)
    except Exception:
        log.warning("payment_reminder.tick 失败 user=%s", user_id, exc_info=True)


def auto_refresh_one(user_id: str) -> str:
    """查单与已核实提醒的发送分开；掉线或查询失败也继续重试已有提醒。"""
    try:
        return _refresh_orders_one(user_id)
    finally:
        _send_saved_candidate_notices(user_id)


def night_order_keepalive_one(user_id: str) -> str:
    """凌晨空闲期用最轻量的未完成订单只读查询自然保活；不改订单缓存、不计夜间抖动告警。"""
    try:
        return _night_order_keepalive_one(user_id)
    finally:
        _send_saved_candidate_notices(user_id)


def _night_order_keepalive_one(user_id: str) -> str:
    if not login_service.session_cookies_path(user_id).exists():
        log.info("夜间轻量查单保活 user=%s：尚未扫码，跳过", user_id)
        return "no_cookies"
    with booking_session.order_queries(user_id) as allowed:
        if not allowed:
            return "deferred"
        try:
            with login_service.authed_session(user_id) as client, order_query_diagnostics.observe(client, user_id):
                _preflight_orders(client, user_id)
                r = order_query_diagnostics.post(
                    client,
                    f"{_BASE_URL}/otn/queryOrder/queryMyOrderNoComplete",
                    data={"_json_att": ""},
                    headers={"Referer": f"{_BASE_URL}/otn/queryOrder/init"},
                    timeout=client.cfg.request_timeout_seconds,
                )
                _order_data(r, allow_empty=True)
                client.login_verified = True
        except login_service.LoginRequiredError:
            _record_network_ok(user_id)
            log.warning("夜间轻量查单保活 user=%s：12306 确认未登录，现有凭证未能恢复，需要重新扫码", user_id)
            return "login_required"
        except (requests.exceptions.RequestException, OSError, login_service.RailwayResponseError) as exc:
            reason = str(exc) if isinstance(exc, login_service.RailwayResponseError) else type(exc).__name__
            # 凌晨 01:00～05:15 12306 可能短暂抖动或维护，不计入连续网络异常告警，保留原登录信息等短间隔复查。
            log.warning("夜间轻量查单保活 user=%s：暂未确认完成（%s），不计入网络告警，保留原登录信息等待复查",
                        user_id, reason)
            return "unavailable"
        except Exception:
            log.exception("夜间轻量查单保活 user=%s：程序处理异常，未判定掉线", user_id)
            return "error"
    login_service.mark_business_ok(user_id)
    _record_network_ok(user_id)
    log.info("夜间轻量查单保活 user=%s：未完成订单只读保活通过，订单缓存未改动", user_id)
    return "ok"


def keepalive_only_one(user_id: str, *, refresh_passport: bool = False,
                       now: datetime | None = None) -> str:
    """夜间空闲时轮换两项登录检查，真实订单另行核实；可选按 30 分钟节流低频续活统一登录凭证。"""
    try:
        return _keepalive_only_one(user_id, refresh_passport=refresh_passport, now=now)
    finally:
        _send_saved_candidate_notices(user_id)


def _keepalive_only_one(user_id: str, *, refresh_passport: bool = False,
                        now: datetime | None = None) -> str:
    if not login_service.session_cookies_path(user_id).exists():
        log.info("夜间轻量保活 user=%s：尚未扫码，跳过", user_id)
        return "no_cookies"
    passport_status: str | None = None
    passport_detail: str | None = None
    with booking_session.order_queries(user_id) as allowed:
        if not allowed:
            return "deferred"
        state = _state_for(user_id)
        with state.lock:
            account_check = state.next_night_account_check
            state.next_night_account_check = not account_check
        action = "当前账号" if account_check else "购票登录"
        before_passport = login_service._state_for(user_id).get("last_passport_refresh_at")
        ok, reason = login_service.check_session_live(user_id, account_status=account_check)
        if ok and refresh_passport:
            after_passport = login_service._state_for(user_id).get("last_passport_refresh_at")
            if after_passport and after_passport != before_passport:
                passport_status = "recent"
            else:
                passport_status, passport_detail = login_service.refresh_passport_session(
                    user_id, now=now or datetime.now(),
                )
    if ok:
        _record_network_ok(user_id)
        if passport_status == "refreshed":
            log.info("夜间轻量保活 user=%s：%s检查通过，已顺带完成统一登录低频续活，订单未查询", user_id, action)
        elif passport_status in ("rejected", "unverified", "error"):
            log.warning("夜间轻量保活 user=%s：%s检查通过，但统一登录低频续活未成功（%s: %s），当晚已退避停手，订单未查询",
                        user_id, action, passport_status, passport_detail or "-")
        else:
            log.info("夜间轻量保活 user=%s：%s检查通过，订单未查询", user_id, action)
        return "ok"
    if reason == "logged_out":
        _record_network_ok(user_id)
        log.warning("夜间轻量保活 user=%s：%s检查确认未登录，已保存的凭证未能恢复，需要重新扫码", user_id, action)
        return "login_required"
    if reason == "no_cookies":
        return "no_cookies"
    if reason in ("network", "verification"):
        # 凌晨 01:00～05:15 12306 可能短暂维护，不计入连续网络异常告警，保留原登录信息等下次复查。
        log.warning("夜间轻量保活 user=%s：%s检查暂未确认在线（%s），保留原登录信息等待复查", user_id, action, reason)
        return "unavailable"
    return "error"


def _send_saved_candidate_notices(user_id: str) -> None:
    try:
        _process_candidate_changes(user_id, [], [])
    except Exception:
        log.warning("已核实的候补提醒发送失败，保留待重试 user=%s", user_id, exc_info=True)


def _refresh_orders_one(user_id: str) -> str:
    """返回实际查询结果，而非把函数正常结束当成保活成功。"""
    today = date.today()
    if not login_service.session_cookies_path(user_id).exists():
        start, end = today - timedelta(days=180), today + timedelta(days=30)
        with _state_for(user_id).lock:
            cache = _read_cache(user_id)
            attempts = grab_history.list_in_range(user_id, start.isoformat(), end.isoformat())
            if cache or any(a.get("status") == "success" for a in attempts):
                _save_failed_order_check(
                    user_id, cache, attempts, start, end, datetime.now(),
                    "12306 尚未登录，需扫码后核对订单。",
                )
        log.info("保活 user=%s：尚未扫码，跳过", user_id)
        from . import trip_guard
        trip_guard.refresh_plans(user_id, None)
        return "no_cookies"
    try:
        result = query_history(
            user_id, today - timedelta(days=180), today + timedelta(days=30),
            force=True, merge=True,
        )
    except login_service.LoginRequiredError:
        _record_network_ok(user_id)
        log.warning("保活 user=%s：12306 确认未登录，现有凭证未能恢复，需要重新扫码", user_id)
        from . import trip_guard
        trip_guard.refresh_plans(user_id, None)
        return "login_required"
    except (requests.exceptions.RequestException, OSError, login_service.RailwayResponseError) as exc:
        reason = str(exc) if isinstance(exc, login_service.RailwayResponseError) else type(exc).__name__
        _record_network_fail(user_id, reason)
        log.warning("保活 user=%s：网络或接口异常（%s），未确认成功，也未判定掉线", user_id, reason)
        from . import trip_guard
        trip_guard.refresh_plans(user_id, None)
        return "unavailable"
    except Exception:
        log.exception("保活 user=%s：程序处理异常，未判定掉线", user_id)
        from . import trip_guard
        trip_guard.refresh_plans(user_id, None)
        return "error"

    from . import trip_guard
    if result.get("refresh_deferred"):
        return "deferred"
    if result.get("partial"):
        if login_service.business_failed_state(user_id):
            _record_network_ok(user_id)
        else:
            _record_network_fail(user_id, "候补查询未完成，普通订单已更新")
        _process_pending_orders(user_id, result.get("tickets") or [], candidates_complete=False)
        trip_guard.refresh_plans(user_id, result)
        log.warning("保活 user=%s：普通订单付款提醒已处理，候补状态和提醒保留待核实", user_id)
        return "partial"
    _record_network_ok(user_id)
    tickets = result.get("tickets") or []
    log.info("保活 user=%s：成功，登录有效且订单查询完整完成，记录数=%d，时间=%s",
             user_id, len(tickets), result.get("fetched_at"))
    try:
        _process_pending_orders(user_id, tickets)
    except Exception:
        log.warning("auto_refresh 后处理失败 user=%s", user_id, exc_info=True)
    trip_guard.refresh_plans(user_id, result)
    return "ok"


NIGHT_PAUSE_START_HOUR = 1
NIGHT_PAUSE_START_MINUTE = 0
NIGHT_PAUSE_END_HOUR = 5
NIGHT_PAUSE_END_MINUTE = 15


def _should_pause_night_refresh(uid: str, now: datetime) -> bool:
    """凌晨 01:00～05:15 维护窗口内，无待支付单且无运行/临近抢票任务时暂停常规查单。"""
    now_hm = (now.hour, now.minute)
    if not ((NIGHT_PAUSE_START_HOUR, NIGHT_PAUSE_START_MINUTE) <= now_hm < (NIGHT_PAUSE_END_HOUR, NIGHT_PAUSE_END_MINUTE)):
        return False
    from . import grab_runner, trip_guard

    try:
        if _cache_path(uid).exists():
            cached = _read_cache(uid).get("tickets") or []
            if any(t.get("is_pending") and (not t.get("is_candidate") or t.get("requires_payment")) for t in cached):
                return False
    except Exception:
        return False
    try:
        if trip_guard._store(uid).exists():
            guard_state = trip_guard.snapshot(uid)
            if guard_state.get("pending_submission") or guard_state.get("test_payment_orders"):
                return False
    except Exception:
        return False
    if grab_runner.has_active_or_imminent_route(uid, now):
        return False
    return True


def auto_refresh_due() -> dict[str, int]:
    """待支付订单每分钟核对，其余账号按各自的随机间隔检查。"""
    return auto_refresh_all(due_only=True)


def auto_refresh_all(*, pending_only: bool = False, due_only: bool = False) -> dict[str, int]:
    """实际业务结果单独汇总；调度器的 executed successfully 仅代表函数结束。"""
    from . import whitelist_store
    from . import payment_reminder, trip_guard
    counts = dict.fromkeys(("ok", "login_only", "partial", "login_required", "unavailable", "no_cookies", "error", "deferred"), 0)
    for uid in whitelist_store.all_user_ids():
        state = _state_for(uid)
        now = datetime.now()
        if due_only and login_service.is_confirmed_logged_out(uid):
            _send_saved_candidate_notices(uid)
            if 8 <= now.hour < 22 and now >= state.next_background_refresh_at:
                st = login_service.business_failed_state(uid)
                if st and not st["notified"]:
                    if not login_service.flush_pending_logout_notice(uid, now=now):
                        state.next_background_refresh_at = now.replace(second=0, microsecond=0) + timedelta(
                            minutes=random.randint(6, 9)
                        )
            continue
        urgent = False
        due = False
        if due_only or pending_only:
            urgent = (getattr(state, "refresh_deferred", False) or now < state.payment_watch_until
                      or bool(payment_reminder.list_items(uid)))
            waiting = (now < state.next_background_refresh_at if due_only
                       else state.cold_start_done)
            if waiting and not urgent:
                due = due_only and trip_guard.test_payment_recheck_due(uid, now, state.last_background_query_started_at)
                if not due:
                    _send_saved_candidate_notices(uid)
                    continue
        night_keepalive_only = (
            due_only and not urgent and not due and _should_pause_night_refresh(uid, now)
        )
        try:
            outcome = (
                night_order_keepalive_one(uid)
                if night_keepalive_only
                else auto_refresh_one(uid)
            )
        except Exception:
            log.exception("保活 user=%s：未处理异常", uid)
            outcome = "error"
        counts["login_only" if night_keepalive_only and outcome == "ok" else outcome] += 1
        if due_only and outcome != "deferred":
            if not night_keepalive_only:
                state.last_background_query_started_at = now
            if night_keepalive_only:
                interval_minutes = random.randint(5, 7) if outcome == "unavailable" else random.randint(12, 15)
            else:
                # 调度器每分钟唤醒；对齐分钟后，白天相邻普通检查间隔为 6～9 分钟。
                interval_minutes = random.randint(6, 9)
            state.next_background_refresh_at = now.replace(second=0, microsecond=0) + timedelta(
                minutes=interval_minutes)
            log.info("后台检查 user=%s：%s下次普通检查=%s，待支付订单仍每分钟核对",
                     uid,
                     "夜间轻量查单保活，" if night_keepalive_only else "",
                     state.next_background_refresh_at.isoformat(timespec="seconds"))
    log.info("保活汇总：全部查询成功=%d，仅核对登录=%d，普通订单已更新但候补待核实=%d，需要扫码=%d，网络或接口异常=%d，尚未扫码=%d，程序异常=%d，抢票期间暂缓=%d",
             counts["ok"], counts["login_only"], counts["partial"], counts["login_required"], counts["unavailable"],
             counts["no_cookies"], counts["error"], counts["deferred"])
    return counts
