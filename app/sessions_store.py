"""浏览器 session 持久化。

cookie 名 `session_id`，HttpOnly + SameSite=Lax，写到 data/sessions.json：
{
  "version": 1,
  "sessions": [
    {
      "session_id": "<32 hex>",
      "user_id": "abc12345",
      "source": "scan",         // 口令登录为 "gate"，历史数据可能为 "invite"
      "created_at": iso,
      "last_seen_at": iso,
      "user_agent": "..."        // 用于调试 / 风控 fingerprint
    }
  ]
}

idle 过期由 app_settings.get_session_idle_seconds() 控制（owner 在后台可改）。
"""
from __future__ import annotations

import secrets
from datetime import datetime
from typing import Optional

from . import app_settings
from . import config as cfg
from . import whitelist_store
from .store import JSONStore

_store = JSONStore(
    cfg.SESSIONS_FILE,
    default={"version": 1, "sessions": []},
)


def _read() -> dict:
    data = _store.read()
    if not isinstance(data, dict):
        return {"version": 1, "sessions": []}
    data.setdefault("version", 1)
    data.setdefault("sessions", [])
    return data


def _write(data: dict) -> None:
    data["version"] = 1
    _store.write(data)


MAX_GATE_SESSIONS_PER_USER = 32


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _parse_ts(iso: Optional[str]) -> Optional[float]:
    if not iso or not isinstance(iso, str):
        return None
    try:
        return datetime.fromisoformat(iso).timestamp()
    except Exception:
        return None


def _seconds_since(iso: Optional[str]) -> float:
    ts = _parse_ts(iso)
    if ts is None:
        return float("inf")
    return datetime.now().timestamp() - ts


def _session_is_alive(sess: dict, idle: Optional[int]) -> bool:
    if not isinstance(sess, dict):
        return False
    if sess.get("identity_version") != 2:
        return False
    if idle is not None and _seconds_since(sess.get("last_seen_at")) > idle:
        return False
    return True


def _sort_ts(iso: Optional[str]) -> float:
    ts = _parse_ts(iso)
    return ts if ts is not None else float("-inf")


def create_session(user_id: str, user_agent: str = "", *, source: str = "scan") -> str:
    """新建 webapp session（扫码或口令自动登录后）。

    口令自动登录（source="gate"）会在当前用户范围内清理失效记录并按上限做 LRU 裁剪，
    避免无扫码门槛时 sessions.json 在永不过期模式下无限膨胀；不触碰其他用户记录，
    也不淘汰正常扫码会话（保证未开启口令锁时与原行为完全一致）。
    """
    sid = secrets.token_hex(32)
    sess_source = source or "scan"
    idle = app_settings.get_session_idle_seconds()
    now_iso = _now_iso()
    with _store.lock:
        data = _read()
        sessions = [
            s for s in data["sessions"]
            if isinstance(s, dict) and (
                s.get("user_id") != user_id or _session_is_alive(s, idle)
            )
        ]
        sessions.append({
            "session_id": sid,
            "user_id": user_id,
            "source": sess_source,
            "identity_version": 2,
            "created_at": now_iso,
            "last_seen_at": now_iso,
            "user_agent": (user_agent or "")[:200],
        })
        if sess_source == "gate":
            max_gate = max(1, int(MAX_GATE_SESSIONS_PER_USER))
            new_idx = len(sessions) - 1
            existing_gate_indices = [
                i for i in range(new_idx)
                if sessions[i].get("user_id") == user_id
                and sessions[i].get("source") == "gate"
            ]
            overflow = len(existing_gate_indices) - (max_gate - 1)
            if overflow > 0:
                ranked = sorted(
                    existing_gate_indices,
                    key=lambda idx: (
                        _sort_ts(sessions[idx].get("last_seen_at")),
                        _sort_ts(sessions[idx].get("created_at")),
                        idx,
                    ),
                )
                drop = set(ranked[:overflow])
                sessions = [s for i, s in enumerate(sessions) if i not in drop]
        data["sessions"] = sessions
        _write(data)
    return sid


def get_session(session_id: str) -> Optional[dict]:
    if not session_id:
        return None
    for s in _read().get("sessions") or []:
        if s.get("session_id") == session_id:
            return dict(s)
    return None


def resolve_session(session_id: str) -> Optional[dict]:
    """读 session + 校验 idle 未过期 + 用户仍在白名单。返回有效 session 或 None。"""
    sess = get_session(session_id)
    if not sess:
        return None
    # 旧浏览器会话可能由同名账号取得；升级后必须重新以唯一账号扫码。
    if sess.get("identity_version") != 2:
        return None
    idle = app_settings.get_session_idle_seconds()
    if idle is not None and _seconds_since(sess.get("last_seen_at")) > idle:
        return None
    entry = whitelist_store.get_by_user_id(sess.get("user_id") or "")
    if entry and entry.get("disabled"):
        return None
    # 历史 invite session 没有 whitelist 条目 → 视为已废弃
    if not entry or entry.get("identity_kind") != "username":
        return None
    return sess


TOUCH_MIN_INTERVAL_SECONDS = 300  # 距离上次落盘满 5 分钟才写一次磁盘，避免高频轮询反复唤醒硬盘


def touch_session(session_id: str) -> None:
    with _store.lock:
        data = _read()
        for s in data["sessions"]:
            if s.get("session_id") == session_id:
                if _seconds_since(s.get("last_seen_at")) < TOUCH_MIN_INTERVAL_SECONDS:
                    return
                s["last_seen_at"] = _now_iso()
                _write(data)
                return


def delete_session(session_id: str) -> bool:
    with _store.lock:
        data = _read()
        before = len(data["sessions"])
        data["sessions"] = [s for s in data["sessions"] if s.get("session_id") != session_id]
        if len(data["sessions"]) == before:
            return False
        _write(data)
        return True


def delete_sessions_for_user(user_id: str) -> int:
    """禁用某 invite 后强制踢人。返回踢掉的 session 数。"""
    with _store.lock:
        data = _read()
        before = len(data["sessions"])
        data["sessions"] = [s for s in data["sessions"] if s.get("user_id") != user_id]
        removed = before - len(data["sessions"])
        if removed:
            _write(data)
        return removed


def purge_expired() -> int:
    """清理 idle 过期及旧版本失效 session。返回删除条数。"""
    idle = app_settings.get_session_idle_seconds()
    with _store.lock:
        data = _read()
        before = len(data["sessions"])
        data["sessions"] = [
            s for s in data["sessions"]
            if _session_is_alive(s, idle)
        ]
        removed = before - len(data["sessions"])
        if removed:
            _write(data)
        return removed
