"""apscheduler 调度封装（多租户）。

main.lifespan 启动时调 start()；任何对路线 CRUD 的 router 改动后调 reload_jobs(user_id)。

job_id 格式：
  - per-route 抢票：`route::<user_id>::<route_name>`
  - 全局后台任务：`orders_auto_refresh` / `route_expiry_check` /
    `oneshot_expiry_check` / `calendar_version_check`
"""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime, timedelta
from typing import Optional

from apscheduler.events import EVENT_JOB_ERROR
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from . import booking_session
from . import config as cfg
from . import grab_runner
from . import grab_history
from . import jingjin_catalog
from . import login_service
from . import notifier
from . import order_history
from . import presale
from . import route_expiry
from . import route_watch
from . import routes_store as rs
from . import sale_time
from . import sessions_store
from . import version_check
from . import whitelist_store
from .grab_runner import run_route
from .store import JSONStore

log = logging.getLogger("train")

JOB_PREFIX = "route::"

# 登录失效且尚未恢复时，按天提醒用户重新登录。
# 规则：失效持续满 MIN_AGE 才开始重推；且距上一条登录失效通知（mark_business_failed 的
# 首次告警或上一条重提醒）至少隔 INTERVAL 才再推，保证每天最多一条、容器重启当天也不重复。
LOGIN_RENOTIFY_MIN_AGE = timedelta(hours=24)
LOGIN_RENOTIFY_INTERVAL = timedelta(hours=20)
SALE_PRECHECK_STEPS = (60, 15, 5)
SALE_PRECHECK_WINDOW = timedelta(minutes=SALE_PRECHECK_STEPS[0])
SALE_MISSED_GRACE = timedelta(minutes=5)

_sale_alert_stores: dict[str, JSONStore] = {}
_sale_alert_stores_lock = threading.Lock()
_reload_lock = threading.RLock()


def _sale_alert_store(user_id: str) -> JSONStore:
    path = cfg.user_sale_alert_file(user_id)
    with _sale_alert_stores_lock:
        store = _sale_alert_stores.get(user_id)
        if store is None or store.path != path:
            store = JSONStore(path, default={"planned": [], "checked": [], "missed": []})
            _sale_alert_stores[user_id] = store
        return store

scheduler = AsyncIOScheduler(
    executors={"default": ThreadPoolExecutor(32)},
    timezone="Asia/Shanghai",
)


def _job_id(user_id: str, route_name: str) -> str:
    return f"{JOB_PREFIX}{user_id}::{route_name}"


def _parse_job_id(job_id: str) -> Optional[tuple[str, str]]:
    if not job_id.startswith(JOB_PREFIX):
        return None
    rest = job_id[len(JOB_PREFIX):]
    parts = rest.split("::", 1)
    if len(parts) != 2:
        return None
    return parts[0], parts[1]


def _schedule_one(user_id: str, route: dict) -> None:
    if not route.get("enabled", True):
        return
    cron_expr = rs.cron_for(route)
    minute, hour, dom, mon, _dow = cron_expr.split()
    trig = CronTrigger(
        minute=minute, hour=hour, day=dom, month=mon,
        timezone="Asia/Shanghai",
    )
    scheduler.add_job(
        run_route,
        trigger=trig,
        args=[user_id, route["name"]],
        id=_job_id(user_id, route["name"]),
        replace_existing=True,
        misfire_grace_time=120,
    )
    log.info("scheduled user=%s route=%s cron=%r", user_id, route["name"], cron_expr)


