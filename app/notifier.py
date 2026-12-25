"""统一通知调度（per-user）。只支持 Server 酱。

所有公开 API 第一个参数是 user_id：
  - 业务事件（抢票成功/失败、登录失效、未支付提醒、候补、过期等）按相应 user 推
  - 系统级事件（calendar_outdated / approval_request 等）调用 push_to_owner 由当前 owner 接收；
    无 owner 时仅写日志

权限：owner 可以在白名单后台关闭某个 user 的通知权限（allow_notifications=False），
关闭后 push 直接早返（不走任何通道），即便用户自己已经配过 SendKey 也不发。
"""
from __future__ import annotations

import logging
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from . import config as cfg
from . import notify_config
from . import owner_store
from . import whitelist_store

log = logging.getLogger("train.notify")
_BEIJING_TZ = ZoneInfo("Asia/Shanghai")


# ---- 各通道实现 ----

def _serverchan_ok(c: dict) -> bool:
    return bool(c.get("serverchan_key"))


_SERVERCHAN_RETRY_DELAYS = (0.5, 1.5)


def _is_transient_send_error(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return 500 <= exc.code < 600
    return isinstance(exc, (urllib.error.URLError, TimeoutError, OSError))


def _serverchan_send(c: dict, title: str, body: str) -> bool:
    data = urllib.parse.urlencode({"title": title, "desp": body}).encode()
    url = f"https://sctapi.ftqq.com/{c['serverchan_key']}.send"
    total_attempts = 1 + len(_SERVERCHAN_RETRY_DELAYS)
    for attempt in range(total_attempts):
        try:
            response = urllib.request.urlopen(url, data=data, timeout=5)
            try:
                result = json.loads(response.read(65536))
            finally:
                response.close()
            if isinstance(result, dict) and type(result.get("code")) is int and result["code"] == 0:
                detail = result.get("data")
                if not isinstance(detail, dict) or (detail.get("errno", 0) == 0 and
                                                   detail.get("error") in (None, "", "SUCCESS")):
                    return True
            code = result.get("code") if isinstance(result, dict) else None
            detail = result.get("data") if isinstance(result, dict) else None
            errno = detail.get("errno") if isinstance(detail, dict) else None
            reason = str(result.get("message") or (detail.get("error") if isinstance(detail, dict) else "") or "") if isinstance(result, dict) else "返回格式异常"
            reason = reason.replace(c["serverchan_key"], "<凭证已隐藏>")[:160]
            log.warning("Server酱未确认接收通知，返回码=%s，发送状态=%s，原因=%s", code, errno, reason)
            return False
        except Exception as e:
            retryable = attempt < len(_SERVERCHAN_RETRY_DELAYS) and _is_transient_send_error(e)
            log.warning(
                "Server酱 推送失败（第 %d/%d 次）：%s，HTTP=%s%s",
                attempt + 1, total_attempts, type(e).__name__, getattr(e, "code", None),
                "，即将重试" if retryable else "",
            )
            if retryable:
                time.sleep(_SERVERCHAN_RETRY_DELAYS[attempt])
                continue
            return False
    return False


def was_accepted(result: dict) -> bool:
    """服务端已接受发送请求；不等于手机已经送达或用户已读。"""
    return (isinstance(result, dict) and
            any(value is True for value in (result.get("results") or {}).values()))


def web_ui_link_suffix() -> str:
    """配置了合法的 APP_PUBLIC_URL 时，返回追加在登录失效通知末尾的 Markdown 入口链接。"""
    url = cfg.normalize_public_url(cfg.APP_PUBLIC_URL)
    if not url:
        return ""
    return f"\n[打开京津通重新登录]({url})"


CHANNELS: list[tuple[str, Callable[[dict], bool], Callable[[dict, str, str], bool]]] = [
    ("serverchan", _serverchan_ok, _serverchan_send),
]

CHANNEL_LABELS = {
    "serverchan": "Server 酱",
}

EVENT_LABELS = {
    "success": "抢票成功",
    "failed": "未抢到票",
    "error": "抢票异常",
    "login": "登录失效",
    "network": "网络持续异常",
    "payment_pending": "未支付提醒",
    "candidate_success": "候补成功",
    "candidate_submitted": "候补已提交",
    "candidate_failed": "候补提交失败",
    "candidate_ended": "候补未兑现或结束",
    "train_update": "车次或预售期变化",
    "route_expiring": "路线即将过期",
    "calendar_outdated": "节假日数据待更新",
}


def is_user_allowed(user_id: str) -> bool:
    """单用户模式下，已绑定的有效用户始终允许使用通知。"""
    if not user_id:
        return False
    if owner_store.is_owner(user_id):
        return True
    entry = whitelist_store.get_by_user_id(user_id)
    return bool(entry and not entry.get("disabled"))


def configured_channels(user_id: str) -> list[str]:
    c = notify_config.get(user_id)
    return [name for name, ok, _send in CHANNELS if ok(c)]


def skip_reason(user_id: str, event: str) -> str | None:
    """主动不发送与发送失败分开；不发送的旧事件不能在以后开启时补发。"""
    if not is_user_allowed(user_id):
        return "not_allowed"
    c = notify_config.get(user_id)
    if event != "test" and event not in (c.get("events") or []):
        return "not_subscribed"
    if not any(ok(c) for _name, ok, _send in CHANNELS):
        return "not_configured"
    return None


def push(user_id: str, event: str, title: str, body: str) -> dict:
    """按事件订阅决定是否推送，返回各通道结果。

    user_id 可以是空（系统级事件 + 无 owner 时退化为只写 log）。
    event="test" 总是发送，不受订阅设置限制（用于连通性测试）。
    """
    if not user_id:
        log.info("通知 event=%s 未指定 user_id，仅写日志：%s | %s", event, title, body)
        return {"event": event, "subscribed": False, "results": {}}
    if not is_user_allowed(user_id):
        log.info("user=%s 未被授权使用通知（owner 未开 allow_notifications），event=%s 跳过", user_id, event)
        return {"event": event, "allowed": False, "subscribed": False, "results": {}}
    c = notify_config.get(user_id)
    events = c.get("events") or []
    subscribed = (event == "test") or (event in events)
    if not subscribed:
        log.info("通知 user=%s event=%s 未订阅，跳过", user_id, event)
        return {"event": event, "subscribed": False, "results": {}}
    if event == "login" and not 8 <= datetime.now(_BEIJING_TZ).hour < 22:
        log.info("通知 user=%s event=%s 夜间免打扰，跳过", user_id, event)
        return {"event": event, "subscribed": True, "results": {}}
    results: dict[str, bool] = {}
    for name, ok, send in CHANNELS:
        if not ok(c):
            continue
        results[name] = send(c, title, body)
    if not results:
        log.info("user=%s 无任何通道配置；event=%s 仅写日志：%s | %s",
                 user_id, event, title, body)
    else:
        log.info(
            "user=%s event=%s 通知服务接收结果 %s | %s",
            user_id, event,
            ", ".join(f"{n}={'ok' if r else 'fail'}" for n, r in results.items()),
            title,
        )
    return {"event": event, "subscribed": True, "results": results}


def push_to_owner(event: str, title: str, body: str) -> dict:
    """系统级事件（calendar_outdated 等）→ 当前 owner 收。无 owner 时仅写日志。"""
    owner_id: Optional[str] = owner_store.get_owner_user_id()
    if not owner_id:
        log.info("无 owner，event=%s 仅写日志：%s | %s", event, title, body)
        return {"event": event, "subscribed": False, "results": {}}
    return push(owner_id, event, title, body)
