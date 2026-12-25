"""通知配置持久化（per-user）。

存储 data/users/<user_id>/notify_config.json。

优先级：
  - 文件存在 → 完全以文件为准
  - 文件不存在 → fallback 到 cfg 里的环境变量（保留首次升级前的体验）

UI 编辑后立即写文件，从此该用户的环境变量被无视；想恢复"以 .env 为准"删掉文件即可。
"""
from __future__ import annotations

import threading

from . import config as cfg
from .store import JSONStore

SECRET_PLACEHOLDER = "__unchanged__"
SECRET_FIELDS = ("serverchan_key",)
ALL_EVENTS = (
    "success",
    "failed",
    "error",
    "login",
    "network",
    "payment_pending",
    "candidate_success",
    "candidate_submitted",
    "candidate_failed",
    "candidate_ended",
    "train_update",
    "route_expiring",
    "calendar_outdated",
)

_stores: dict[str, JSONStore] = {}
_stores_lock = threading.Lock()


def _store_for(user_id: str) -> JSONStore:
    path = cfg.user_notify_config_file(user_id)
    with _stores_lock:
        s = _stores.get(user_id)
        if s is None or s.path != path:
            s = JSONStore(path, default={})
            _stores[user_id] = s
        return s


def _allow_env_secret(user_id: str) -> bool:
    """环境变量中的 SERVERCHAN_KEY 只归属管理员本人（或尚未认领管理员时的兼容态），绝不串给其他用户。"""
    from . import owner_store
    return not owner_store.is_claimed() or owner_store.is_owner(user_id)


def _from_env(user_id: str = "") -> dict:
    return {
        "serverchan_key": cfg.SERVERCHAN_KEY if (not user_id or _allow_env_secret(user_id)) else "",
        "events": list(cfg.NOTIFY_EVENTS),
    }


def _normalize(d: dict, user_id: str = "") -> dict:
    out = _from_env(user_id)
    if "serverchan_key" in d and d["serverchan_key"] is not None:
        out["serverchan_key"] = str(d["serverchan_key"]).strip()
    if "events" in d and isinstance(d["events"], list):
        out["events"] = [e for e in d["events"] if e in ALL_EVENTS]
    return out


_LEGACY_DEFAULTS = {"success", "failed", "error", "login"}
_LEGACY_V05 = _LEGACY_DEFAULTS | {
    "network", "payment_pending", "candidate_success", "route_expiring",
}
_V06_NEW = {"candidate_submitted", "candidate_failed", "calendar_outdated"}
_V07_NEW: set[str] = set()
_V08_NEW = {"candidate_ended"}
_V09_NEW = {"train_update"}


def _maybe_migrate_events(user_id: str, merged: dict) -> dict:
    events = set(merged.get("events") or [])
    old_full = _LEGACY_V05 | _V06_NEW | _V07_NEW
    target_full = old_full | _V08_NEW | _V09_NEW
    if events == _LEGACY_DEFAULTS:
        merged["events"] = list(target_full)
    elif events == _LEGACY_V05:
        merged["events"] = list(target_full)
    elif events == (_LEGACY_V05 | _V06_NEW):
        # v0.6 老用户：补 approval_request
        merged["events"] = list(target_full)
    elif events == old_full:
        merged["events"] = list(target_full)
    elif events == (old_full | _V08_NEW):
        merged["events"] = list(target_full)
    else:
        return merged
    try:
        _store_for(user_id).write(merged)
    except Exception:
        pass
    return merged


def get(user_id: str) -> dict:
    """返回当前生效的配置（明文）。"""
    store = _store_for(user_id)
    with store.lock:
        if store.exists():
            raw = store.read()
            if raw:
                return _maybe_migrate_events(user_id, _normalize(raw, user_id))
    return _from_env(user_id)


def is_persisted(user_id: str) -> bool:
    return _store_for(user_id).exists()


def get_redacted(user_id: str) -> dict:
    cur = get(user_id)
    out = dict(cur)
    for k in SECRET_FIELDS:
        if cur.get(k):
            out[k] = SECRET_PLACEHOLDER
        else:
            out[k] = ""
    return out


def update(user_id: str, patch: dict) -> dict:
    store = _store_for(user_id)
    with store.lock:
        cur = get(user_id)
        merged = dict(cur)
        for k, v in patch.items():
            if k in SECRET_FIELDS:
                if v == SECRET_PLACEHOLDER:
                    continue
                merged[k] = "" if v is None else str(v).strip()
            elif k == "events":
                if isinstance(v, list):
                    merged[k] = [e for e in v if e in ALL_EVENTS]
            else:
                merged[k] = "" if v is None else str(v).strip()

        merged = _normalize(merged, user_id)
        store.write(merged)
        return merged
