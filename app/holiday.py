"""节假日感知调度。

年度日期表记录放假和补班，早年的日期使用程序自带的历史日历。

核心定义（与用户表述对齐）：
- 「去津日」：当天是工作日，明天是休息日 → 当天晚上下班后回家
- 「回京日」：当天是休息日，明天是工作日 → 当天晚上返京准备明天上班

普通周：去津日 = 周五，回京日 = 周日。
节假日周（举例 国庆 10/1-10/7，10/8 周六补班）：
  去津日 = 9/30（周二，假期前最后工作日）
  回京日 = 10/7（周二，假期最后休息日）
周六补班的特殊周（举例 9/30 周六补班）：
  去津日 = 9/30（周六，工作日）—— 不再是周五（因为周六还要上班）
  回京日 = 周日（仍然，因为周日休息、周一工作）

日历预览遇到未收录的日期时按普通周历显示，并标记 is_fallback=True。
"""
from __future__ import annotations

from datetime import date, timedelta

from . import annual_calendar

try:
    from chinese_calendar import get_holiday_detail as _get_holiday_detail
    from chinese_calendar.constants import holidays as _legacy_holidays

    _LEGACY_LAST_YEAR = max(_legacy_holidays).year
except ImportError:
    _LEGACY_LAST_YEAR = 0

    def _get_holiday_detail(d):
        raise NotImplementedError(f"尚未收录 {d.year} 年日历")


# chinese_calendar 返回的英文节假日名 → 中文短名
_HOLIDAY_NAME_CN = {
    "New Year's Day": "元旦",
    "Spring Festival": "春节",
    "Tomb-sweeping Day": "清明",
    "Labour Day": "劳动节",
    "Dragon Boat Festival": "端午",
    "National Day": "国庆",
    "Mid-autumn Festival": "中秋",
    "Anti-Fascist 70th Day": "抗战胜利日",
}


def _day_detail(d: date) -> tuple[bool, str | None]:
    detail = annual_calendar.calendars.detail(d)
    if detail is not None:
        return detail
    off, name = _get_holiday_detail(d)
    return off, _HOLIDAY_NAME_CN.get(name, name)


def is_workday(d: date) -> bool:
    off, _ = _day_detail(d)
    return not off


def is_outbound_day(d: date) -> bool:
    """该日是否是『去津日』。"""
    return is_workday(d) and not is_workday(d + timedelta(days=1))


def is_return_day(d: date) -> bool:
    """该日是否是『回京日』。"""
    return not is_workday(d) and is_workday(d + timedelta(days=1))


def classify(d: date) -> str:
    """返回 'outbound' | 'return' | 'workday' | 'rest'，便于 UI 展示。"""
    return _classify_pair(is_workday(d), is_workday(d + timedelta(days=1)))


def _classify_pair(today_w: bool, next_w: bool) -> str:
    if today_w and not next_w:
        return "outbound"
    if not today_w and next_w:
        return "return"
    return "workday" if today_w else "rest"


def _preview_detail(d: date) -> tuple[bool, str | None, bool]:
    try:
        off, name = _day_detail(d)
        return off, name, False
    except NotImplementedError:
        return d.weekday() >= 5, None, True


def special_days_in_range(start: date, end: date) -> list[dict]:
    """返回 [start, end] 内每个『有标记』的日期（含端点）：
    - 去津日 / 回京日（kind='outbound'/'return'）
    - 法定假日 / 调休补班日（holiday_name 非空）

    哪一天尚未收录，就只对那一天按星期推断，不抹掉跨年另一侧已公布的假期。
    """
    out: list[dict] = []
    cur = start
    while cur <= end:
        off, holiday_name, unknown = _preview_detail(cur)
        next_off, _, next_unknown = _preview_detail(cur + timedelta(days=1))
        kind = _classify_pair(not off, not next_off)

        if kind in ("outbound", "return") or holiday_name:
            out.append({
                "date": cur.isoformat(),
                "weekday": cur.weekday() + 1,  # 1=Mon..7=Sun
                "kind": kind if kind in ("outbound", "return") else None,
                "is_special": _has_holiday_nearby(cur),
                "holiday_name": holiday_name,
                "is_lieu": bool(holiday_name) and not off,
                "is_fallback": unknown or next_unknown,
            })
        cur += timedelta(days=1)
    return out


def upcoming_special_days(days: int = 60) -> list[dict]:
    """从今天起未来 days 天，列出每个去津/回京日。"""
    today = date.today()
    return special_days_in_range(today, today + timedelta(days=days - 1))


def coverage_max_date() -> date:
    """最后一个已收录完整放假安排的年份，用于选择任务截止日期。"""
    return date(max(_LEGACY_LAST_YEAR, annual_calendar.calendars.last_year), 12, 31)


def _has_holiday_nearby(d: date) -> bool:
    """判断这个日期附近是否有法定假期（用于区分『普通周末』vs『节假日相关』）。
    简化判断：当周（周一~周日）里有非周六周日的休息日 → 算节假日相关。"""
    monday = d - timedelta(days=d.weekday())
    for k in range(7):
        x = monday + timedelta(days=k)
        off, _, _ = _preview_detail(x)
        if off != (k >= 5):
            return True
    return False