def reload_jobs(user_id: Optional[str] = None) -> None:
    """重建调度（持锁串行，防多线程并发增删 job 互相覆盖）。

    - user_id=None：全量。先清掉所有 route::* job，再按所有 user 加载
    - user_id 指定：只清掉该 user 的 job 重建（其他 user 保持不变）
    """
    with _reload_lock:
        if user_id is None:
            for j in scheduler.get_jobs():
                if j.id.startswith(JOB_PREFIX):
                    j.remove()
            for uid in whitelist_store.all_user_ids():
                ended = rs.expire_oneshot_routes(uid)
                if ended:
                    log.info("临时任务已结束 user=%s routes=%s", uid, ended)
                for r in rs.list_routes(uid):
                    _schedule_one(uid, r)
        else:
            prefix = f"{JOB_PREFIX}{user_id}::"
            for j in scheduler.get_jobs():
                if j.id.startswith(prefix):
                    j.remove()
            ended = rs.expire_oneshot_routes(user_id)
            if ended:
                log.info("临时任务已结束 user=%s routes=%s", user_id, ended)
            entry = whitelist_store.get_by_user_id(user_id)
            if not entry or entry.get("disabled") or entry.get("identity_kind") != "username":
                return
            for r in rs.list_routes(user_id):
                _schedule_one(user_id, r)


def _on_job_error(event) -> None:
    """run_route 内部已处理失败/异常并写历史 + 通知；这里兜底捕获未处理异常。"""
    try:
        if event.job_id and event.job_id.startswith(JOB_PREFIX):
            parsed = _parse_job_id(event.job_id)
            if parsed:
                user_id, name = parsed
                err = repr(event.exception) if event.exception else "未知异常"
                notifier.push(
                    user_id, "error",
                    f"⚠️ 调度器异常 · {name}",
                    f"路线 {name} 任务运行抛出未处理异常：{err}\n请检查容器日志。",
                )
        elif event.job_id == "orders_auto_refresh":
            notifier.push_to_owner(
                "error",
                "⚠️ 订单自动刷新异常",
                f"orders_auto_refresh 任务抛出未处理异常：{repr(event.exception)}",
            )
        elif event.job_id == "route_expiry_check":
            notifier.push_to_owner(
                "error",
                "⚠️ 路线过期检查异常",
                f"route_expiry_check 任务抛出未处理异常：{repr(event.exception)}",
            )
        elif event.job_id == "oneshot_expiry_check":
            notifier.push_to_owner(
                "error",
                "⚠️ 临时任务结束检查异常",
                f"oneshot_expiry_check 任务抛出未处理异常：{repr(event.exception)}",
            )
        elif event.job_id == "calendar_version_check":
            notifier.push_to_owner(
                "error",
                "⚠️ 放假和补班日历更新异常",
                f"自动更新遇到错误：{event.exception}",
            )
        elif event.job_id == "login_renotify_check":
            notifier.push_to_owner(
                "error",
                "⚠️ 登录失效重提醒异常",
                f"login_renotify_check 任务抛出未处理异常：{repr(event.exception)}",
            )
        elif event.job_id and event.job_id.startswith("jingjin_catalog_refresh"):
            notifier.push_to_owner(
                "error",
                "⚠️ 车次或开售时间刷新失败",
                f"本次早间更新有项目未完成，失败项目沿用上次数据：{event.exception}",
            )
        elif event.job_id == "sale_watch_check":
            notifier.push_to_owner(
                "error", "⚠️ 抢票提醒检查异常",
                f"开售前和漏跑检查未完成：{repr(event.exception)}",
            )
    except Exception:
        log.warning("scheduler error 兜底通知失败", exc_info=True)


scheduler.add_listener(_on_job_error, EVENT_JOB_ERROR)


def start_auto_refresh() -> None:
    """每分钟检查待支付订单，普通检查按账号随机间隔 6～9 分钟执行。"""
    scheduler.add_job(
        order_history.auto_refresh_due,
        trigger=CronTrigger(minute="*", timezone="Asia/Shanghai"),
        id="orders_auto_refresh",
        replace_existing=True,
        misfire_grace_time=120,
        next_run_time=datetime.now() + timedelta(seconds=10),
    )


def _planned_run_at(route: dict, sale_day: date) -> datetime:
    start_at = route.get("start_at") or "00:00:00"
    fmt = "%H:%M:%S" if len(start_at) == 8 else "%H:%M"
    sale_dt = datetime.combine(sale_day, datetime.strptime(start_at, fmt).time())
    return sale_dt - timedelta(minutes=int(route.get("lead_minutes", 5)))


