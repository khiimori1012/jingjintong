"""从 12306 官方预售期页面读取当天最远可购买日期。"""
from __future__ import annotations

import html
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

from . import config as cfg
from .store import JSONStore

SOURCE_URL = "https://mobile.12306.cn/weixin/wxcore/ysqcx?type=null"
DEFAULT_ADVANCE_DAYS = 14
_TZ = ZoneInfo("Asia/Shanghai")
_store = JSONStore(cfg.PRESALE_FILE, default={})
_PAGE_DATE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")
_SALE_END = re.compile(r"售至\s*(\d{1,2})月(\d{1,2})日")


def snapshot() -> dict:
    data = _store.read()
    return data if isinstance(data, dict) else {}


def advance_days() -> int:
    value = snapshot().get("advance_days")
    return value if isinstance(value, int) and 1 <= value <= 60 else DEFAULT_ADVANCE_DAYS


def latest_sale_date(today: date | None = None) -> date:
    return (today or datetime.now(_TZ).date()) + timedelta(days=advance_days())


def needs_refresh(today: date | None = None) -> bool:
    current = (today or datetime.now(_TZ).date()).isoformat()
    return snapshot().get("checked_date") != current


def refresh(session: requests.Session | None = None, today: date | None = None) -> dict:
    """页面日期与今天一致且结果合理时才保存；异常时保留旧值。"""
    current = today or datetime.now(_TZ).date()
    own_session = session is None
    s = session or requests.Session()
    try:
        try:
            response = s.get(SOURCE_URL, timeout=10)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise RuntimeError(f"12306 预售期查询失败：{exc}") from exc
        plain = html.unescape(re.sub(r"<[^>]+>", " ", response.text))
        page_match = _PAGE_DATE.search(plain)
        end_matches = _SALE_END.findall(plain)
        if not page_match or not end_matches or len(set(end_matches)) != 1:
            raise RuntimeError("12306 预售期页面格式变化，未更新")
        try:
            page_date = date(*(int(x) for x in page_match.groups()))
            month, day = (int(x) for x in end_matches[0])
            end_date = date(page_date.year, month, day)
            if end_date < page_date:
                end_date = date(page_date.year + 1, month, day)
        except ValueError as exc:
            raise RuntimeError("12306 预售期日期无效，未更新") from exc
        count = (end_date - page_date).days
        if page_date != current or not 1 <= count <= 60:
            raise RuntimeError("12306 预售期页面日期不符或跨度异常，未更新")
        previous = advance_days()
        result = {
            "checked_date": current.isoformat(),
            "latest_date": end_date.isoformat(),
            "advance_days": count,
            "source_url": SOURCE_URL,
        }
        _store.write(result)
        return {**result, "previous_days": previous, "changed": count != previous}
    finally:
        if own_session:
            s.close()
