"""扫码即登录、登出、当前用户信息（公开 / 半公开端点）。"""
from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import threading

from fastapi import APIRouter, HTTPException, Request, Response

from .. import access_gate
from .. import config as cfg
from .. import login_service
from .. import owner_store
from .. import sessions_store
from .. import whitelist_store
from ..access_gate import resolve_gate_auto_owner_id
from ..auth import (
    PERSISTENT_SESSION_SECONDS,
    SESSION_COOKIE,
    current_session_id,
    is_https_request,
    issue_owner_session_cookie,
    set_session_cookie,
    web_cookie_options,
)

router = APIRouter()
log = logging.getLogger("train.auth")

# 匿名扫码临时身份 cookie（与 session_id 完全分离，避免被 get_current_user 误判）
SCAN_TEMP_COOKIE = "scan_temp_id"
SCAN_TEMP_TTL_SECONDS = 1800  # 30 分钟，足够扫码完成
SCAN_TEMP_ID = re.compile(r"pending_[0-9a-f]{32}\Z")
_bootstrap_lock = threading.Lock()


def _is_https_request(request: Request | None) -> bool:
    return is_https_request(request)


def _set_session_cookie(response: Response, session_id: str, request: Request | None = None) -> None:
    set_session_cookie(response, session_id, request)


def _clear_scan_temp_cookie(response: Response, request: Request | None = None) -> None:
    response.delete_cookie(SCAN_TEMP_COOKIE, **web_cookie_options(request))


def _session_user(request: Request, response: Response, *, renew: bool = False) -> str | None:
    sid = current_session_id(request)
    sess = sessions_store.resolve_session(sid) if sid else None
    if sess:
        if renew:
            sessions_store.touch_session(sid)
            _set_session_cookie(response, sid, request)
        return sess["user_id"]

    if access_gate.is_enabled() and access_gate.is_authenticated(request):
        try:
            owner_id = resolve_gate_auto_owner_id(raise_on_storage_error=True)
        except Exception:
            raise HTTPException(
                503,
                "账号配置读取异常，暂无法核实登录状态",
                headers={"Cache-Control": "no-store"},
            ) from None
        if owner_id:
            issue_owner_session_cookie(response, request, owner_id, reuse_existing=False)
            return owner_id
    return None


@router.post("/api/auth/logout")
def api_auth_logout(request: Request, response: Response):
    """清除当前浏览器的 session（注销整个 webapp，跟 12306 cookie 无关）。"""
    response.headers["Cache-Control"] = "no-store"
    sid = current_session_id(request)
    if sid:
        sessions_store.delete_session(sid)
    response.delete_cookie(SESSION_COOKIE, **web_cookie_options(request))
    gate_enabled = access_gate.is_enabled()
    if gate_enabled:
        access_gate.clear_gate_cookie(response, request)
    return {"ok": True, "gate_enabled": gate_enabled}


@router.get("/api/auth/me")
def api_me(request: Request, response: Response):
    """当前 session 的状态。前端首屏判断"是否需要跳扫码页"。"""
    response.headers["Cache-Control"] = "no-store"
    user_id = _session_user(request, response, renew=True)
    if not user_id:
        return {
            "logged_in": False,
            "owner_claimed": owner_store.is_claimed(),
        }
    entry = whitelist_store.get_by_user_id(user_id)
    bound_user_name = (entry or {}).get("user_name_12306")
    return {
        "logged_in": True,
        "user_id": user_id,
        "bound_user_name": bound_user_name,
        "is_owner": owner_store.is_owner(user_id),
        "owner_claimed": owner_store.is_claimed(),
    }


# ============================================================
# 扫码即登录（新流程，无邀请码）
# ============================================================


def _current_scan_temp_id(request: Request) -> str:
    temp_id = request.cookies.get(SCAN_TEMP_COOKIE) or ""
    return temp_id if SCAN_TEMP_ID.fullmatch(temp_id) else ""


def _new_scan_temp_id() -> str:
    return "pending_" + secrets.token_hex(16)


def _cleanup_temp_runtime(temp_id: str) -> None:
    """清掉临时扫码 user 的所有 runtime 痕迹。"""
    if not SCAN_TEMP_ID.fullmatch(temp_id):
        return
    login_service.cancel_anonymous_scan(temp_id)
    try:
        login_service.logout(temp_id)
    except Exception:
        pass
    runtime_dir = cfg.user_runtime_dir(temp_id)
    if runtime_dir.exists():
        try:
            shutil.rmtree(runtime_dir)
        except Exception:
            log.warning("清理临时目录失败 %s", runtime_dir, exc_info=True)
    login_service.forget_state(temp_id)


