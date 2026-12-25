"""路线 CRUD + 路线触发 + 用户偏好（per-user）。"""
from __future__ import annotations

import threading
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import calendar_overrides as cal_ov
from .. import preferences
from .. import presale
from .. import routes_store as rs
from .. import sale_time
from ..auth import get_current_user
from ..grab_runner import next_target_date, run_route
from ..scheduling import _job_id, reload_jobs, scheduler

router = APIRouter()


class RouteIn(BaseModel):
    name: str | None = None
    mode: str = "holiday"
    direction: str = "home"
    from_: str = Field(..., alias="from")
    to: str
    trains: list[str] = Field(..., min_length=1)
    start_at: str | None = None
    lead_minutes: int = 5
    seats: list[str] = Field(default_factory=lambda: ["二等座"])
    choose_seats: str = ""
    passengers: list[str] = Field(default_factory=list)
    use_candidate: bool = False
    duration_days: int | None = None
    expires_at: str | None = None
    enabled: bool = True
    schedule: dict[str, str] | None = None
    duration_preset: str | None = None

    class Config:
        populate_by_name = True


class EnabledIn(BaseModel):
    enabled: bool


@router.get("/api/routes")
def api_list_routes(user_id: str = Depends(get_current_user)):
    out = []
    for r in rs.list_routes(user_id):
        item = dict(r)
        item["cron"] = rs.cron_for(r)
        item["next_run"] = None
        job = scheduler.get_job(_job_id(user_id, r["name"]))
        if job and job.next_run_time:
            item["next_run"] = job.next_run_time.isoformat()
        item["next_target_date"] = next_target_date(user_id, r)
        out.append(item)
    return out


@router.post("/api/routes")
def api_upsert_route(route: RouteIn, user_id: str = Depends(get_current_user)):
    payload = route.model_dump(by_alias=True, exclude_none=False)
    duration_preset = payload.pop("duration_preset", None)
    previous = rs.get_route(user_id, payload["name"]) if payload.get("name") else None
    if payload["mode"] == "oneshot":
        try:
            target = date.fromisoformat(payload["expires_at"] or "")
        except ValueError:
            raise HTTPException(400, "临时任务必须填写有效的乘车日期") from None
        same_target = (previous and previous.get("mode") == "oneshot"
                       and previous.get("expires_at") == target.isoformat())
        if same_target and rs.oneshot_finished({"mode": "oneshot", "expires_at": target.isoformat()}):
            payload["enabled"] = False
        if not same_target and target < presale.latest_sale_date():
            raise HTTPException(400, f"乘车日期已过自动抢票时间，请选择至少 {presale.advance_days()} 天后的日期")
        if not same_target:
            try:
                start_at = payload["start_at"] or sale_time.resolve_start_at(payload["from"])
                sale_at = datetime.fromisoformat(f"{target - timedelta(days=presale.advance_days())}T{start_at}")
                sale_at -= timedelta(minutes=payload["lead_minutes"])
            except ValueError:
                raise HTTPException(400, "无法确定这趟车的起售时间") from None
            if sale_at <= datetime.now():
                raise HTTPException(400, "这一天的自动抢票时间已过，请选择更晚的乘车日期")
    try:
        saved = rs.upsert_route(user_id, payload)
    except rs.StoreError as e:
        raise HTTPException(400, str(e)) from e
    try:
        if saved["mode"] == "oneshot":
            cal_ov.set_oneshot_date(user_id, saved["expires_at"], saved["name"])
        elif previous and previous.get("mode") == "oneshot":
            cal_ov.drop_for_route(user_id, saved["name"])
    except Exception:
        if previous:
            rs.upsert_route(user_id, previous)
        else:
            rs.delete_route(user_id, saved["name"])
        raise
    if saved.get("passengers"):
        preferences.set_last_passengers(user_id, saved["passengers"])
    preferences.set_last_form(user_id, {
        "mode": saved.get("mode"),
        "direction": saved.get("direction"),
        "from": saved.get("from"),
        "to": saved.get("to"),
        "trains": saved.get("trains"),
        "lead_minutes": saved.get("lead_minutes"),
        "seats": saved.get("seats"),
        "choose_seats": saved.get("choose_seats"),
        "use_candidate": saved.get("use_candidate"),
        "duration_preset": duration_preset,
        "enabled": saved.get("enabled"),
    })
    reload_jobs(user_id)
    return {"ok": True, "route": saved, "cron": rs.cron_for(saved)}