def _sale_precheck_key(now: datetime, planned: datetime, key: str, checked: set[str]) -> Optional[str]:
    remaining = planned - now
    if not timedelta(0) < remaining <= SALE_PRECHECK_WINDOW:
        return None
    minutes = next(m for m in reversed(SALE_PRECHECK_STEPS) if remaining <= timedelta(minutes=m))
    check_key = f"{key}::before-{minutes}m"
    # 旧记录只表示一小时前已经查过，后面的两次仍要检查。
    if check_key in checked or (minutes == 60 and key in checked):
        return None
    return check_key


def check_sale_alerts(now: Optional[datetime] = None, *, missed_only: bool = False) -> None:
    """开售前查登录和定时安排；开售后核对是否真的留下了执行记录。"""
    now = now or datetime.now()
    for uid in whitelist_store.all_user_ids():
        try:
            routes = rs.list_routes(uid)
            store = _sale_alert_store(uid)
            with store.lock:
                state = store.read()
                planned_keys = set(state.get("planned") or [])
                checked = set(state.get("checked") or [])
                missed = set(state.get("missed") or [])
                upcoming: list[tuple[dict, date, datetime, str, Optional[str]]] = []
                for sale_day in (now.date() - timedelta(days=1), now.date(),
                                 now.date() + timedelta(days=1)):
                    target = sale_day + timedelta(days=presale.advance_days())
                    for route in routes:
                        planned = _planned_run_at(route, sale_day)
                        key = f"{sale_day.isoformat()}::{route['name']}"
                        check_key = (_sale_precheck_key(now, planned, key, checked)
                                     if not missed_only and sale_day == now.date() else None)
                        in_precheck = check_key is not None
                        if not route.get("enabled", True):
                            if in_precheck and key in planned_keys:
                                try:
                                    reason_if_enabled = grab_runner.scheduled_skip_reason(
                                        uid, {**route, "enabled": True}, target, sale_day,
                                    )
                                except NotImplementedError:
                                    reason_if_enabled = "日期无法确认"
                                if reason_if_enabled is None:
                                    upcoming.append((route, target, planned, check_key, "任务已停用"))
                            continue
                        try:
                            skip_reason = grab_runner.scheduled_skip_reason(uid, route, target, sale_day)
                            if skip_reason:
                                if in_precheck and key in planned_keys and "过期" in skip_reason:
                                    upcoming.append((route, target, planned, check_key, "任务已过期"))
                                continue
                        except NotImplementedError:
                            continue
                        if now < planned:
                            planned_keys.add(key)
                        if sale_day > now.date():
                            continue
                        if in_precheck:
                            upcoming.append((route, target, planned, check_key, None))
                        if (key not in planned_keys or now < planned + SALE_MISSED_GRACE
                                or key in missed):
                            continue
                        if sale_day == now.date() and grab_runner.is_route_running(uid, route["name"]):
                            continue
                        entries = grab_history.list_in_range(
                            uid, target.isoformat(), target.isoformat(), include_dry_run=False,
                        )
                        if any(e.get("route_name") == route["name"] for e in entries):
                            continue
                        sent = notifier.push(
                            uid, "error",
                            f"🚨 计划抢票未执行 · {route['name']}",
                            f"乘车日期：{target.isoformat()}\n原定运行：{planned:%Y-%m-%d %H:%M}"
                            "\n没有找到这次真实抢票的执行记录，请检查任务与容器日志。",
                        )
                        if notifier.was_accepted(sent) or notifier.skip_reason(uid, "error") is not None:
                            missed.add(key)

                if upcoming:
                    names = "、".join(r["name"] for r, _, _, _, _ in upcoming)
                    target = upcoming[0][1]
                    missing_jobs = [r["name"] for r, _, _, _, issue in upcoming
                                    if issue is None and scheduler.get_job(_job_id(uid, r["name"])) is None]
                    problems = [f"{r['name']}：{issue}" for r, _, _, _, issue in upcoming if issue]
                    if missing_jobs:
                        problems.append(f"未找到定时安排：{'、'.join(missing_jobs)}")
                    has_active_upcoming = any(issue is None for _, _, _, _, issue in upcoming)
                    if has_active_upcoming:
                        # 同账号已有抢票子进程正在运行时，不在父进程并发探测 12306，避免冲掉会话凭证。
                        if booking_session.is_booking_active(uid):
                            ok, reason = True, None
                        else:
                            ok, reason = login_service.check_session_live(uid)
                    else:
                        ok, reason = True, None
                    if not ok:
                        labels = {
                            "no_cookies": "还没有扫码登录",
                            "logged_out": "12306 登录已失效",
                            "network": "网络异常，无法确认登录",
                            "verification": "12306 返回异常，无法确认登录",
                        }
                        problems.append(labels.get(reason, "无法确认登录"))
                    if has_active_upcoming:
                        order_issue = order_history.order_refresh_issue(uid)
                        if order_issue:
                            problems.append(order_issue)
                    handled = True
                    if problems:
                        link_suffix = notifier.web_ui_link_suffix() if not ok else ""
                        sent = notifier.push(
                            uid, "error", "🚨 开售前需要处理",
                            f"乘车日期：{target.isoformat()}\n任务：{names}\n"
                            + "\n".join(problems)
                            + "\n请在开售前检查并处理，否则可能无法抢票。"
                            + link_suffix,
                        )
                        handled = (notifier.was_accepted(sent)
                                   or notifier.skip_reason(uid, "error") is not None)
                    if handled:
                        checked.update(key for _, _, _, key, _ in upcoming)

                cutoff = (now.date() - timedelta(days=3)).isoformat()
                next_state = {
                    "planned": sorted(k for k in planned_keys if k[:10] >= cutoff),
                    "checked": sorted(k for k in checked if k[:10] >= cutoff),
                    "missed": sorted(k for k in missed if k[:10] >= cutoff),
                }
                if next_state != state:
                    store.write(next_state)
        except Exception:
            log.warning("开售前或漏跑检查失败 user=%s", uid, exc_info=True)


