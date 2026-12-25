"""按国务院通知年份保存的放假、补班表，日历和抢票共用。"""
from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

from . import config as cfg
from .store import JSONStore

log = logging.getLogger("train.calendar")
FIRST_YEAR = 2027
_BUNDLED = Path(__file__).with_name("calendars") / f"{FIRST_YEAR}.json"
_FESTIVALS = ("元旦", "春节", "清明", "劳动", "端午", "中秋", "国庆")


def _official_paper(url: object) -> bool:
    if not isinstance(url, str):
        return False
    parts = urlsplit(url)
    host = parts.hostname or ""
    return parts.scheme in ("http", "https") and (host == "gov.cn" or host.endswith(".gov.cn"))


def parse_days(year: int, document: dict) -> dict[date, tuple[bool, str]]:
    if not isinstance(document, dict) or type(document.get("year")) is not int or document["year"] != year:
        raise ValueError(f"日期表年份与 {year} 不符")
    papers = document.get("papers")
    if not isinstance(papers, list) or not any(_official_paper(url) for url in papers):
        raise ValueError("日期表缺少政府公告出处")
    if not isinstance(document.get("days"), list):
        raise ValueError("日期表缺少放假和补班记录")
    days = {}
    # 元旦的放假或补班可能落在上一年十二月。
    earliest, latest = date(year - 1, 12, 1), date(year, 12, 31)
    for row in document["days"]:
        if not isinstance(row, dict) or not isinstance(row.get("date"), str):
            raise ValueError("日期记录缺少日期")
        day = date.fromisoformat(row["date"])
        if day.isoformat() != row["date"] or not earliest <= day <= latest or day in days:
            raise ValueError(f"日期越界或重复：{row['date']}")
        name, off = row.get("name"), row.get("isOffDay")
        if not isinstance(name, str) or not name.strip() or type(off) is not bool:
            raise ValueError(f"{day} 的节日名称或放假标记无效")
        days[day] = (off, name.strip())
    # 中秋国庆合休时，两个名称可能写在同一条记录中。
    names = " ".join(name for off, name in days.values() if off)
    if any(festival not in names for festival in _FESTIVALS):
        raise ValueError("日期表没有覆盖全年七个节日")
    for month in (1, 5, 10):
        if not days.get(date(year, month, 1), (False, ""))[0]:
            raise ValueError(f"日期表缺少 {month} 月 1 日的假期")
    return days


class AnnualCalendars:
    def __init__(self, directory: Path):
        self.directory = directory
        self._write_lock = Lock()
        bundled = json.loads(_BUNDLED.read_text(encoding="utf-8"))
        self._years = {FIRST_YEAR: parse_days(FIRST_YEAR, bundled)}
        self._downloaded: set[int] = set()
        for path in sorted(directory.glob("[0-9][0-9][0-9][0-9].json")):
            year = int(path.stem)
            try:
                self._years[year] = parse_days(year, json.loads(path.read_text(encoding="utf-8")))
                self._downloaded.add(year)
            except (OSError, ValueError) as exc:
                log.warning("%s 年日历读取失败，将在到期后补更：%s", year, exc)

    def downloaded(self, year: int) -> bool:
        return year in self._downloaded

    @property
    def last_year(self) -> int:
        years = self._years
        year = FIRST_YEAR
        while year + 1 in years:
            year += 1
        return year

    @property
    def downloaded_count(self) -> int:
        return len(self._downloaded)

    def save(self, year: int, document: dict) -> None:
        days = parse_days(year, document)
        with self._write_lock:
            JSONStore(self.directory / f"{year}.json", default={}).write(document)
            # 文件完整写入后再让正在运行的程序看到整张新表。
            self._years = {**self._years, year: days}
            self._downloaded.add(year)

    def detail(self, day: date) -> tuple[bool, str | None] | None:
        years = self._years
        if day.month == 12 and day in years.get(day.year + 1, {}):
            return years[day.year + 1][day]
        if day.year not in years:
            return None
        return years[day.year].get(day, (day.weekday() >= 5, None))


calendars = AnnualCalendars(cfg.DATA_DIR / "holiday_calendars")