@router.get("/api/preferences")
def api_preferences(user_id: str = Depends(get_current_user)):
    return preferences.get_all(user_id)


@router.patch("/api/routes/{name}/enabled")
def api_toggle_enabled(
    name: str, body: EnabledIn,
    user_id: str = Depends(get_current_user),
):
    try:
        r = rs.set_enabled(user_id, name, body.enabled)
    except rs.StoreError as e:
        raise HTTPException(400, str(e)) from e
    if not r:
        raise HTTPException(404, "未找到")
    reload_jobs(user_id)
    return {"ok": True, "enabled": r["enabled"]}


@router.delete("/api/routes/{name}")
def api_delete_route(name: str, user_id: str = Depends(get_current_user)):
    if not rs.delete_route(user_id, name):
        raise HTTPException(404, "未找到")
    cal_ov.drop_for_route(user_id, name)
    reload_jobs(user_id)
    return {"ok": True}


@router.post("/api/routes/{name}/run")
def api_run_route(
    name: str, dry_run: bool | None = None, start_now: bool = False,
    user_id: str = Depends(get_current_user),
):
    route = rs.get_route(user_id, name)
    if not route:
        raise HTTPException(404, "未找到任务")
    if rs.oneshot_finished(route):
        raise HTTPException(400, "临时任务的起售日已结束，请编辑或新建任务并选择新的乘车日期")
    threading.Thread(
        target=run_route,
        args=[user_id, name],
        kwargs={"dry_run": dry_run, "start_now": start_now},
        daemon=True,
    ).start()
    return {"ok": True, "started_at": datetime.now().isoformat()}


def _default_candidate_target_date(user_id: str, route: dict) -> str | None:
    """当当天起售时刻刚过、用户手动补发候补时，优先检查今天对应的可售目标日，再回退到下一个起售日。"""
    from ..grab_runner import scheduled_skip_reason
    if route.get("mode") == "oneshot" and route.get("expires_at"):
        try:
            dt = date.fromisoformat(route["expires_at"])
            if date.today() <= dt <= presale.latest_sale_date():
                return dt.isoformat()
        except ValueError:
            pass
    today = date.today()
    latest = presale.latest_sale_date()
    try:
        if scheduled_skip_reason(user_id, route, latest, today) is None:
            return latest.isoformat()
    except NotImplementedError:
        pass
    return next_target_date(user_id, route)


@router.post("/api/routes/{name}/candidate")
def api_try_candidate(
    name: str, target_date: str | None = None, dry_run: bool = True,
    user_id: str = Depends(get_current_user),
):
    from datetime import datetime as _dt
    from .. import candidate_history, candidate_purchase
    from ..routes_store import get_route
    route = get_route(user_id, name)
    if not route:
        raise HTTPException(404, f"route 不存在: {name}")
    if target_date:
        try:
            td = date.fromisoformat(target_date).isoformat()
        except ValueError:
            raise HTTPException(400, "target_date 格式无效，请传 YYYY-MM-DD") from None
    else:
        td = _default_candidate_target_date(user_id, route)
    if not td:
        raise HTTPException(400, "无法推断 target_date，请显式传 ?target_date=YYYY-MM-DD")
    started_at = _dt.now().isoformat(timespec="seconds")
    exception_repr: str | None = None
    result: dict
    try:
        result = candidate_purchase.try_book_for_route(user_id, route, td, dry_run=dry_run)
    except Exception as e:
        exception_repr = repr(e)
        result = {"ok": False, "step": "exception", "msg": exception_repr}
    finally:
        try:
            candidate_history.record(
                user_id=user_id, route=route, target_date=td,
                started_at=started_at,
                finished_at=_dt.now().isoformat(timespec="seconds"),
                result=result,
                trigger=("manual_dry_run" if dry_run else "manual"),
                dry_run=dry_run, exception=exception_repr,
            )
        except Exception:
            pass
    if exception_repr is not None:
        raise HTTPException(500, "候补提交执行异常，请查看服务日志")
    return result