def start_sale_alert_check() -> None:
    scheduler.add_job(
        check_sale_alerts,
        trigger=CronTrigger(minute="*/5", timezone="Asia/Shanghai"),
        id="sale_watch_check",
        replace_existing=True,
        misfire_grace_time=120,
        next_run_time=datetime.now() + timedelta(seconds=30),
    )


def _route_expired(route: dict, today: date) -> bool:
    if rs.oneshot_finished(route, today):
        return True
    exp = route.get("expires_at")
    if exp:
        try:
            if date.fromisoformat(str(exp)) < today:
                return True
        except ValueError:
            pass
    return False


def refresh_sale_times_and_routes() -> dict:
    """刷新官方开售时间，并调整仍跟随原车站时间的路线（跳过已停用或已过期路线）。"""
    beijing, tianjin = jingjin_catalog.station_lists()
    stations = set(beijing + tianjin)
    today = date.today()
    for user_id in whitelist_store.all_user_ids():
        for r in rs.list_routes(user_id):
            if not r.get("enabled", True) or _route_expired(r, today):
                continue
            if r.get("from"):
                stations.add(r["from"])
    result = sale_time.update_from_12306(stations)
    updated = rs.sync_station_sale_times(result["changed"])
    for user_id in updated:
        reload_jobs(user_id)
    return {**result, "updated_routes": updated}


def refresh_morning_ticket_data(*, only_needed: bool = False) -> dict:
    """公开数据与已配置路线分别更新；一项失败仍继续尝试其他项。only_needed=True 时仅补刷当天未成功的模块。"""
    result: dict = {}
    errors: list[str] = []
    if not only_needed or presale.needs_refresh():
        try:
            result["presale"] = presale.refresh()
            if result["presale"]["changed"]:
                old = result["presale"]["previous_days"] + 1
                new = result["presale"]["advance_days"] + 1
                for user_id in whitelist_store.all_user_ids():
                    notifier.push(user_id, "train_update", "⚠️ 12306 预售期已变化",
                                  f"预售期由 {old} 天改为 {new} 天（含当天）。抢票目标日期已按新结果计算，请核对临时任务。")
                reload_jobs()
        except Exception as exc:
            log.warning("早间预售期更新失败", exc_info=True)
            errors.append(f"预售期：{exc}")
    if not only_needed or jingjin_catalog.needs_refresh():
        try:
            result["trains"] = jingjin_catalog.refresh()
        except Exception as exc:
            log.warning("早间车次更新失败", exc_info=True)
            errors.append(f"车次：{exc}")
    if not only_needed or sale_time.needs_refresh():
        try:
            result["sale_times"] = refresh_sale_times_and_routes()
        except Exception as exc:
            log.warning("早间开售时间更新失败", exc_info=True)
            errors.append(f"开售时间：{exc}")
    if not only_needed or route_watch.needs_refresh():
        try:
            result["routes"] = route_watch.refresh()
        except Exception as exc:
            log.warning("早间目标车次核对失败", exc_info=True)
            errors.append(f"目标车次：{exc}")
    if errors:
        raise RuntimeError("；".join(errors))
    return result


