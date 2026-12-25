"""Owner 身份存储：哪个 user_id 是 owner。

- owner 在首位扫码登录时自动 claim（见 routers/auth.py 的 scan-status 分流逻辑）

存储 data/owner.json：
{
  "version": 1,
  "owner_user_id": "abc12345" | null,
  "claimed_at": "2026-05-09T13:30:00" | null,
  "claimed_by_invite_code": "XXXX-..." | null    // 历史字段，新部署始终 null
}
"""
from __future__ import annotations

import threading
from datetime import datetime
from typing import Optional

from . import config as cfg
from .store import JSONStore

_store = JSONStore(
    cfg.OWNER_FILE,
    default={"version": 1, "owner_user_id": None, "claimed_at": None,
             "claimed_by_invite_code": None},
)
_claim_lock = threading.Lock()


def _read() -> dict:
    data = _store.read()
    if not isinstance(data, dict):
        raise ValueError("管理员记录格式异常，无法核实当前管理员")
    data.setdefault("version", 1)
    data.setdefault("owner_user_id", None)
    data.setdefault("claimed_at", None)
    data.setdefault("claimed_by_invite_code", None)
    return data


def get_owner_user_id() -> Optional[str]:
    return _read().get("owner_user_id")


def is_claimed() -> bool:
    return bool(get_owner_user_id())


def is_owner(user_id: Optional[str]) -> bool:
    if not user_id:
        return False
    return user_id == get_owner_user_id()


def claim_owner(user_id: str, invite_code: Optional[str] = None) -> bool:
    """把当前 user_id 注册为 owner。已经有 owner 时返回 False（除非 user_id 相同）。"""
    if not user_id:
        return False
    with _claim_lock, _store.lock:
        data = _read()
        existing = data.get("owner_user_id")
        if existing and existing != user_id:
            return False
        data["owner_user_id"] = user_id
        data["claimed_at"] = datetime.now().isoformat(timespec="seconds")
        if invite_code:
            data["claimed_by_invite_code"] = invite_code
        _store.write(data)
        return True
