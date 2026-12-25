"""12306 账号白名单存储。

替代邀请码做"准入控制"：owner 直接维护"12306 账户名白名单"，
用户在任意设备扫码命中白名单即登录。

存储 data/whitelist.json：
{
  "version": 1,
  "users": [
    {
      "user_id": "abc12345",                // 8 位短码作内部主键，
                                            //   data/users/<uid>/ 与 runtime/users/<uid>/ 目录的归属
      "user_name_12306": "mjs12345",        // 12306 loginUserDTO.user_name，唯一用户名
      "identity_kind": "username",       // 缺少此字段的旧记录只包含姓名，须核对后绑定
      "note": "妈妈",                       // owner 自填，便于识别
      "created_at": "2026-05-25T13:00:00",
      "added_by": "<owner_user_id>",
      "approved_from_request": null | "<32hex>",  // 若由 pending 批准而来
      "disabled": false,
      "allow_notifications": false,
      "last_login_at": null | iso,
      "last_user_agent": ""
    }
  ]
}

设计要点：
- user_id 用 8 位短码（小写字母+数字），稳定作为目录名
- 主查询键是 user_name_12306（扫码后用它在白名单查询）
- disabled 维持"踢 session"语义：sessions_store.delete_sessions_for_user
"""
from __future__ import annotations

import secrets
import string
from datetime import datetime
from typing import Optional

from . import config as cfg
from .store import JSONStore

_USER_ID_ALPHABET = string.ascii_lowercase + string.digits
_USER_ID_LEN = 8

_store = JSONStore(
    cfg.WHITELIST_FILE,
    default={"version": 1, "users": []},
)


def _read() -> dict:
    data = _store.read()
    if not isinstance(data, dict):
        return {"version": 1, "users": []}
    data.setdefault("version", 1)
    data.setdefault("users", [])
    return data


def _write(data: dict) -> None:
    data["version"] = 1
    _store.write(data)


def _all_user_ids_in_use() -> set[str]:
    """所有已用 user_id（含已迁移到 data/users/ 但尚未在白名单的目录）。"""
    uids = {u.get("user_id") for u in _read().get("users") or []}
    if cfg.USERS_DIR.exists():
        for p in cfg.USERS_DIR.iterdir():
            if p.is_dir() and not p.name.startswith("_"):
                uids.add(p.name)
    return {u for u in uids if u}


def _generate_user_id() -> str:
    used = _all_user_ids_in_use()
    while True:
        uid = "".join(secrets.choice(_USER_ID_ALPHABET) for _ in range(_USER_ID_LEN))
        if uid not in used and not uid.startswith("_"):
            return uid


def list_whitelist() -> list[dict]:
    return list(_read().get("users") or [])


def get_by_user_name(user_name_12306: str) -> Optional[dict]:
    if not user_name_12306:
        return None
    name = user_name_12306.strip()
    for u in list_whitelist():
        if u.get("identity_kind") == "username" and u.get("user_name_12306") == name:
            return dict(u)
    return None


def get_by_user_id(user_id: str) -> Optional[dict]:
    if not user_id:
        return None
    for u in list_whitelist():
        if u.get("user_id") == user_id:
            return dict(u)
    return None


def add_whitelist(
    *,
    user_name_12306: str,
    note: str = "",
    added_by: str = "",
    user_id: Optional[str] = None,
    approved_from_request: Optional[str] = None,
    allow_notifications: bool = False,
    identity_kind: str = "username",
) -> dict:
    """加入白名单。user_id 不传则生成新 8 位短码；传入用于老数据迁移。

    user_name_12306 已存在 → 返回现有条目（幂等，便于迁移重复跑）。
    """
    name = (user_name_12306 or "").strip()
    if not name:
        raise ValueError("user_name_12306 不能为空")
    with _store.lock:
        data = _read()
        for u in data["users"]:
            if u.get("user_name_12306") == name and u.get("identity_kind", "legacy_name") == identity_kind:
                return dict(u)
        if user_id:
            for u in data["users"]:
                if u.get("user_id") == user_id:
                    raise ValueError(f"user_id 已存在: {user_id}")
        else:
            user_id = _generate_user_id()
        entry = {
            "user_id": user_id,
            "user_name_12306": name,
            "identity_kind": identity_kind,
            "note": (note or "").strip(),
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "added_by": added_by or "",
            "approved_from_request": approved_from_request,
            "disabled": False,
            "allow_notifications": bool(allow_notifications),
            "last_login_at": None,
            "last_user_agent": "",
        }
        data["users"].append(entry)
        _write(data)
        return dict(entry)


def bind_verified_account(user_id: str, account_name: str) -> dict:
    """调用方已核实旧账号归属后，保留原目录和权限，仅更新登录身份。"""
    account_name = account_name.strip()
    if not account_name:
        raise ValueError("未取得 12306 唯一用户名，不能绑定")
    with _store.lock:
        data = _read()
        for row in data["users"]:
            if (row.get("identity_kind") == "username" and row.get("user_name_12306") == account_name
                    and row.get("user_id") != user_id):
                raise ValueError("该 12306 账号已绑定其他用户，请人工核对")
        for row in data["users"]:
            if row.get("user_id") == user_id:
                if row.get("identity_kind") == "username" and row.get("user_name_12306") != account_name:
                    raise ValueError("已绑定的 12306 账号不能自动更换")
                if row.get("identity_kind") != "username":
                    row["legacy_name"] = row.get("user_name_12306")
                row["identity_kind"] = "username"
                row["user_name_12306"] = account_name
                _write(data)
                return dict(row)
    raise ValueError("用户不存在")


def delete_whitelist(user_id: str) -> bool:
    if not user_id:
        return False
    with _store.lock:
        data = _read()
        before = len(data["users"])
        data["users"] = [u for u in data["users"] if u.get("user_id") != user_id]
        if len(data["users"]) == before:
            return False
        _write(data)
        return True


def touch_login(user_id: str, user_agent: str = "") -> None:
    if not user_id:
        return
    with _store.lock:
        data = _read()
        for u in data["users"]:
            if u.get("user_id") == user_id:
                u["last_login_at"] = datetime.now().isoformat(timespec="seconds")
                u["last_user_agent"] = (user_agent or "")[:200]
                _write(data)
                return


def all_user_ids() -> list[str]:
    # 旧登录凭据可能已被同名账号覆盖，核实前不能继续用于后台购票或查单。
    return [u["user_id"] for u in list_whitelist()
            if u.get("user_id") and not u.get("disabled") and u.get("identity_kind") == "username"]


def legacy_users() -> list[dict]:
    """尚未人工核实归属的旧用户；姓名和旧凭据均不能自动证明归属。"""
    return [u for u in list_whitelist() if u.get("identity_kind") != "username"]


def is_allowed_for_notifications(user_id: str) -> bool:
    """白名单条目是否被授权接收通知。"""
    u = get_by_user_id(user_id)
    if not u:
        return False
    return bool(u.get("allow_notifications"))