def refresh_morning_ticket_data_retry() -> dict:
    """早间有界重试（07:30 / 08:30）：仅补刷当天仍 needs_refresh() 的模块。"""
    return refresh_morning_ticket_data(only_needed=True)


def start_jingjin_catalog_refresh() -> None:
    """每天 07:00 更新公开信息并核对目标车次；07:30 与 08:30 仅对未完成模块有界补刷；缺当天结果时启动后补一次。"""
    for hour, minute, job_id in (
        (7, 30, "jingjin_catalog_refresh_retry_0730"),
        (8, 30, "jingjin_catalog_refresh_retry_0830"),
    ):
        scheduler.add_job(
            refresh_morning_ticket_data_retry,
            trigger=CronTrigger(hour=hour, minute=minute, timezone="Asia/Shanghai"),
            id=job_id,
            replace_existing=True,
            misfire_grace_time=1800,
        )
    startup_run = (
        {"next_run_time": datetime.now() + timedelta(seconds=30)}
        if (presale.needs_refresh() or jingjin_catalog.needs_refresh()
            or sale_time.needs_refresh() or route_watch.needs_refresh()) else {}
    )
    scheduler.add_job(
        refresh_morning_ticket_data,
        trigger=CronTrigger(hour=7, minute=0, timezone="Asia/Shanghai"),
        id="jingjin_catalog_refresh",
        replace_existing=True,
        misfire_grace_time=3600,
        **startup_run,
    )


def start_route_expiry_check() -> None:
    """路线过期预警：每天 09:00 跑一次（迭代所有 user）。"""
    scheduler.add_job(
        route_expiry.check_all,
        trigger=CronTrigger(hour=9, minute=0, timezone="Asia/Shanghai"),
        id="route_expiry_check",
        replace_existing=True,
        misfire_grace_time=3600,
    )


def expire_oneshot_all(today: date | None = None) -> dict[str, list[str]]:
    """每天过零点后停用已过起售日的临时任务，并移除它们的定时安排。"""
    ended_by_user: dict[str, list[str]] = {}
    for uid in whitelist_store.all_user_ids():
        try:
            ended = rs.expire_oneshot_routes(uid, today)
            if ended:
                ended_by_user[uid] = ended
                reload_jobs(uid)
        except Exception:
            log.warning("临时任务结束检查失败 user=%s", uid, exc_info=True)
    return ended_by_user


def start_oneshot_expiry_check() -> None:
    scheduler.add_job(
        expire_oneshot_all,
        trigger=CronTrigger(hour=0, minute=5, timezone="Asia/Shanghai"),
        id="oneshot_expiry_check",
        replace_existing=True,
        misfire_grace_time=3600,
    )


def start_calendar_update() -> None:
    """启动时补更，此后每天 03:30 唤醒，只有已到期且缺少的年度表才会下载。"""
    at = version_check.UPDATE_AT
    scheduler.add_job(
        version_check.refresh_due_calendars,
        trigger=CronTrigger(hour=at.hour, minute=at.minute, timezone=version_check.CALENDAR_TZ),
        next_run_time=datetime.now(version_check.CALENDAR_TZ),
        id="calendar_version_check",
        replace_existing=True,
        coalesce=True,
        misfire_grace_time=None,
    )


