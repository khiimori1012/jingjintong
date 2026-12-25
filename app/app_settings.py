"""全局应用配置（与具体用户无关）。

存储 data/app_settings.json：
{
  "version": 1,
  "session_idle_seconds": 2592000 | null    // 30d；null=永不过期
}

之前这个配置寄生在 invites.json 里。废除邀请码后单独放出来，
方便 owner 后台维护，跟用户级数据完全解耦。
"""
from __future__ import annotations

from typing import Optional

from . import config as cfg
from .store import JSONStore

_DEFAULT_SESSION_IDLE = 30 * 24 * 3600  # 30 天

_store = JSONStore(
    cfg.APP_SETTINGS_FILE,
    default={"version": 1, "session_idle_seconds": _DEFAULT_SESSION_IDLE},
)


def _read() -> dict:
    data = _store.read()
    if not isinstance(data, dict):
        return {"version": 1, "session_idle_seconds": _DEFAULT_SESSION_IDLE}
    data.setdefault("version", 1)
    if "session_idle_seconds" not in data:
        data["session_idle_seconds"] = _DEFAULT_SESSION_IDLE
    return data


def get_session_idle_seconds() -> Optional[int]:
    """全局 session idle 时长（秒）。None=永不过期。"""
    v = _read().get("session_idle_seconds")
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return _DEFAULT_SESSION_IDLE


MIN_SESSION_IDLE_SECONDS = 300  # 至少 5 分钟，防止误填 0 或负数把自己立刻锁在后台外


def set_session_idle_seconds(seconds: Optional[int]) -> None:
    if seconds is not None:
        if isinstance(seconds, bool):
            raise ValueError("session_idle_seconds 必须是整数或 null")
        val = int(seconds)
        if val < MIN_SESSION_IDLE_SECONDS:
            raise ValueError(f"会话过期时长至少为 {MIN_SESSION_IDLE_SECONDS} 秒（或设为永不过期）")
        seconds = val
    with _store.lock:
        data = _read()
        data["session_idle_seconds"] = seconds
        _store.write(data)
