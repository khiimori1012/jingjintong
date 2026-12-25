"""起售时间数据。

策略：人工设置优先，其次是 12306 当天查询结果，最后用内置时间兜底。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import requests

from .store import JSONStore

log = logging.getLogger("train.sale_time")

# 公开信息：12306 各车站起售时间。
# 来源：12306 起售时间页（人工整理常见站，少数站可能与官方有出入，UI 中可手动覆盖）
BUILTIN_SALE_TIMES: dict[str, str] = {
    # 北京全境（始发站）
    "北京": "10:00",
    "北京西": "16:00",
    "北京南": "12:45",
    "北京东": "16:00",
    "北京北": "13:30",
    "北京丰台": "13:30",
    "清河": "13:30",
    "北京大兴": "16:00",
    "北京朝阳": "13:30",
    "北京通州": "10:00",
    "亦庄": "12:30",
    # 天津全境（始发站）
    "天津": "13:00",
    "天津南": "11:00",
    "天津西": "11:00",
    "天津北": "11:00",
    "塘沽": "11:30",
    "滨海": "11:30",
    "滨海北": "11:30",
    "滨海西": "11:30",
    "军粮城北": "11:30",
    "北辰": "12:30",
    "武清": "12:30",
    "宝坻": "12:30",
    "蓟州": "12:30",
    "蓟州北": "12:30",
    # 上海方向
    "上海": "14:00",
    "上海虹桥": "11:30",
    "上海南": "13:30",
    # 广州方向
    "广州": "15:00",
    "广州南": "15:00",
    "广州东": "13:00",
    # 深圳方向
    "深圳": "15:00",
    "深圳北": "15:00",
    # 其他热门枢纽
    "南京": "13:00",
    "南京南": "13:00",
    "杭州": "12:00",
    "杭州东": "11:00",
    "成都": "10:00",
    "成都东": "12:30",
    "重庆": "13:30",
    "重庆北": "13:30",
    "武汉": "14:00",
    "武昌": "14:00",
    "汉口": "14:00",
    "西安": "13:00",
    "西安北": "13:00",
    "郑州": "16:00",
    "郑州东": "16:30",
    "济南": "13:00",
    "济南西": "13:30",
    "青岛": "12:30",
    "青岛北": "13:30",
    "长沙": "13:00",
    "长沙南": "13:00",
    "合肥": "12:30",
    "合肥南": "12:30",
}


# 京津地区实际有高铁/城际/动车组（C/G/D/T/K/X 字头）互通的车站。
# 京张方向（北京北、清河）无直达天津动车；津滨城际军粮城/军粮城西不通北京——均已剔除。
BEIJING_STATIONS: list[str] = [
    "北京", "北京西", "北京南", "北京丰台", "亦庄", "北京通州", "北京大兴",
]
TIANJIN_STATIONS: list[str] = [
    "天津", "天津南", "天津西", "塘沽", "滨海", "滨海北", "滨海西", "武清", "军粮城北", "北辰",
]
# 兼容老接口
JINGJIN_STATIONS: list[str] = BEIJING_STATIONS + TIANJIN_STATIONS

_store: Optional[JSONStore] = None  # 人工设置，由 main.py 注入
_official_store: Optional[JSONStore] = None


def set_cache_file(path: Path, official_path: Path) -> None:
    global _store, _official_store
    _store = JSONStore(path, default={})
    _official_store = JSONStore(official_path, default={})


def _load_overrides() -> dict[str, str]:
    return _store.read() if _store else {}


def _save_overrides(d: dict[str, str]) -> None:
    if _store:
        _store.write(d)


def official_snapshot() -> dict:
    data = _official_store.read() if _official_store else {}
    return data if isinstance(data, dict) else {}


def _official_times() -> dict[str, str]:
    times = official_snapshot().get("times")
    return times if isinstance(times, dict) else {}


def get(station: str) -> Optional[str]:
    """返回 'HH:MM' 或 None。人工设置优先于当天抓取和内置表。"""
    overrides = _load_overrides()
    return overrides.get(station) or _official_times().get(station) or BUILTIN_SALE_TIMES.get(station)


def resolve_start_at(station: str) -> str:
    """返回完整 HH:MM:SS。未知站抛错。"""
    t = get(station)
    if not t:
        raise ValueError(f"站点 {station!r} 不在起售时间表中")
    return t if len(t) == 8 else f"{t}:00"


def all_known() -> dict[str, str]:
    """合并后的全表。"""
    merged = dict(BUILTIN_SALE_TIMES)
    merged.update(_official_times())
    merged.update(_load_overrides())
    return merged


def set_override(station: str, hh_mm: str) -> None:
    """用户在 UI 中手动设置某站的起售时间，覆盖内置。"""
    if _store is None:
        return
    with _store.lock:
        overrides = _load_overrides()
        overrides[station] = hh_mm
        _save_overrides(overrides)


def clear_override(station: str) -> None:
    if _store is None:
        return
    with _store.lock:
        overrides = _load_overrides()
        overrides.pop(station, None)
        _save_overrides(overrides)


# ---- 从 12306 当前起售时间查询接口刷新 ----

_SALE_QUERY_URL = "https://mobile.12306.cn/weixin/wxcore/queryQssj"
_SALE_QUERY_PAGE = "https://mobile.12306.cn/weixin/wxcore/qssj"
_HHMM = re.compile(r"^\d{2}:\d{2}$")


def needs_refresh() -> bool:
    data = official_snapshot()
    return (not str(data.get("updated_at") or "").startswith(
        datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    ) or not _official_times())


def update_from_12306(
    stations: Optional[set[str]] = None,
    session: Optional[requests.Session] = None,
) -> dict:
    """查询京津车站及已用始发站；所有查询成功后才保存。"""
    if _official_store is None:
        raise RuntimeError("尚未设置开售时间保存位置")
    wanted = ({s.strip() for s in (stations or ()) if isinstance(s, str) and s.strip()}
              | set(BEIJING_STATIONS) | set(TIANJIN_STATIONS))
    own_session = session is None
    s = session or requests.Session()
    fetched: dict[str, str] = {}
    try:
        # 12306 每次按城市返回一组车站；先查两座代表车站，再补查未覆盖的站。
        pending = ["北京南", "滨海"]
        queried: set[str] = set()
        while pending:
            station = pending.pop(0)
            if station in queried or station in fetched:
                continue
            queried.add(station)
            try:
                r = s.get(
                    _SALE_QUERY_URL, params={"stationName": station},
                    headers={"Referer": _SALE_QUERY_PAGE, "Cache-Control": "no-cache"},
                    timeout=10,
                )
                r.raise_for_status()
                payload = r.json()
            except (requests.RequestException, ValueError) as exc:
                raise RuntimeError(f"查询 {station} 开售时间失败：{exc}") from exc
            if (not isinstance(payload, dict) or payload.get("status") is not True
                    or payload.get("httpstatus") != 200 or not isinstance(payload.get("data"), list)):
                raise RuntimeError(f"12306 未返回 {station} 的有效开售时间")
            group: dict[str, str] = {}
            for row in payload["data"]:
                if not isinstance(row, dict):
                    raise RuntimeError(f"{station} 开售时间数据格式异常")
                name, hhmm = row.get("name"), row.get("value")
                if not isinstance(name, str) or not isinstance(hhmm, str) or not _HHMM.fullmatch(hhmm):
                    raise RuntimeError(f"{station} 开售时间数据格式异常")
                try:
                    datetime.strptime(hhmm, "%H:%M")
                except ValueError as exc:
                    raise RuntimeError(f"{station} 开售时间无效：{hhmm}") from exc
                if name in group and group[name] != hhmm:
                    raise RuntimeError(f"{station} 开售时间出现冲突")
                group[name] = hhmm
            if station not in group:
                raise RuntimeError(f"12306 未返回 {station} 的开售时间")
            for name, hhmm in group.items():
                if name in fetched and fetched[name] != hhmm:
                    raise RuntimeError(f"{name} 开售时间查询结果不一致")
                fetched[name] = hhmm
            pending.extend(sorted(wanted - fetched.keys() - queried - set(pending)))
        if not wanted <= fetched.keys():
            raise RuntimeError("12306 开售时间缺少所需车站")
        before = all_known()
        _official_store.write({
            "updated_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),
            "source_url": _SALE_QUERY_URL,
            "times": fetched,
        })
        after = all_known()
        changed = [{"station": name, "from": before[name], "to": after[name]}
                   for name in sorted(fetched) if name in before and before[name] != after[name]]
        added = [name for name in sorted(fetched) if name not in before]
        log.info("12306 开售时间刷新完成：%d 站，更新 %d 站", len(fetched), len(changed))
        return {"fetched": len(fetched), "added": added, "changed": changed,
                "unchanged": len(fetched) - len(changed) - len(added),
                "source_url": _SALE_QUERY_URL}
    finally:
        if own_session:
            s.close()


def update_from_qss(session: Optional[requests.Session] = None) -> dict:
    """兼容旧调用入口。"""
    return update_from_12306(session=session)