def _parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _renotify_due(
    failed_since: Optional[datetime],
    last_notified: Optional[datetime],
    now: datetime,
) -> bool:
    """该不该再推一条「仍未重新登录」提醒。

    - 失效持续不足 MIN_AGE：不推（给用户一天缓冲，且首次告警刚推过）。
    - 距上一条登录失效通知不足 INTERVAL：不推（每天最多一条 + 重启当天去重）。
    """
    ref = failed_since or last_notified or now
    if now - ref < LOGIN_RENOTIFY_MIN_AGE:
        return False
    if last_notified and now - last_notified < LOGIN_RENOTIFY_INTERVAL:
        return False
    return True


def _humanize_duration(delta: timedelta) -> str:
    secs = max(0, int(delta.total_seconds()))
    days, rem = divmod(secs, 86400)
    hours = rem // 3600
    if days > 0:
        return f"{days} 天 {hours} 小时" if hours else f"{days} 天"
    if hours > 0:
        return f"{hours} 小时"
    return f"{max(1, secs // 60)} 分钟"


def _next_grab_date_for_user(user_id: str) -> Optional[str]:
    """跨该 user 所有启用路线，取最近一个抢票目标日期（ISO 字符串）；无则 None。"""
    best: Optional[str] = None
    for r in rs.list_routes(user_id):
        if not r.get("enabled", True):
            continue
        try:
            d = grab_runner.next_target_date(user_id, r)
        except Exception:
            log.warning("login_renotify 算下一个抢票日失败 user=%s route=%s",
                        user_id, r.get("name"), exc_info=True)
            continue
        if d and (best is None or d < best):
            best = d
    return best


def _login_renotify_all(now: Optional[datetime] = None) -> None:
    """每日巡检：补发待通知的掉线提醒，或在达到间隔后提醒仍未恢复。"""
    now = now or datetime.now()
    for uid in whitelist_store.all_user_ids():
        try:
            st = login_service.business_failed_state(uid)
            if not st:
                continue
            failed_since = _parse_iso(st.get("failed_since"))
            last_notified = _parse_iso(st.get("last_notified_at"))
            already_handled = st["notified"]
            if already_handled and not _renotify_due(failed_since, last_notified, now):
                continue
            dur = now - (failed_since or last_notified or now)
            next_date = _next_grab_date_for_user(uid)
            body = (
                f"12306 登录态仍未恢复，已失效约 {_humanize_duration(dur)}。"
                "这期间所有定时抢票都会被直接跳过。"
            )
            if next_date:
                body += f"\n下一个临近抢票任务：{next_date}"
            else:
                body += "\n当前没有启用中的临近抢票任务。"
            body += "\n请尽快到 Web UI 重新扫码登录。" + notifier.web_ui_link_suffix()
            if login_service.send_logout_notice(
                uid, "⏰ 12306 仍未重新登录", body, repeat=already_handled, now=now,
            ):
                log.info("掉线提醒已获接收 user=%s，下一个抢票日 %s", uid, next_date or "—")
        except Exception:
            log.warning("login_renotify user=%s 失败", uid, exc_info=True)


def _flush_pending_logout_notices(now: Optional[datetime] = None) -> None:
    """每天 08:00 补发夜间免打扰（22:00–08:00）期间暂缓的首次掉线提醒，不触发 12306 轮询。"""
    now = now or datetime.now()
    for uid in whitelist_store.all_user_ids():
        try:
            st = login_service.business_failed_state(uid)
            if not st or st["notified"]:
                continue
            if login_service.flush_pending_logout_notice(uid, now=now):
                log.info("夜间免打扰掉线提醒已在白天补发 user=%s", uid)
        except Exception:
            log.warning("login_dnd_flush user=%s 失败", uid, exc_info=True)


def start_login_renotify_check() -> None:
    """登录失效未恢复提醒：每天 08:00 补发免打扰暂缓首条告警，10:00 跑每日重提醒。"""
    scheduler.add_job(
        _flush_pending_logout_notices,
        trigger=CronTrigger(hour=8, minute=0, timezone="Asia/Shanghai"),
        id="login_dnd_flush",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        _login_renotify_all,
        trigger=CronTrigger(hour=10, minute=0, timezone="Asia/Shanghai"),
        id="login_renotify_check",
        replace_existing=True,
        misfire_grace_time=3600,
    )


