"""年度日历自动更新，以及管理员手动使用的日历库版本查询。"""
from __future__ import annotations

import json
import logging
import threading
import urllib.request
from datetime import date, datetime, time, timedelta
from http.client import HTTPException
from typing import Optional
from zoneinfo import ZoneInfo

from . import annual_calendar
from . import config as cfg
from . import holiday
from . import notifier
from .store import JSONStore

log = logging.getLogger("train.version")

_PYPI_URL = "https://pypi.org/pypi/chinese-calendar/json"
_PYPI_TIMEOUT = 8

_dedup_store = JSONStore(cfg.VERSION_CHECK_STATE, default={"sent": []})
_dedup_lock = threading.Lock()

_DAYS_REMAINING_WARN = 90
_DAYS_REMAINING_CRITICAL = 30

CALENDAR_TZ = ZoneInfo("Asia/Shanghai")
UPDATE_AT = time(3, 30)
_update_lock = threading.Lock()
_CALENDAR_SOURCES = (
    "https://raw.githubusercontent.com/NateScarlet/holiday-cn/master",
    "https://cdn.jsdelivr.net/gh/NateScarlet/holiday-cn@master",
    "https://fastly.jsdelivr.net/gh/NateScarlet/holiday-cn@master",
    "https://ghfast.top/https://raw.githubusercontent.com/NateScarlet/holiday-cn/master",
)
_MAX_CALENDAR_BYTES = 128 * 1024


def _update_day(now: datetime | None) -> date:
    # 凌晨 03:30 前仍属上一轮，重启不能把 11 月 30 日的更新提前。
    local = now or datetime.now(CALENDAR_TZ)
    if local.tzinfo is None:
        local = local.replace(tzinfo=CALENDAR_TZ)
    local = local.astimezone(CALENDAR_TZ)
    return (local - timedelta(hours=UPDATE_AT.hour, minutes=UPDATE_AT.minute)).date()


def _pending_years(day: date) -> list[int]:
    last = day.year + (1 if (day.month, day.day) >= (11, 30) else 0)
    years = [year for year in range(annual_calendar.FIRST_YEAR, last + 1)
             if not annual_calendar.calendars.downloaded(year)]
    if years and _dedup_store.read().get("calendar_attempt_day") == day.isoformat():
        return []
    return years


def _download_calendar(year: int) -> dict:
    errors = []
    for source in _CALENDAR_SOURCES:
        try:
            req = urllib.request.Request(
                f"{source}/{year}.json",
                headers={"User-Agent": "Mozilla/5.0 (compatible; train-grabber/1.0)"},
            )
            with urllib.request.urlopen(req, timeout=10) as response:
                raw = response.read(_MAX_CALENDAR_BYTES + 1)
            if len(raw) > _MAX_CALENDAR_BYTES:
                raise ValueError("年度日期表过大")
            document = json.loads(raw)
            # 镜像有时会返回 JSON 格式的错误页，继续尝试另一个地址。
            annual_calendar.parse_days(year, document)
            return document
        except (OSError, ValueError, HTTPException) as exc:
            errors.append(str(exc))
    raise RuntimeError("、".join(errors))


def refresh_due_calendars(now: datetime | None = None) -> dict:
    """只补到期且尚未成功的年份。同一轮失败后，次日 03:30 再试。"""
    updated, failed = [], []
    with _update_lock:
        day = _update_day(now)
        pending = _pending_years(day)
        for year in pending:
            try:
                annual_calendar.calendars.save(year, _download_calendar(year))
                updated.append(year)
                log.info("%d 年放假和补班日历已更新", year)
            except (OSError, ValueError, RuntimeError) as exc:
                failed.append(year)
                log.warning("%d 年日历更新失败，下次再试：%s", year, exc)
        if pending:
            with _dedup_lock:
                state = _dedup_store.read()
                state["calendar_attempt_day"] = day.isoformat()
                _dedup_store.write(state)

        for year in failed:
            key = f"annual-calendar::{year}"
            if not _already_sent(key):
                notifier.push_to_owner(
                    "calendar_outdated", f"{year} 年日历暂未更新",
                    "放假和补班表未能更新，将在北京时间次日 03:30 重试。"
                    f"当前日历覆盖到 {holiday.coverage_max_date().isoformat()}。",
                )
                _mark_sent(key)
    return {"updated": updated, "failed": failed}


