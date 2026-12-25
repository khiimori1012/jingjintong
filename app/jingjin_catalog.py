"""每日从 12306 京津双向查询中更新可选站点与车次快照。"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

from . import config as cfg
from . import sale_time
from .store import JSONStore

log = logging.getLogger("train.jingjin_catalog")

_BASE_URL = "https://kyfw.12306.cn"
_CITY_CODES = (("BJP", "TJP"), ("TJP", "BJP"))
_TZ = ZoneInfo("Asia/Shanghai")
_store = JSONStore(cfg.JINGJIN_CATALOG_FILE, default={})


def sample_dates(today: date | None = None) -> list[str]:
    """取明天、最近的周三和周六，兼顾工作日与周末。"""
    start = (today or datetime.now(_TZ).date()) + timedelta(days=1)
    dates = {start}
    for weekday in (2, 5):
        dates.add(start + timedelta(days=(weekday - start.weekday()) % 7))
    return [day.isoformat() for day in sorted(dates)]


def _query(session: requests.Session, train_date: str, from_code: str, to_code: str) -> list[dict]:
    params = {
        "leftTicketDTO.train_date": train_date,
        "leftTicketDTO.from_station": from_code,
        "leftTicketDTO.to_station": to_code,
        "purpose_codes": "ADULT",
    }
    last_error = ""
    for endpoint in ("queryG", "query"):
        try:
            response = session.get(f"{_BASE_URL}/otn/leftTicket/{endpoint}", params=params, timeout=12)
            response.raise_for_status()
            payload = response.json()
            if payload.get("status") is not True:
                last_error = str(payload.get("messages") or payload.get("message") or "返回失败")
                continue
            data = payload.get("data")
            if not isinstance(data, dict) or not isinstance(data.get("result"), list) or not isinstance(data.get("map"), dict):
                raise ValueError("车次数据格式不符")
            station_map = data["map"]
            trains: list[dict] = []
            for raw in data["result"]:
                if not isinstance(raw, str):
                    raise ValueError("车次记录格式不符")
                parts = raw.split("|")
                if len(parts) < 11:
                    raise ValueError("车次记录字段不足")
                train_no = parts[3].upper()
                if not train_no.startswith(cfg.EMU_TRAIN_PREFIXES):
                    continue
                origin = station_map.get(parts[6])
                destination = station_map.get(parts[7])
                if not origin or not destination or not parts[8] or not parts[9]:
                    raise ValueError(f"车次 {train_no} 缺少站点或时间")
                trains.append({
                    "train_no": train_no,
                    "from_station": origin,
                    "to_station": destination,
                    "from_time": parts[8],
                    "to_time": parts[9],
                })
            if not trains:
                raise ValueError("城际、高铁和动车车次为空")
            return trains
        except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
            last_error = str(exc)
    raise RuntimeError(f"{train_date} {from_code}→{to_code} 查询失败：{last_error}")


def refresh(session: requests.Session | None = None, today: date | None = None) -> dict:
    """全部查询成功才保存；失败时沿用上次成功的数据。"""
    own_session = session is None
    session = session or requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
        "Referer": f"{_BASE_URL}/otn/leftTicket/init?linktypeid=dc",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    })
    try:
        # 初始化 12306 的匿名查询会话；不读取用户登录凭据。
        response = session.get(f"{_BASE_URL}/otn/leftTicket/init", timeout=12)
        response.raise_for_status()
        dates = sample_dates(today)
        trains_by_date: dict[str, dict[str, list[dict]]] = {}
        beijing = set(sale_time.BEIJING_STATIONS)
        tianjin = set(sale_time.TIANJIN_STATIONS)
        previous = _store.read()
        beijing.update(previous.get("beijing", []))
        tianjin.update(previous.get("tianjin", []))
        for day in dates:
            directions: dict[str, list[dict]] = {}
            for from_code, to_code in _CITY_CODES:
                rows = _query(session, day, from_code, to_code)
                directions[f"{from_code}-{to_code}"] = rows
                for row in rows:
                    if from_code == "BJP":
                        beijing.add(row["from_station"])
                        tianjin.add(row["to_station"])
                    else:
                        tianjin.add(row["from_station"])
                        beijing.add(row["to_station"])
            trains_by_date[day] = directions
        result = {
            "updated_at": datetime.now(_TZ).isoformat(timespec="seconds"),
            "dates": dates,
            "beijing": sorted(beijing),
            "tianjin": sorted(tianjin),
            "trains_by_date": trains_by_date,
        }
        _store.write(result)
        log.info("京津站点和车次刷新完成：%s，车次记录 %d 条", dates,
                 sum(len(rows) for directions in trains_by_date.values() for rows in directions.values()))
        return result
    finally:
        if own_session:
            session.close()


def snapshot() -> dict:
    return _store.read()


def needs_refresh(today: date | None = None) -> bool:
    data = snapshot()
    updated = data.get("updated_at")
    return (not isinstance(updated, str)
            or not updated.startswith((today or datetime.now(_TZ).date()).isoformat())
            or not data.get("trains_by_date"))


def station_lists() -> tuple[list[str], list[str]]:
    data = snapshot()
    beijing = list(dict.fromkeys([*sale_time.BEIJING_STATIONS, *data.get("beijing", [])]))
    tianjin = list(dict.fromkeys([*sale_time.TIANJIN_STATIONS, *data.get("tianjin", [])]))
    return beijing, tianjin