def _migrate_temp_runtime(temp_id: str, real_uid: str) -> None:
    """把临时 cookies + 内存登录态迁到正式 user_id 目录。

    顺序很关键：
      1. 移动 cookies 文件（磁盘层）
      2. inherit_state：把 user_name/passengers 缓存 + business_ok 标记拷给 real_uid
      3. 清临时目录 + forget_state(temp_id)
    步骤 2 必须在 forget 之前，否则成功扫码后主页 /api/login/status 还会显示
    "12306 未登录"（旧自检留下的 business_failed=True 没被清）。
    """
    if not SCAN_TEMP_ID.fullmatch(temp_id) or not real_uid:
        return
    src = cfg.user_session_cookies_file(temp_id)
    dst = cfg.user_session_cookies_file(real_uid)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.exists():
        # 使用原子替换，避免先 unlink 再 move 期间后台查单读到空白或缺失文件。
        try:
            os.replace(src, dst)
        except OSError:
            try:
                shutil.move(str(src), str(dst))
            except Exception:
                log.warning("迁移 cookies 失败 %s → %s", src, dst, exc_info=True)
    # 把 temp_id 在 _login_states 里的成功 state 继承给 real_uid（含 user_name/passengers）
    login_service.inherit_state(temp_id, real_uid)
    # 清掉临时 runtime 目录残骸
    src_dir = cfg.user_runtime_dir(temp_id)
    if src_dir.exists():
        try:
            shutil.rmtree(src_dir)
        except Exception:
            pass
    login_service.forget_state(temp_id)


@router.post("/api/auth/scan-start")
def api_scan_start(request: Request, response: Response):
    """匿名访问者发起扫码：分配 pending_ 临时 user_id，启动扫码线程。

    前端轮询扫码状态，二维码就绪后再请求图片。
    """
    response.headers["Cache-Control"] = "no-store"
    # 已经有 session（或已通过口令锁满足单用户自动建会话前提）的，直接告诉前端无需扫码
    if _session_user(request, response):
        return {"already_logged_in": True}

    # 复用现有的临时身份（用户刷新页面时）；否则新建
    temp_id = _current_scan_temp_id(request)
    if not temp_id:
        temp_id = _new_scan_temp_id()
    try:
        host = request.client.host if request.client else "unknown"
        info = login_service.start_login_async(temp_id, anonymous_client=host)
    except login_service.ScanLimitError as exc:
        raise HTTPException(429, str(exc), headers={"Retry-After": "30"}) from None
    # 写入临时 cookie（HttpOnly，30 分钟）
    response.set_cookie(
        SCAN_TEMP_COOKIE, temp_id,
        **web_cookie_options(request),
        max_age=SCAN_TEMP_TTL_SECONDS,
    )
    in_progress = info.get("in_progress", True)
    qr_ready = bool(info.get("qr_path"))
    return {
        "temp_id": temp_id,
        "qr_url": "/api/auth/scan-qr.png",
        "in_progress": in_progress,
        "qr_ready": qr_ready,
        "qr_auth_url": info.get("qr_auth_url") if (in_progress and qr_ready) else None,
    }


@router.get("/api/auth/scan-qr.png")
def api_scan_qr(request: Request):
    temp_id = _current_scan_temp_id(request)
    if not temp_id:
        raise HTTPException(404, "二维码尚未生成。先 POST /api/auth/scan-start")
    data = login_service.qr_image_bytes(temp_id)
    if not data:
        raise HTTPException(404, "二维码尚未生成。先 POST /api/auth/scan-start")
    return Response(content=data, media_type="image/png")