def _installed_version() -> Optional[str]:
    try:
        from importlib.metadata import version as _v
        return _v("chinese_calendar")
    except Exception:
        return None


def _fetch_latest_version() -> Optional[str]:
    try:
        req = urllib.request.Request(
            _PYPI_URL,
            headers={"User-Agent": "train-grabber/0.7 (+pypi-version-check)"},
        )
        with urllib.request.urlopen(req, timeout=_PYPI_TIMEOUT) as r:
            payload = json.loads(r.read().decode("utf-8"))
        return (payload.get("info") or {}).get("version")
    except Exception as e:
        log.warning("PyPI 查询 chinese-calendar 版本失败: %s", e)
        return None


def _ver_tuple(s: str) -> tuple[int, ...]:
    parts = []
    for chunk in s.split("."):
        try:
            parts.append(int(chunk))
        except ValueError:
            break
    return tuple(parts)


def _is_newer(latest: Optional[str], installed: Optional[str]) -> bool:
    if not latest or not installed:
        return False
    try:
        return _ver_tuple(latest) > _ver_tuple(installed)
    except Exception:
        return False


def _already_sent(key: str) -> bool:
    with _dedup_lock:
        sent = _dedup_store.read().get("sent") or []
        return key in sent


def _mark_sent(key: str) -> None:
    with _dedup_lock:
        data = _dedup_store.read()
        sent = list(data.get("sent") or [])
        if key in sent:
            return
        sent.append(key)
        data["sent"] = sent[-30:]
        _dedup_store.write(data)


def check_chinese_calendar() -> dict:
    installed = _installed_version()
    latest = _fetch_latest_version()
    max_d = holiday.coverage_max_date()
    days_remaining = (max_d - date.today()).days
    has_newer = _is_newer(latest, installed)

    action = "none"
    notified = False

    if has_newer and days_remaining <= _DAYS_REMAINING_WARN:
        action = "warn_new_version"
        key = f"new::{latest}::{installed}"
        if not _already_sent(key):
            try:
                notifier.push_to_owner(
                    "calendar_outdated",
                    f"📅 chinese_calendar 有新版 {latest}（已装 {installed}）",
                    (
                        f"PyPI 已发布 chinese-calendar=={latest}（当前 {installed}）。\n"
                        f"现有节假日数据覆盖到 {max_d.isoformat()}（剩余 {days_remaining} 天）。\n"
                        "程序会在北京时间 11 月 30 日 03:30 自动更新来年的日期表。"
                    ),
                )
                notified = True
                _mark_sent(key)
            except Exception:
                log.warning("calendar_outdated（new version）推送失败", exc_info=True)
    elif not has_newer and days_remaining <= _DAYS_REMAINING_CRITICAL:
        action = "warn_no_upstream"
        key = f"no_upstream::{installed}::{max_d.isoformat()}"
        if not _already_sent(key):
            try:
                notifier.push_to_owner(
                    "calendar_outdated",
                    f"⚠️ chinese_calendar 数据剩 {days_remaining} 天，上游暂未发布新版",
                    (
                        f"chinese-calendar=={installed} 的节假日数据覆盖到 {max_d.isoformat()}（剩 {days_remaining} 天），"
                        f"PyPI 当前最新仍是 {latest or '未知'}。\n"
                        "程序会在北京时间 11 月 30 日 03:30 自动更新来年的日期表，失败后次日重试。"
                    ),
                )
                notified = True
                _mark_sent(key)
            except Exception:
                log.warning("calendar_outdated（no upstream）推送失败", exc_info=True)

    log.info(
        "chinese_calendar check: installed=%s latest=%s max_date=%s remain=%d action=%s notified=%s",
        installed, latest, max_d.isoformat(), days_remaining, action, notified,
    )
    return {
        "installed": installed,
        "latest": latest,
        "coverage_max_date": max_d.isoformat(),
        "days_remaining": days_remaining,
        "has_newer": has_newer,
        "action": action,
        "notified": notified,
    }
