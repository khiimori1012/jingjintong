"""节假日预览 + 日历手动覆盖 + 起售时间表 + 站点列表（per-user 部分 + 系统级部分）。"""
from __future__ import annotations

import re
from datetime import date as _date, timedelta as _td

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .. import annual_calendar
from .. import calendar_overrides as cal_ov
from .. import holiday
from .. import jingjin_catalog
from .. import presale
from .. import routes_store as rs
from .. import sale_time as st
from ..auth import get_current_user, require_owner

router = APIRouter()


class CalendarOverrideIn(BaseModel):
    date: str
    route_name: str
    action: str


@router.get("/api/stations")
def api_stations():
    """站点列表是公开数据；不需要登录也可读。"""
    beijing, tianjin = jingjin_catalog.station_lists()
    data = jingjin_catalog.snapshot()
    return {
        "beijing": beijing,
        "tianjin": tianjin,
        "all": beijing + tianjin,
        "updated_at": data.get("updated_at"),
        "sample_dates": data.get("dates", []),
    }


@router.get("/api/presale")
def api_presale():
    return {"advance_days": presale.advance_days(),
            "latest_date": presale.latest_sale_date().isoformat(),
            "checked_date": presale.snapshot().get("checked_date")}


@router.get("/api/holiday/preview")
def api_holiday_preview(days: int = 60, start: str | None = None, end: str | None = None):
    """节假日数据本身是系统级，不分 user。"""
    if not 1 <= days <= 400:
        raise HTTPException(400, "查询天数须在 1 到 400 天之间")
    try:
        if not start:
            return holiday.upcoming_special_days(days)
        s = _date.fromisoformat(start)
        e = _date.fromisoformat(end) if end else s + _td(days=days - 1)
        if e < s:
            raise HTTPException(400, "end 必须 >= start")
        if (e - s).days >= 400:
            raise HTTPException(400, "区间最多 400 天")
        return holiday.special_days_in_range(s, e)
    except (ValueError, OverflowError):
        raise HTTPException(400, "日期无效，请输入有效的起止日期") from None


@router.get("/api/calendar/overrides")
def api_calendar_overrides(
    start: str | None = None, end: str | None = None,
    user_id: str = Depends(get_current_user),
):
    if start and end:
        try:
            return cal_ov.get_in_range(user_id, start, end)
        except ValueError as e:
            raise HTTPException(400, str(e))
    return cal_ov.get_all(user_id)


@router.post("/api/calendar/overrides")
def api_set_calendar_override(
    body: CalendarOverrideIn,
    user_id: str = Depends(get_current_user),
):
    if not rs.get_route(user_id, body.route_name):
        raise HTTPException(404, f"路线不存在: {body.route_name}")
    try:
        return cal_ov.set_override(user_id, body.date, body.route_name, body.action)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.delete("/api/calendar/overrides/{date}/{route_name}")
def api_clear_calendar_override(
    date: str, route_name: str,
    user_id: str = Depends(get_current_user),
):
    try:
        ok = cal_ov.clear_override(user_id, date, route_name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not ok:
        raise HTTPException(404, "未找到该覆盖")
    return {"ok": True}


@router.get("/api/holiday/check")
def api_holiday_check(date: str):
    try:
        d = _date.fromisoformat(date)
    except ValueError:
        raise HTTPException(400, "date 必须是有效的 YYYY-MM-DD 日期") from None
    try:
        return {
            "date": date,
            "weekday": d.weekday() + 1,
            "kind": holiday.classify(d),
            "is_workday": holiday.is_workday(d),
        }
    except NotImplementedError:
        raise HTTPException(503, f"该年份（{d.year}）的节假日安排尚未收录") from None


@router.get("/api/holiday/coverage")
def api_holiday_coverage():
    max_date = holiday.coverage_max_date()
    return {
        "max_date": max_date.isoformat(),
        "max_year": max_date.year,
        "downloaded_year_count": annual_calendar.calendars.downloaded_count,
    }


@router.get("/api/sale-times")
def api_sale_times():
    return st.all_known()


@router.get("/api/sale-times/{station}")
def api_sale_time(station: str):
    t = st.get(station)
    if not t:
        raise HTTPException(404, f"未知站点 {station}")
    return {"station": station, "start_at": t}


@router.post("/api/sale-times/refresh")
def api_refresh_sale_times(_owner: str = Depends(require_owner)):
    """从 12306 更新开售时间，并重排跟随车站时间的路线。"""
    try:
        from ..scheduling import refresh_sale_times_and_routes
        return refresh_sale_times_and_routes()
    except RuntimeError as e:
        raise HTTPException(502, str(e))


@router.post("/api/sale-times/{station}")
def api_set_sale_time(
    station: str, body: dict,
    _owner: str = Depends(require_owner),  # 仅 owner 可改起售时间表（影响所有 user）
):
    from datetime import datetime as _dt
    t = body.get("start_at", "")
    if not isinstance(t, str) or not re.match(r"^\d{2}:\d{2}(:\d{2})?$", t):
        raise HTTPException(400, "start_at 必须是 HH:MM 或 HH:MM:SS")
    try:
        _dt.strptime(t, "%H:%M:%S" if len(t) == 8 else "%H:%M")
    except ValueError:
        raise HTTPException(400, "start_at 不是有效时间") from None
    st.set_override(station, t[:5] if len(t) == 8 and t.endswith(":00") else t)
    return {"ok": True}


@router.post("/api/holiday/version-check")
def api_calendar_version_check(_owner: str = Depends(require_owner)):
    """手动触发一次 chinese_calendar 版本检查（系统级，仅 owner 触发）。"""
    from .. import version_check
    return version_check.check_chinese_calendar()
