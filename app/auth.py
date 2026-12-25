"""FastAPI 鉴权依赖。

两种依赖：
  - get_current_user(request) -> str(user_id)：从 cookie 解析 session，无效时 401
  - require_owner(request) -> str(user_id)：上面的基础上 + 校验 owner

session cookie：
  - 名字：session_id
  - HttpOnly + SameSite=Lax + Path=/
  - Secure 标志由请求或反代的 HTTPS 标记决定

外部约定（路由侧）：
  - 涉及登录/抢票/订单的所有 /api/* 都要 Depends(get_current_user)
  - 白名单管理类 /api/owner/* 走 Depends(require_owner)
  - 公开端点：/api/auth/scan-* （匿名扫码登录）
"""
from __future__ import annotations

from typing import Optional

from fastapi import HTTPException, Request, Response

from . import app_settings
from . import owner_store
from . import sessions_store

SESSION_COOKIE = "session_id"
PERSISTENT_SESSION_SECONDS = 365 * 24 * 3600


def is_https_request(request: Request | None) -> bool:
    if request is None:
        return False
    scope = getattr(request, "scope", None) or {}
    if scope.get("scheme") == "https":
        return True
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https"


def web_cookie_options(request: Request | None) -> dict:
    return {
        "httponly": True,
        "samesite": "lax",
        "path": "/",
        "secure": is_https_request(request),
    }


def set_session_cookie(response: Response, session_id: str, request: Request | None = None) -> None:
    idle_seconds = app_settings.get_session_idle_seconds()
    # “永不过期”也要写浏览器保存期限，否则关闭浏览器后可能被清掉。
    # 保存一年，并在打开页面时续期；服务端仍按原设置检查是否已失效。
    response.set_cookie(
        SESSION_COOKIE,
        session_id,
        **web_cookie_options(request),
        max_age=PERSISTENT_SESSION_SECONDS if idle_seconds is None else idle_seconds,
    )


def issue_owner_session_cookie(
    response: Response,
    request: Request,
    owner_id: str,
    *,
    reuse_existing: bool = True,
) -> str:
    """为已核实的唯一 owner 签发或复用有效 session_id Cookie，避免无谓新建会话。"""
    if reuse_existing:
        existing_sid = current_session_id(request)
        existing_sess = sessions_store.resolve_session(existing_sid) if existing_sid else None
        if existing_sess and existing_sess.get("user_id") == owner_id:
            sessions_store.touch_session(existing_sid)
            set_session_cookie(response, existing_sid, request)
            return existing_sid
    sid = sessions_store.create_session(
        owner_id,
        user_agent=request.headers.get("user-agent", ""),
        source="gate",
    )
    set_session_cookie(response, sid, request)
    return sid


def current_session_id(request: Request) -> Optional[str]:
    return request.cookies.get(SESSION_COOKIE)


_WEBAPP_AUTH_HEADERS = {"X-Auth-Required": "webapp"}


def get_current_user(request: Request) -> str:
    """从 cookie 拉 session_id，校验后返回 user_id。

    - cookie 缺失 / session 不存在 / idle 过期 / invite 被禁用都 → 401
    - 正常情况下顺带 touch_session（更新 last_seen_at）
    """
    sid = current_session_id(request)
    if not sid:
        raise HTTPException(401, "未登录", headers=_WEBAPP_AUTH_HEADERS)
    sess = sessions_store.resolve_session(sid)
    if not sess:
        raise HTTPException(401, "会话已失效，请重新扫码登录", headers=_WEBAPP_AUTH_HEADERS)
    sessions_store.touch_session(sid)
    return sess["user_id"]


def get_optional_user(request: Request) -> Optional[str]:
    """跟 get_current_user 一样但不抛 401，返回 None；用于某些可未登录访问的端点。"""
    sid = current_session_id(request)
    if not sid:
        return None
    sess = sessions_store.resolve_session(sid)
    if not sess:
        return None
    sessions_store.touch_session(sid)
    return sess["user_id"]


def require_owner(request: Request) -> str:
    user_id = get_current_user(request)
    if not owner_store.is_owner(user_id):
        raise HTTPException(403, "需要 owner 权限")
    return user_id
