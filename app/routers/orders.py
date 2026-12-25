"""12306 历史订单 + 本地抢票历史查询（per-user）。"""
from __future__ import annotations

import re
import logging
from datetime import date as _date, timedelta as _td

import requests

from fastapi import APIRouter, Depends, HTTPException

from .. import candidate_history
from .. import grab_history
from .. import order_history
from .. import login_service
from .. import trip_guard
from ..auth import get_current_user

router = APIRouter()


def _enrich_with_candidate(user_id: str, entries: list[dict]) -> list[dict]:
    """给每条 grab_history entry 附上 candidate 字段（单次构建字典，避免逐行重读磁盘）。"""
    wanted_ids = {e.get("candidate_attempt_id") for e in entries if e.get("candidate_attempt_id")}
    if not wanted_ids:
        return list(entries)
    by_id = {
        a.get("id"): a
        for a in candidate_history.list_all(user_id)
        if a.get("id") in wanted_ids
    }
    out: list[dict] = []
    for e in entries:
        attempt_id = e.get("candidate_attempt_id")
        cand = by_id.get(attempt_id) if attempt_id else None
        if cand:
            label, hint = candidate_history.describe_result(cand)
            cand = {**cand, "status_label": label, "verification_hint": hint}
        out.append({**e, "candidate": cand} if cand else e)
    return out


def _parse_date_window(start: str | None, end: str | None) -> tuple[_date, _date]:
    today = _date.today()
    try:
        if start and end:
            s = _date.fromisoformat(start)
            e = _date.fromisoformat(end)
        elif start:
            s = _date.fromisoformat(start)
            e = today + _td(days=15)
        else:
            s = today - _td(days=180)
            e = today + _td(days=30)
    except ValueError:
        raise HTTPException(400, "起止日期格式无效，请使用 YYYY-MM-DD") from None
    if e < s:
        raise HTTPException(400, "结束日期不能早于开始日期")
    if (e - s).days > 400:
        raise HTTPException(400, "区间最多 400 天")
    return s, e


@router.get("/api/orders/history")
def api_orders_history(
    start: str | None = None, end: str | None = None, force: bool = False,
    cached_only: bool = False,
    user_id: str = Depends(get_current_user),
):
    s, e = _parse_date_window(start, end)
    if cached_only:
        result = order_history.cached_history(user_id, s, e)
        result["trip_checks"] = trip_guard.checks_in_range(user_id, s.isoformat(), e.isoformat())
        return result
    try:
        result = order_history.query_history(user_id, s, e, force=force, merge=True)
        if not result.get("from_cache"):
            trip_guard.refresh_plans(user_id, result)
        result["trip_checks"] = trip_guard.checks_in_range(user_id, s.isoformat(), e.isoformat())
        return result
    except login_service.LoginRequiredError as ex:
        raise HTTPException(401, str(ex))
    except (requests.exceptions.RequestException, OSError, login_service.RailwayResponseError) as exc:
        reason = str(exc) if isinstance(exc, login_service.RailwayResponseError) else type(exc).__name__
        logging.getLogger("train.orders").warning("网页订单查询失败 user=%s：%s", user_id, reason)
        raise HTTPException(502, "12306 网络或接口暂时异常，无法刷新订单，请稍后重试")


@router.get("/api/grab-history")
def api_grab_history(
    start: str | None = None, end: str | None = None,
    include_dry_run: bool = False,
    user_id: str = Depends(get_current_user),
):
    s, e = _parse_date_window(start, end)
    rows = grab_history.list_in_range(
        user_id, s.isoformat(), e.isoformat(), include_dry_run=include_dry_run
    )
    return {"history": _enrich_with_candidate(user_id, rows)}


@router.get("/api/grab-history/by-date/{target_date}")
def api_grab_history_by_date(
    target_date: str,
    user_id: str = Depends(get_current_user),
):
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", target_date):
        raise HTTPException(400, "target_date 必须是 YYYY-MM-DD")
    rows = grab_history.for_date(user_id, target_date, include_dry_run=True)
    return {"history": _enrich_with_candidate(user_id, rows)}