@router.get("/api/auth/scan-status")
def api_scan_status(request: Request, response: Response):
    """轮询扫码进度，扫码成功后执行身份分流（白名单 / 首次 owner / pending）。

    返回 status:
      - "scanning"           扫码中（前端继续轮询）
      - "ok"                 命中白名单或首次成为 owner，已写 session_id cookie，跳主页
      - "pending_approval"   不在白名单，已写 pending_request，等 owner 批准
      - "error"              扫码超时/失败/扫了不允许的账号
    """
    temp_id = _current_scan_temp_id(request)
    if not temp_id:
        # 没有临时身份 = 还没启动扫码
        return {"status": "error", "message": "请先点击扫码登录"}

    st = login_service.login_status(temp_id)
    if st.get("in_progress"):
        qr_ready = bool(st.get("qr_path"))
        return {
            "status": "scanning",
            "qr_ready": qr_ready,
            "qr_auth_url": st.get("qr_auth_url") if qr_ready else None,
            "message": st.get("result") or ("等待扫码…" if qr_ready else "正在生成二维码…"),
        }

    # 已完成。看结果
    result = st.get("result") or ""
    if result == "expired":
        _cleanup_temp_runtime(temp_id)
        _clear_scan_temp_cookie(response, request)
        return {"status": "error", "message": "二维码已过期，请重新扫码"}
    if result == "timeout":
        _cleanup_temp_runtime(temp_id)
        _clear_scan_temp_cookie(response, request)
        return {"status": "error", "message": "扫码超时，请重新扫码"}
    if result.startswith("error"):
        _cleanup_temp_runtime(temp_id)
        _clear_scan_temp_cookie(response, request)
        return {"status": "error", "message": result[len("error:"):].strip() or "扫码失败"}

    if result not in ("success", "already-logged-in"):
        _clear_scan_temp_cookie(response, request)
        _cleanup_temp_runtime(temp_id)
        return {"status": "error", "message": "这次扫码已结束，请刷新二维码再试"}
    # 只用本次扫码已核实的账号，创建网页登录时无需查询乘车人。
    user_name = (st.get("account_name") or "").strip()
    if not user_name:
        _cleanup_temp_runtime(temp_id)
        _clear_scan_temp_cookie(response, request)
        return {"status": "error", "message": "未能获取 12306 唯一用户名，请重试，不能使用姓名代替"}

    user_agent = request.headers.get("user-agent", "")

    owner_id = owner_store.get_owner_user_id()
    owner_entry = whitelist_store.get_by_user_id(owner_id) if owner_id else None
    if ((owner_id and (owner_entry or {}).get("identity_kind") != "username")
            or (not owner_id and whitelist_store.legacy_users())):
        _cleanup_temp_runtime(temp_id)
        _clear_scan_temp_cookie(response, request)
        return {"status": "error", "message": "旧账号身份尚未核实，请先在服务器核对 12306 唯一用户名后恢复原用户。原任务和历史保留，不能凭姓名或旧登录记录认领。"}

    # 1. 已绑定单用户：仅允许唯一绑定账号（优先 owner_id，若未设 owner 则取唯一白名单有效账号）登录
    entry = whitelist_store.get_by_user_name(user_name)
    if entry and not entry.get("disabled") and (not owner_id or entry["user_id"] == owner_id):
        real_uid = entry["user_id"]
        if not owner_id:
            owner_store.claim_owner(real_uid)
        _migrate_temp_runtime(temp_id, real_uid)
        # 旧账号人工恢复后此前未安排后台任务，重新扫码成功才恢复其调度。
        from ..scheduling import reload_jobs
        try:
            reload_jobs(real_uid)
        except Exception:
            log.warning("用户已核实登录，但原任务调度尚未恢复 user=%s", real_uid, exc_info=True)
        sid = sessions_store.create_session(real_uid, user_agent=user_agent)
        whitelist_store.touch_login(real_uid, user_agent)
        _set_session_cookie(response, sid, request)
        _clear_scan_temp_cookie(response, request)
        return {
            "status": "ok",
            "user_id": real_uid,
            "user_name_12306": user_name,
            "is_owner": True,
        }
    if entry and entry.get("disabled"):
        _cleanup_temp_runtime(temp_id)
        _clear_scan_temp_cookie(response, request)
        return {"status": "error", "message": "当前账号已停用，无法登录"}

    # 2. 全新空环境尚未绑定任何账号 → 首次扫码账号自动绑定为唯一用户
    with _bootstrap_lock:
        if not owner_store.is_claimed() and not whitelist_store.list_whitelist():
            new_entry = whitelist_store.add_whitelist(
                user_name_12306=user_name,
                note="单用户绑定账号",
                added_by="<bootstrap>",
                allow_notifications=True,
            )
            real_uid = new_entry["user_id"]
            if owner_store.claim_owner(real_uid):
                _migrate_temp_runtime(temp_id, real_uid)
                sid = sessions_store.create_session(real_uid, user_agent=user_agent)
                whitelist_store.touch_login(real_uid, user_agent)
                _set_session_cookie(response, sid, request)
                _clear_scan_temp_cookie(response, request)
                log.info("首次扫码绑定唯一用户: user_id=%s 12306=%s", real_uid, user_name)
                return {
                    "status": "ok",
                    "user_id": real_uid,
                    "user_name_12306": user_name,
                    "is_owner": True,
                    "first_owner": True,
                }
            whitelist_store.delete_whitelist(real_uid)

    # 3. 其他任何 12306 账号一律拒绝，不建待审批记录、不发申请通知
    _cleanup_temp_runtime(temp_id)
    _clear_scan_temp_cookie(response, request)
    return {
        "status": "error",
        "message": "本服务为单用户模式，仅限已绑定的本人 12306 账号登录",
    }


@router.post("/api/auth/scan-cancel")
def api_scan_cancel(request: Request, response: Response):
    """前端关页面/手动取消时调用，清掉临时身份。"""
    temp_id = _current_scan_temp_id(request)
    if temp_id:
        _cleanup_temp_runtime(temp_id)
    _clear_scan_temp_cookie(response, request)
    return {"ok": True}