def _startup_login_check_all() -> None:
    """启动登录自检：遍历有 cookies 的 user，hit 一次 checkUser，挂了推启动专用通知。"""
    for uid in whitelist_store.all_user_ids():
        if not login_service.session_cookies_path(uid).exists():
            continue
        if booking_session.is_booking_active(uid):
            log.info("启动登录自检 user=%s: 当前正在抢票，跳过本次自检", uid)
            continue
        try:
            with login_service.authed_session(uid) as client:
                ok = login_service.check_session_with_recovery(client, uid)
        except Exception as e:
            log.warning("启动登录自检 user=%s 未完成: %s（未判定掉线）", uid, e)
            continue
        if ok:
            login_service.mark_business_ok(uid)
            log.info("启动登录自检 user=%s: 登录有效", uid)
            continue
        notified = login_service.mark_business_failed(
            uid, "启动自检确认登录失效",
            notice=(
                "🚨 12306 登录失效（webapp 启动自检）",
                "webapp 启动检测到 12306 登录已失效。容器/服务可能刚刚重启过，"
                "session 在停机期间被服务端过期。请尽快到 Web UI 扫码登录，"
                "否则下次定时抢票会直接失败。" + notifier.web_ui_link_suffix(),
            ),
        )
        if notified:
            log.warning("启动登录自检 user=%s: 登录失效，已推送启动专用通知", uid)
        else:
            log.warning("启动登录自检 user=%s: 登录失效（沿用此前已通知记录或免打扰，未重复推送）", uid)


def start_startup_login_check() -> None:
    """启动后 3s 跑一次登录自检（比 auto_refresh@+10s 早，启动专用文案更明确容器刚重启）。"""
    scheduler.add_job(
        _startup_login_check_all,
        trigger="date",
        run_date=datetime.now() + timedelta(seconds=3),
        id="startup_login_check",
        replace_existing=True,
    )


def _gc_scan_pending() -> None:
    """清理匿名扫码留下的临时目录 + login_states 残骸。

    - runtime/users/pending_*/ 目录 mtime > 30 分钟 → rmtree
    - login_service._login_states 里同名 key → forget_state
    """
    import shutil
    from pathlib import Path

    cutoff = datetime.now().timestamp() - 30 * 60
    cleaned = 0
    runtime_dir: Path = cfg.RUNTIME_USERS_DIR
    if runtime_dir.exists():
        for p in runtime_dir.iterdir():
            if not p.is_dir() or not p.name.startswith("pending_"):
                continue
            try:
                if p.stat().st_mtime > cutoff:
                    continue
            except OSError:
                continue
            try:
                shutil.rmtree(p)
                login_service.forget_state(p.name)
                cleaned += 1
            except Exception:
                log.warning("清理扫码临时目录失败 %s", p, exc_info=True)
    if cleaned:
        log.info("scan-pending GC: 清掉 %d 个临时扫码目录", cleaned)
    try:
        purged_sess = sessions_store.purge_expired()
        if purged_sess:
            log.info("sessions GC: 清掉 %d 条过期浏览器会话", purged_sess)
    except Exception:
        log.warning("sessions purge_expired 失败", exc_info=True)
    try:
        log_cutoff = datetime.now().timestamp() - 30 * 86400
        if cfg.LOG_USERS_DIR.exists():
            for log_path in cfg.LOG_USERS_DIR.rglob("*.log"):
                try:
                    if log_path.is_file() and log_path.stat().st_mtime < log_cutoff:
                        log_path.unlink(missing_ok=True)
                except OSError:
                    pass
    except Exception:
        log.warning("抢票日志定期清理失败", exc_info=True)


def start_scan_pending_gc() -> None:
    """每 10 分钟扫一次 runtime/users/pending_*/，清掉超时未完成的扫码痕迹。"""
    scheduler.add_job(
        _gc_scan_pending,
        trigger=CronTrigger(minute="*/10", timezone="Asia/Shanghai"),
        id="scan_pending_gc",
        replace_existing=True,
        misfire_grace_time=300,
        next_run_time=datetime.now() + timedelta(seconds=30),
    )
