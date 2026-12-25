"""扫码登录、会话状态、常用联系人、车次查询（per-user）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from .. import login_service as login
from .. import train_query
from ..auth import get_current_user

router = APIRouter()


class LoginStartBody(BaseModel):
    force: bool = False


@router.post("/api/login/start")
def api_login_start(
    force: bool = False,
    body: LoginStartBody | None = None,
    user_id: str = Depends(get_current_user),
):
    use_force = bool(force or (body and body.force))
    return login.start_login_async(user_id, force=use_force)


@router.post("/api/login/cancel")
def api_login_cancel(user_id: str = Depends(get_current_user)):
    login.cancel_user_scan(user_id)
    return {"ok": True}


@router.get("/api/login/status")
def api_login_status(user_id: str = Depends(get_current_user)):
    return login.login_status(user_id)


@router.get("/api/login/qr.png")
def api_login_qr(user_id: str = Depends(get_current_user)):
    data = login.qr_image_bytes(user_id)
    if not data:
        raise HTTPException(404, "二维码尚未生成。先 POST /api/login/start")
    return Response(content=data, media_type="image/png")


@router.post("/api/login/logout")
def api_logout(user_id: str = Depends(get_current_user)):
    login.logout(user_id)
    return {"ok": True}


@router.get("/api/passengers")
def api_passengers(force: bool = False, user_id: str = Depends(get_current_user)):
    try:
        return login.get_passengers(user_id, use_cache=not force)
    except login.RailwayResponseError as e:
        raise HTTPException(502, str(e)) from None
    except RuntimeError as e:
        raise HTTPException(401, str(e))


@router.get("/api/trains")
def api_query_trains(
    from_station: str, to_station: str, date: str,
    user_id: str = Depends(get_current_user),
):
    try:
        return train_query.list_trains(user_id, from_station, to_station, date)
    except RuntimeError as e:
        msg = str(e)
        code = 401 if "登录" in msg else 400
        raise HTTPException(code, msg)
