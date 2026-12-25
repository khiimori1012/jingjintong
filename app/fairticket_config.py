"""统一向 12306FairTicket 写入 seed/grab/query 配置文件（多租户）。

写出的目标永远是 `<user_runtime_dir>/config_<name>.py`，被 12306FairTicket 的
`ticket_app.configuration.load_config(path)` 加载。SESSION_FILE / QR_CODE_FILE 等
也写成绝对路径，避免 FairTicket 内部相对路径解析时把多个用户的 cookies 写到一处。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Sequence

from . import config as cfg


def format_choose_seats(value: str, passenger_count: int) -> str:
    """界面中的 F 转成官网使用的 1F；选中的座位必须与乘车人数一致。"""
    value = (value or "").strip().upper()
    if not value:
        return ""
    if re.fullmatch(r"[A-F]+", value):
        seats = ["1" + letter for letter in value]
    elif re.fullmatch(r"(?:[1-9][A-F])+", value):
        seats = re.findall(r"[1-9][A-F]", value)
    else:
        raise ValueError("选座格式不正确，请重新选择座位")
    if len(seats) != passenger_count or len(set(seats)) != len(seats):
        raise ValueError("预选座位数必须与乘车人数一致，也可以清空选座让系统分配")
    return "".join(seats)


def _normalize_hhmmss(t: str) -> str:
    return t if len(t) in (8, 19) else f"{t}:00"


def _stop_at_after(start_at_hhmmss: str, minutes: int = 5) -> str:
    fmt = "%Y-%m-%d %H:%M:%S" if len(start_at_hhmmss) == 19 else "%H:%M:%S"
    return (
        datetime.strptime(start_at_hhmmss, fmt) + timedelta(minutes=minutes)
    ).strftime(fmt)


def render(
    *,
    user_id: str,
    name: str,
    from_station: str,
    to_station: str,
    train_date: str,
    passengers: Sequence[str],
    seats: Sequence[str] = ("二等座",),
    trains: Sequence[str] = (),
    only_preferred: bool = False,
    start_at: str = "13:00:00",
    stop_at: str | None = None,
    auto_submit: bool = False,
    choose_seats: str = "",
    grab_tunings: bool = False,
    pre_query_seconds: float = 1.5,
) -> Path:
    """写入 `<user_runtime_dir>/config_<name>.py` 并返回 Path。

    SESSION_FILE / QR_CODE_FILE / STATION_CACHE_FILE 全部写成 user_runtime 下的绝对路径，
    确保 FairTicket 操作不同 user 时各写各的 cookies 文件。
    """
    sa = _normalize_hhmmss(start_at)
    so = _normalize_hhmmss(stop_at) if stop_at else _stop_at_after(sa, 5)
    choose_seats = format_choose_seats(choose_seats, len(passengers))

    runtime_dir = cfg.user_runtime_dir(user_id)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    path = runtime_dir / f"config_{name}.py"

    session_file = runtime_dir / "session.cookies"
    qr_file = runtime_dir / "login_qr.png"
    station_cache_file = runtime_dir / "stations.json"

    lines = [
        f"# auto-generated at {datetime.now().isoformat()} for user_id={user_id}",
        f"FROM_STATION = {from_station!r}",
        f"TO_STATION = {to_station!r}",
        f"TRAIN_DATE = {train_date!r}",
        f"PASSENGER_NAMES = {list(passengers)!r}",
        f"SEAT_TYPES = {list(seats)!r}",
        f"CHOOSE_SEATS = {choose_seats!r}",
        f"PREFERRED_TRAINS = {list(trains)!r}",
        f"ONLY_PREFERRED_TRAINS = {only_preferred!r}",
        f"START_AT = {sa!r}",
        f"STOP_AT = {so!r}",
        f"AUTO_SUBMIT = {auto_submit!r}",
        f"QR_CODE_FILE = {str(qr_file)!r}",
        f"SESSION_FILE = {str(session_file)!r}",
        f"STATION_CACHE_FILE = {str(station_cache_file)!r}",
    ]
    # 子进程日志用于提取订单号和状态标记，最低保持 INFO，不能被全局 WARNING/ERROR 静默。
    runner_log_level = "DEBUG" if str(cfg.LOG_LEVEL).upper() == "DEBUG" else "INFO"
    if grab_tunings:
        lines.extend([
            "QUERY_INTERVAL_SECONDS = 0.6",
            "MAX_RETRIES = 1000",
            f"PRE_QUERY_SECONDS = {pre_query_seconds!r}",
            "HOT_QUERY_INTERVAL_SECONDS = 0.25",
            "HOT_WINDOW_SECONDS = 5.0",
            'PURPOSE_CODES = "ADULT"',
            "REQUEST_TIMEOUT_SECONDS = 10",
            "LOGIN_QR_TIMEOUT_SECONDS = 180",
            "LOGIN_QR_POLL_SECONDS = 1.0",
            "TIME_SYNC_SAMPLES = 7",
            "TIME_SYNC_MAX_RTT_SECONDS = 1.0",
            "ORDER_WAIT_ATTEMPTS = 300",
            "ORDER_WAIT_INTERVAL_SECONDS = 1.5",
            "STATION_CACHE_DAYS = 7",
            f"LOG_LEVEL = {runner_log_level!r}",
            "PERF_LOG = True",
        ])

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
