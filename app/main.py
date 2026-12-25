"""FastAPI 主入口 + apscheduler 调度（多租户）。

启动一个 uvicorn 进程同时承担：
  1. REST API + 静态文件（前端 SPA）
  2. apscheduler 定时调度（替代 supercronic）
  3. 首次启动数据迁移（老路径文件 → 多租户目录、老邀请码 → 白名单）
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import access_gate
from . import booking_session
from . import config as cfg
from . import migration
from . import whitelist_store
from . import sale_time as st
from .routers import auth as r_auth
from .routers import holiday as r_holiday
from .routers import login as r_login
from .routers import notify as r_notify
from .routers import orders as r_orders
from .routers import routes as r_routes
from .scheduling import (
    reload_jobs, scheduler, start_auto_refresh,
    start_calendar_update, start_jingjin_catalog_refresh, start_login_renotify_check,
    start_route_expiry_check, start_oneshot_expiry_check, start_scan_pending_gc,
    start_startup_login_check, start_sale_alert_check, check_sale_alerts,
)

logging.basicConfig(level=cfg.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("train")

st.set_cache_file(cfg.SALE_TIME_OVERRIDES, cfg.SALE_TIME_OFFICIAL_FILE)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 基础目录
    cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
    cfg.USERS_DIR.mkdir(parents=True, exist_ok=True)
    cfg.RUNTIME_USERS_DIR.mkdir(parents=True, exist_ok=True)
    cfg.LOG_USERS_DIR.mkdir(parents=True, exist_ok=True)

    # 一次性迁移：老路径文件 → data/users/<uid>/，老邀请码 bound_user_name → whitelist
    mig = migration.run_all_migrations()
    if mig.get("did_anything"):
        log.info(
            "数据迁移完成：legacy_files=%s whitelist_users=%d session_idle_migrated=%s",
            mig.get("legacy_migrated"),
            mig.get("whitelist_migrated", 0),
            mig.get("session_idle_migrated"),
        )

    if not scheduler.running:
        scheduler.start()
    # 临时任务过了起售日会在 reload_jobs 中自动停用；先补查停机期间的漏跑。
    check_sale_alerts(missed_only=True)
    reload_jobs()  # 全量加载所有 user 的 routes
    start_sale_alert_check()
    start_auto_refresh()
    start_jingjin_catalog_refresh()
    start_route_expiry_check()
    start_oneshot_expiry_check()
    start_calendar_update()
    start_startup_login_check()
    start_login_renotify_check()
    start_scan_pending_gc()

    user_count = len(whitelist_store.all_user_ids())
    log.info(
        "启动完成。已加载 %d 个用户的 routes + 普通订单随机间隔 6～9 分钟刷新（待支付每分钟）+"
        " 路线过期巡检（每日 09:00）+ 临时任务结束检查（每日 00:05）+"
        " 来年日历自动更新（11 月 30 日 03:30，错过后补更）+"
        " 登录失效重提醒（每日 10:00）+ 车次、开售时间和预售期核对（每日 07:00）",
        user_count,
    )
    try:
        yield
    finally:
        await _graceful_shutdown_scheduler()


def _active_shutdown_blockers() -> tuple[int, list[str]]:
    """返回当前仍在运行中的调度器任务数与活跃抢票用户列表。"""
    running_jobs = 0
    for ex in getattr(scheduler, "_executors", {}).values():
        instances = getattr(ex, "_instances", None)
        if isinstance(instances, dict):
            running_jobs += sum(int(v) for v in instances.values() if v)
    active_bookings: list[str] = []
    try:
        user_ids = whitelist_store.all_user_ids()
    except Exception:
        user_ids = []
    for uid in user_ids:
        try:
            if booking_session.is_booking_active(uid):
                active_bookings.append(uid)
        except Exception:
            continue
    return running_jobs, active_bookings


async def _graceful_shutdown_scheduler(grace_seconds: float | None = None) -> None:
    """先暂停新任务调度，再给在途任务/抢票留出有界宽限期，最后停止调度器。"""
    if not getattr(scheduler, "running", False):
        return
    if grace_seconds is None:
        raw = os.environ.get("SHUTDOWN_GRACE_SECONDS", "8").strip()
        try:
            grace_seconds = max(0.0, float(raw))
        except ValueError:
            grace_seconds = 8.0
    try:
        scheduler.pause()
    except Exception:
        pass

    running_jobs, active_bookings = _active_shutdown_blockers()
    if (running_jobs > 0 or active_bookings) and grace_seconds > 0:
        log.info(
            "收到停机信号，等待在途任务结束（最多 %.1fs；running_jobs=%d active_bookings=%s）",
            grace_seconds, running_jobs, active_bookings or "[]",
        )
        deadline = time.monotonic() + grace_seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(0.2)
            running_jobs, active_bookings = _active_shutdown_blockers()
            if running_jobs == 0 and not active_bookings:
                log.info("在途任务已全部结束，安全关闭调度器")
                break
        else:
            log.warning(
                "停机宽限期 %.1fs 已到，仍有未结束任务（running_jobs=%d active_bookings=%s），继续关闭调度器",
                grace_seconds, running_jobs, active_bookings or "[]",
            )

    try:
        scheduler.shutdown(wait=False)
    except Exception:
        log.warning("关闭调度器时发生异常", exc_info=True)


_docs_enabled = not access_gate.is_enabled()
app = FastAPI(
    title="京津通",
    version="0.8.35",
    lifespan=lifespan,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)

_default_origins = [
    "http://localhost:12306",
    "http://127.0.0.1:12306",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
]
_extra = [o.strip() for o in os.environ.get("ALLOW_ORIGINS", "").split(",") if o.strip() and o.strip() != "*"]
_allowed_origins = set(_default_origins + _extra)
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(_allowed_origins),
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=True,
)


@app.middleware("http")
async def csrf_origin_guard(request: Request, call_next):
    """对带浏览器会话/口令 Cookie 的写请求及口令登录接口校验同源 Origin，并附加基础安全响应头。"""
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.url.path.startswith("/api/"):
        has_cookie = bool(
            request.cookies.get("session_id")
            or request.cookies.get("scan_temp_id")
            or request.cookies.get(access_gate.GATE_COOKIE)
        )
        if has_cookie or request.url.path == "/api/gate/login":
            origin = (request.headers.get("origin") or "").strip().rstrip("/")
            sec_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
            if origin and origin != "null":
                host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
                same_host_origins = {f"http://{host}", f"https://{host}"} if host else set()
                if origin not in _allowed_origins and origin not in same_host_origins:
                    return access_gate.apply_security_headers(
                        JSONResponse({"detail": "跨源写请求被拒绝"}, status_code=403)
                    )
            elif origin == "null" or sec_site == "cross-site":
                return access_gate.apply_security_headers(
                    JSONResponse({"detail": "跨站写请求被拒绝"}, status_code=403)
                )
    response = await call_next(request)
    return access_gate.apply_security_headers(response)


# 最外层独立访问口令锁：必须最后注册（FastAPI/Starlette LIFO 包装），确保任何请求最先经过此处拦截。
@app.middleware("http")
async def remote_access_gate(request: Request, call_next):
    return await access_gate.remote_access_gate_middleware(request, call_next)


@app.get("/api/health")
async def health():
    return {"ok": True, "time": datetime.now().isoformat(), "tz": "Asia/Shanghai"}


# 注册各 router
app.include_router(access_gate.router)    # 外层口令锁页面与接口：/gate、/api/gate/*
app.include_router(r_auth.router)         # 公开端点：/api/auth/*
app.include_router(r_routes.router)
app.include_router(r_login.router)
app.include_router(r_orders.router)
app.include_router(r_holiday.router)
app.include_router(r_notify.router)


# 静态前端（最后挂，避免覆盖 /api/*）
STATIC_DIR = Path(__file__).parent / "static"
if STATIC_DIR.exists():
    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
