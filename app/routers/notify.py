"""通知配置 + 测试推送（per-user）。"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .. import notifier
from .. import notify_config
from ..auth import get_current_user

router = APIRouter()


@router.get("/api/notify/status")
def api_notify_status(user_id: str = Depends(get_current_user)):
    enabled = notifier.configured_channels(user_id)
    cur = notify_config.get(user_id)
    events = cur.get("events") or []
    allowed = notifier.is_user_allowed(user_id)
    visible_events = list(notifier.EVENT_LABELS.keys())
    return {
        "allowed": allowed,
        "channels": [
            {"key": k, "label": notifier.CHANNEL_LABELS.get(k, k), "enabled": True}
            for k in enabled
        ],
        "all_channels": [
            {"key": k, "label": notifier.CHANNEL_LABELS.get(k, k),
             "enabled": k in enabled}
            for k, _, _ in notifier.CHANNELS
        ],
        "events": [
            {"key": e, "label": notifier.EVENT_LABELS.get(e, e),
             "subscribed": e in events}
            for e in visible_events
        ],
        "persisted": notify_config.is_persisted(user_id),
    }


@router.get("/api/notify/config")
def api_notify_config_get(user_id: str = Depends(get_current_user)):
    return {
        **notify_config.get_redacted(user_id),
        "secret_placeholder": notify_config.SECRET_PLACEHOLDER,
        "persisted": notify_config.is_persisted(user_id),
        "allowed": notifier.is_user_allowed(user_id),
    }


class NotifyConfigIn(BaseModel):
    serverchan_key: str | None = None
    events: list[str] | None = None


@router.put("/api/notify/config")
def api_notify_config_put(
    body: NotifyConfigIn,
    user_id: str = Depends(get_current_user),
):
    patch = body.model_dump(exclude_none=True)
    notify_config.update(user_id, patch)
    return {
        **notify_config.get_redacted(user_id),
        "secret_placeholder": notify_config.SECRET_PLACEHOLDER,
        "persisted": notify_config.is_persisted(user_id),
        "allowed": notifier.is_user_allowed(user_id),
    }


class NotifyTestIn(BaseModel):
    serverchan_key: str | None = None


@router.post("/api/notify/test")
def api_notify_test(
    body: NotifyTestIn | None = None,
    user_id: str = Depends(get_current_user),
):
    if not notifier.is_user_allowed(user_id):
        raise HTTPException(403, "管理员尚未开启你的通知权限")
    temp_key = (body.serverchan_key or "").strip() if body else ""
    if temp_key and temp_key != notify_config.SECRET_PLACEHOLDER:
        notify_config.update(user_id, {"serverchan_key": temp_key})
    if not notifier.configured_channels(user_id):
        raise HTTPException(400, "尚未配置 Server 酱 SendKey")
    title = "🔔 12306 抢票通知测试"
    msg_body = (
        "如果你收到这条消息，说明通知渠道配置正确。\n"
        f"发送时间：{datetime.now().isoformat(timespec='seconds')}"
    )
    return notifier.push(user_id, "test", title, msg_body)
