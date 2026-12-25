"""用户偏好持久化（per-user）。"""
from __future__ import annotations

import threading

from . import config as cfg
from .store import JSONStore

_stores: dict[str, JSONStore] = {}
_stores_lock = threading.Lock()


_VALID_DURATION_PRESETS = {"1w", "2w", "1m", "3m", "6m", "custom"}


def _store_for(user_id: str) -> JSONStore:
    path = cfg.user_preferences_file(user_id)
    with _stores_lock:
        s = _stores.get(user_id)
        if s is None or s.path != path:
            s = JSONStore(path, default={})
            _stores[user_id] = s
        return s


def get_all(user_id: str) -> dict:
    return _store_for(user_id).read()


def set_last_passengers(user_id: str, passengers: list[str]) -> None:
    if not passengers:
        return
    store = _store_for(user_id)
    with store.lock:
        d = store.read()
        d["last_passengers"] = list(passengers)
        store.write(d)


def get_last_passengers(user_id: str) -> list[str]:
    return _store_for(user_id).read().get("last_passengers") or []


def set_last_form(user_id: str, form: dict) -> None:
    """保存除 trains/passengers/expires_at/name 外的常用字段。
    trains 按 direction 单独存到 last_trains_by_direction[direction]。
    """
    mode = form.get("mode") or "holiday"
    direction = form.get("direction") or "home"
    trains = form.get("trains") or []
    store = _store_for(user_id)
    with store.lock:
        d = store.read()
        prev_preset = (d.get("last_form") or {}).get("duration_preset")
        raw_preset = form.get("duration_preset") or prev_preset or "3m"
        preset = raw_preset if raw_preset in _VALID_DURATION_PRESETS else "3m"
        raw_lead = form.get("lead_minutes")
        lead_minutes = 5 if raw_lead is None else raw_lead
        d["last_form"] = {
            "mode": mode,
            "direction": direction,
            "from": form.get("from") or "",
            "to": form.get("to") or "",
            "lead_minutes": lead_minutes,
            "seats": list(form.get("seats") or []),
            "choose_seats": form.get("choose_seats") or "",
            "use_candidate": bool(form.get("use_candidate")),
            "duration_preset": preset,
            "enabled": bool(form.get("enabled", True)),
        }
        if trains:
            tbd = d.get("last_trains_by_direction") or {}
            tbd[direction] = list(trains)
            d["last_trains_by_direction"] = tbd
        store.write(d)


def get_last_form(user_id: str) -> dict:
    return _store_for(user_id).read().get("last_form") or {}


def get_last_trains(user_id: str, direction: str) -> list[str]:
    return (_store_for(user_id).read().get("last_trains_by_direction") or {}).get(direction) or []
