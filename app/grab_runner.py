"""把一条 route 翻译成 12306FairTicket config 并跑 main.py（per-user）。"""
from __future__ import annotations

import logging
import math
import os
import subprocess
import sys
import threading
import time as time_module
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Optional

from . import calendar_overrides
from . import candidate_history
from . import candidate_purchase
from . import config as cfg
from . import fairticket_config
from . import grab_history
from . import holiday
from . import login_service
from . import notifier
from . import order_history
from . import payment_reminder
from . import presale
from . import whitelist_store
from . import trip_guard
from .routes_store import get_route, oneshot_finished

log = logging.getLogger("train.grab")
LOGIN_CHECK_ATTEMPTS = 3
LOGIN_RETRY_SECONDS = 60
LOGIN_START_MARGIN_SECONDS = 30


# Per-(user, route) 互斥锁
_route_locks: dict[tuple[str, str], threading.Lock] = {}
_route_locks_guard = threading.Lock()


def _get_route_lock(user_id: str, name: str) -> threading.Lock:
    with _route_locks_guard:
        key = (user_id, name)
        lock = _route_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _route_locks[key] = lock
        return lock


def _render_config(
    user_id: str,
    route: dict,
    target_date: str,
    passengers: list[str],
    dry_run: bool,
    start_at: Optional[str] = None,
) -> Path:
    return fairticket_config.render(
        user_id=user_id,
        name=route["name"],
        from_station=route["from"],
        to_station=route["to"],
        train_date=target_date,
        passengers=passengers,
        seats=route.get("seats") or ["二等座"],
        trains=list(route["trains"]),
        only_preferred=True,
        start_at=start_at or route["start_at"],
        auto_submit=not dry_run,
        choose_seats=route.get("choose_seats") or "",
        grab_tunings=True,
        # 定时任务到开售才查余票，立即抢票沿用原来的提前查票时间。
        pre_query_seconds=1.5 if start_at else 0.0,
    )


def resolve_passengers(route: dict, login_only: bool = False, *, user_id: str = "") -> list[str]:
    from . import owner_store
    plist = [p for p in (route.get("passengers") or []) if p]
    if not plist and cfg.PASSENGER_NAME_DEFAULT and (not user_id or not owner_store.is_claimed() or owner_store.is_owner(user_id)):
        plist = [cfg.PASSENGER_NAME_DEFAULT]
    if not plist:
        if login_only:
            return ["TBD"]
        raise RuntimeError(
            "未找到乘车人：请在任务表单里勾选乘车人。"
        )
    return plist


def _skip_result(target_dt: date, reason: str) -> dict:
    return {
        "ok": True, "skipped": True,
        "reason": reason,
        "exit_code": 0, "log_file": None,
        "target_date": target_dt.isoformat(),
    }


def scheduled_skip_reason(user_id: str, route: dict, target_dt: date, sale_day: date) -> Optional[str]:
    """按定时抢票的同一套规则判断某天是否应该执行。"""
    name = route.get("name") or ""
    if not route.get("enabled", True):
        return "任务已停用"
    if oneshot_finished(route, sale_day):
        return "临时任务的起售日已结束"
    exp = route.get("expires_at")
    if exp:
        try:
            if date.fromisoformat(exp) < sale_day:
                return f"任务已于 {exp} 过期"
        except ValueError:
            pass
    override = calendar_overrides.get_for(user_id, target_dt.isoformat(), name)
    if override == "skip":
        return f"{target_dt} 已被日历手动跳过（route={name}）"
    if override == "force":
        return None
    mode = route.get("mode", "holiday")
    if mode == "oneshot":
        return f"{target_dt} 临时任务仅在显式 force 时触发，跳过"
    if mode == "holiday":
        expected = "outbound" if route.get("direction", "home") == "home" else "return"
        if holiday.classify(target_dt) != expected:
            return f"{target_dt} 不是{'回家日' if expected == 'outbound' else '上班日'}"
    elif mode == "daily" and not holiday.is_workday(target_dt):
        return f"{target_dt} 不是工作日（通勤日模式跳过）"
    return None


def is_route_running(user_id: str, name: str) -> bool:
    return _get_route_lock(user_id, name).locked()


def _effective_sale_day(route: dict, now: datetime) -> date:
    """当起售时间在零点刚过、而提前量把触发时间推到了前一晚 23 点多时，归入次日起售日。"""
    start_at = route.get("start_at") or ""
    lead = int(route.get("lead_minutes") or 0)
    try:
        sale_h, sale_m = int(start_at[:2]), int(start_at[3:5])
    except (ValueError, IndexError):
        return now.date()
    sale_mins = sale_h * 60 + sale_m
    if lead > sale_mins and now.hour * 60 + now.minute >= 1440 + sale_mins - lead - 5:
        return now.date() + timedelta(days=1)
    return now.date()


def has_active_or_imminent_route(user_id: str, now: Optional[datetime] = None, *, within_minutes: int = 45) -> bool:
    """判断用户当前是否有正在运行或即将启动的抢票任务（用于夜间停查避让）。"""
    with _route_locks_guard:
        if any(uid == user_id and lk.locked() for (uid, _), lk in _route_locks.items()):
            return True
    from . import routes_store as rs
    now = now or datetime.now()
    for route in rs.list_routes(user_id):
        if not route.get("enabled", True):
            continue
        start_at = route.get("start_at") or ""
        try:
            sale_t = time.fromisoformat(start_at if len(start_at) == 8 else f"{start_at}:00")
        except ValueError:
            continue
        lead = int(route.get("lead_minutes") or 0)
        for day_offset in (0, 1):
            sale_day = now.date() + timedelta(days=day_offset)
            run_at = datetime.combine(sale_day, sale_t) - timedelta(minutes=lead)
            if not (now - timedelta(minutes=30) <= run_at <= now + timedelta(minutes=within_minutes)):
                continue
            target_dt = sale_day + timedelta(days=presale.advance_days())
            try:
                if scheduled_skip_reason(user_id, route, target_dt, sale_day) is None:
                    return True
            except NotImplementedError:
                return True
    return False


def next_target_date(user_id: str, route: dict, max_lookahead: int = 30) -> Optional[str]:
    if not route.get("enabled", True):
        return None

    start_at = route.get("start_at") or "00:00:00"
    exp_dt: Optional[date] = None
    exp = route.get("expires_at")
    if exp:
        try:
            exp_dt = date.fromisoformat(exp)
        except ValueError:
            exp_dt = None

    try:
        sale_h, sale_m = int(start_at[:2]), int(start_at[3:5])
    except (ValueError, IndexError):
        sale_h, sale_m = 0, 0
    today = date.today()
    sale_today = datetime.combine(today, time(sale_h, sale_m))
    first_sale_day = today if datetime.now() < sale_today else today + timedelta(days=1)

    for offset in range(0, max_lookahead):
        sale_day = first_sale_day + timedelta(days=offset)
        target_dt = sale_day + timedelta(days=presale.advance_days())
        if exp_dt and sale_day > exp_dt:
            return None
        try:
            if scheduled_skip_reason(user_id, route, target_dt, sale_day):
                continue
        except NotImplementedError:
            continue
        return target_dt.isoformat()
    return None


def run_route(
    user_id: str,
    name: str,
    *,
    dry_run: Optional[bool] = None,
    start_now: bool = False,
    login_only: bool = False,
) -> dict:
    """同步执行一条 route，返回 {ok, exit_code, log_file}（per-user）。"""
    route = get_route(user_id, name)
    if not route:
        raise RuntimeError(f"route 不存在 user={user_id}: {name}")
    if oneshot_finished(route):
        return _skip_result(presale.latest_sale_date(), "临时任务的起售日已结束")

    entry = whitelist_store.get_by_user_id(user_id)
    if not entry or entry.get("disabled"):
        return _skip_result(presale.latest_sale_date(), "用户已被禁用或删除，跳过抢票")
    if entry.get("identity_kind") != "username":
        return _skip_result(presale.latest_sale_date(), "旧账号归属尚未核实，暂停抢票，请管理员恢复原用户")

    if dry_run is None:
        dry_run = cfg.DRY_RUN_DEFAULT

    now = datetime.now()
    sale_day = date.today() if (start_now or login_only) else _effective_sale_day(route, now)
    target_dt = sale_day + timedelta(days=presale.advance_days())
    if start_now and not login_only and route.get("mode") == "oneshot" and route.get("expires_at"):
        try:
            oneshot_dt = date.fromisoformat(route["expires_at"])
            if date.today() <= oneshot_dt <= presale.latest_sale_date():
                target_dt = oneshot_dt
        except ValueError:
            pass
    lock = None if login_only else _get_route_lock(user_id, name)
    if lock is not None and not lock.acquire(blocking=False):
        log.warning("user=%s route=%s 上一次抢票仍在运行，跳过本次触发", user_id, name)
        return _skip_result(target_dt, "上一次抢票仍在运行，跳过本次触发")
    try:
        return _run_route_locked(
            user_id, route, name, target_dt,
            dry_run=dry_run, start_now=start_now, login_only=login_only,
        )
    finally:
        if lock is not None:
            lock.release()


def _process_timeout(start_at: str, now: Optional[datetime] = None) -> int:
    """等待开售的时间另算，开售后仍留足原有的 25 分钟。"""
    now = now or datetime.now()
    if len(start_at) == 19:
        sale_at = datetime.fromisoformat(start_at)
    else:
        sale_t = time.fromisoformat(start_at)
        sale_at = datetime.combine(now.date(), sale_t)
        if sale_t.hour < 2 and now.hour >= 22:
            sale_at += timedelta(days=1)
    return 25 * 60 + math.ceil(max(0, (sale_at - now).total_seconds()))


def _check_login_before_sale(user_id: str, route: dict, *, dry_run: bool = False) -> tuple[bool, Optional[str]]:
    """开售前最多检查三次；等待时释放登录锁，允许后台恢复或用户重新扫码。"""
    attempts = 1 if dry_run else LOGIN_CHECK_ATTEMPTS
    for attempt in range(1, attempts + 1):
        if attempt > 1:
            current = get_route(user_id, route["name"])
            if not current or not current.get("enabled", True):
                return False, "cancelled"
        ok, reason = login_service.check_session_live(user_id)
        if ok or reason not in ("network", "verification", "logged_out") or attempt == attempts:
            break
        now = datetime.now()
        start_at = route.get("start_at") or ""
        try:
            sale_at = (datetime.fromisoformat(start_at) if len(start_at) == 19 else
                       datetime.combine(now.date(), time.fromisoformat(start_at)))
        except ValueError:
            break
        wait = min(LOGIN_RETRY_SECONDS, (sale_at - now).total_seconds() - LOGIN_START_MARGIN_SECONDS)
        if wait <= 0:
            break
        label = {"network": "网络暂时异常", "verification": "12306 返回结果不明确",
                 "logged_out": "登录尚未恢复"}[reason]
        log.warning("user=%s route=%s 抢票前%s，%d 秒后再检查（第 %d/%d 次）",
                    user_id, route.get("name"), label, wait, attempt + 1, attempts)
        time_module.sleep(wait)
    return ok, reason


def _run_route_locked(
    user_id: str, route: dict, name: str, target_dt: date, *,
    dry_run: bool, start_now: bool, login_only: bool,
) -> dict:
    started_at_iso = datetime.now().isoformat(timespec="seconds")

    if not start_now and not login_only:
        sale_day = _effective_sale_day(route, datetime.now())
        try:
            reason = scheduled_skip_reason(user_id, route, target_dt, sale_day)
        except NotImplementedError:
            reason_text = f"目标日期 {target_dt.isoformat()} 所在年份的节假日安排尚未收录，暂停自动抢票"
            log.error("user=%s route=%s %s", user_id, name, reason_text)
            if not dry_run:
                notifier.push(user_id, "error", f"⚠️ 日历未覆盖 · {target_dt.isoformat()} {name}", reason_text)
            return {"ok": False, "exit_code": -1, "log_file": None,
                    "target_date": target_dt.isoformat(), "reason": reason_text}
        if reason:
            return _skip_result(target_dt, reason)

    target = target_dt.isoformat()
    sa: Optional[str] = None
    if start_now:
        delay = 2 if dry_run else 30
        sa = (datetime.now() + timedelta(seconds=delay)).strftime("%Y-%m-%d %H:%M:%S")

    passengers = resolve_passengers(route, login_only=login_only, user_id=user_id)

    # —— Preflight：抢票任务真正起子进程前，先轻量探一次 12306 登录态。
    # 开售前有限重试，给短暂故障恢复和重新扫码留出机会；确认失败后再记录。
    # 网络或接口异常单独记录，不能继续调用会把这些异常误判成掉线的上游程序。
    if not login_only and not start_now:
        ok, why = _check_login_before_sale(user_id, route, dry_run=dry_run)
        if why == "cancelled":
            return _skip_result(target_dt, "任务已停用或删除，停止本次等待")
        if not ok:
            finished_at_iso = datetime.now().isoformat(timespec="seconds")
            reason_text = {
                "no_cookies": "抢票前检查：没有登录凭证，请先扫码",
                "logged_out": "抢票前检查：12306 确认未登录，现有凭证未能恢复，请重新扫码",
                "network": "抢票前检查：网络或 HTTP 异常，无法确认登录状态，本次未启动抢票",
                "verification": "抢票前检查：12306 返回异常，无法确认登录状态，本次未启动抢票",
            }.get(why, "抢票前检查：无法确认登录状态，本次未启动抢票")
            status = "login_required" if why in ("logged_out", "no_cookies") else "error"
            entry = None
            try:
                entry = grab_history.record(
                    user_id=user_id, route=route,
                    target_date=target,
                    started_at=started_at_iso,
                    finished_at=finished_at_iso,
                    status=status,
                    dry_run=dry_run,
                    log_file=None,
                    log_text=None,
                    reason=reason_text,
                )
            except Exception:
                log.warning("preflight 记录失败 user=%s", user_id, exc_info=True)
            if not dry_run:
                try:
                    _notify_grab_result(user_id, route, target, entry, -1)
                except Exception:
                    log.warning("preflight 通知失败 user=%s", user_id, exc_info=True)
            log.warning("user=%s route=%s preflight 跳过：%s", user_id, name, reason_text)
            return {
                "ok": False,
                "exit_code": -1,
                "preflight_skipped": True,
                "log_file": None,
                "target_date": target,
                "reason": reason_text,
            }

    if not login_only:
        from . import train_schedule
        train_schedule.backfill_route(user_id, route)

    entry = whitelist_store.get_by_user_id(user_id)
    if not entry or entry.get("disabled"):
        return _skip_result(target_dt, "用户已被禁用或删除，跳过抢票")
    if entry.get("identity_kind") != "username":
        return _skip_result(target_dt, "旧账号归属尚未核实，暂停抢票，请管理员恢复原用户")

    # 普通抢票的完整行程核对由子进程在等待开售前执行一次。
    config_path = _render_config(user_id, route, target, passengers, dry_run, start_at=sa)

    log_dir = cfg.user_log_dir(user_id)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"{name}-{date.today():%Y%m%d}.log"

    cmd = [sys.executable, "main.py", "--config", str(config_path)]
    if not login_only:
        cmd = [sys.executable, str(Path(__file__).with_name("guarded_runner.py")),
               "--user-id", user_id, "--route-name", name, "--config", str(config_path)]
    if login_only:
        cmd.append("--validate-config")

    header = (
        f"\n[grab] {datetime.now().isoformat()} user={user_id} route={name} "
        f"{route['from']}→{route['to']} trains={route['trains']} "
        f"date={target} start_at={sa or route['start_at']} dry_run={dry_run}\n"
    )
    proc_timeout = 60 if login_only else _process_timeout(sa or route["start_at"])

    timed_out = False
    stdout_text = ""
    returncode = -1
    child_env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    with log_file.open("a+", encoding="utf-8", errors="replace") as f:
        f.write(header)
        f.flush()
        body_offset = f.tell()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cfg.FAIRTICKET_DIR),
                stdout=f,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=proc_timeout,
                env=child_env,
            )
            returncode = proc.returncode
            f.flush()
            if f.tell() == body_offset and getattr(proc, "stdout", None):
                extra = proc.stdout.decode("utf-8", errors="replace") if isinstance(proc.stdout, bytes) else proc.stdout
                f.write(extra)
                f.flush()
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            f.flush()
            if f.tell() == body_offset:
                raw_out = getattr(exc, "stdout", None) or getattr(exc, "output", None) or ""
                if isinstance(raw_out, bytes):
                    raw_out = raw_out.decode("utf-8", errors="replace")
                if raw_out:
                    f.write(raw_out)
            f.write(f"\n[grab] subprocess timeout after {proc_timeout}s, killed.\n")
            f.flush()
            log.error("user=%s route=%s 子进程超时 %ds 被强杀", user_id, name, proc_timeout)
        f.seek(body_offset)
        stdout_text = f.read()

    finished_at_iso = datetime.now().isoformat(timespec="seconds")

    if not login_only:
        if timed_out:
            status = "error"
            reason = (grab_history.parse_log(stdout_text).get("reason") or
                      "购票进程运行超时，请先到 12306 核实订单，本次未自动候补。")
        else:
            # exit_code != 0 时也走 parse_log 决定 failed / login_required / error
            # —— 因为 FairTicket 在"达到最大重试次数"等业务失败时也会 exit 非零
            status = "dry_run_ok" if dry_run and returncode == 0 else "auto"
            reason = None if returncode == 0 else f"exit_code={returncode}"
        entry = None
        record_failed = False
        try:
            entry = grab_history.record(
                user_id=user_id,
                route=route,
                target_date=target,
                started_at=started_at_iso,
                finished_at=finished_at_iso,
                status=status,
                dry_run=dry_run,
                log_file=str(log_file),
                log_text=stdout_text,
                reason=reason,
            )
        except Exception:
            record_failed = True
            log.error("抢票历史记录写入失败 user=%s route=%s", user_id, name, exc_info=True)
            parsed = grab_history.parse_log(stdout_text)
            fallback_status = "error" if (returncode == 0 or not parsed.get("candidate_allowed")) else (parsed.get("outcome") or "error")
            entry = {
                "status": "success" if parsed.get("outcome") == "success" else fallback_status,
                "dry_run": dry_run,
                "order_id": parsed.get("order_id"),
                "train_no": parsed.get("train_no"),
                "seat_label": parsed.get("seat_label"),
                "departure_time": parsed.get("departure_time"),
                "arrive_time": parsed.get("arrive_time"),
                "passengers": parsed.get("passengers") or passengers,
                "no_matching_ticket": parsed.get("no_matching_ticket", False),
                "candidate_allowed": False if returncode == 0 else bool(parsed.get("candidate_allowed")),
                "reason": parsed.get("reason") or ("抢票历史记录保存失败，请先到 12306 核实订单" if record_failed else reason),
            }

        if not dry_run:
            try:
                _notify_grab_result(user_id, route, target, entry, returncode if not timed_out else -1)
            except Exception:
                log.warning("通知推送失败 user=%s", user_id, exc_info=True)

    return {
        "ok": (not timed_out) and returncode == 0,
        "exit_code": returncode,
        "timed_out": timed_out,
        "log_file": str(log_file),
        "target_date": target,
    }


def _try_candidate_after_failure(
    user_id: str, route: dict, target: str, *,
    grab_entry_id: Optional[str] = None,
    defer_notify: bool = False,
):
    name = route.get("name") or "?"
    od = f"{route.get('from')}→{route.get('to')}"
    trains = "/".join(route.get("trains") or []) or "?"

    started_at = datetime.now().isoformat(timespec="seconds")
    result: dict = {}
    exception_repr: Optional[str] = None
    deferred_ok_notices: list[tuple[str, str, str, str]] = []
    try:
        if defer_notify:
            with candidate_purchase.deferred_notification() as bucket:
                result = candidate_purchase.try_book_for_route(user_id, route, target)
                deferred_ok_notices = list(bucket)
        else:
            result = candidate_purchase.try_book_for_route(user_id, route, target)
    except Exception as e:
        exception_repr = repr(e)
        log.warning("候补尝试异常 user=%s route=%s: %s", user_id, name, e, exc_info=True)
        result = {"ok": False, "step": "exception", "msg": exception_repr}
    finally:
        finished_at = datetime.now().isoformat(timespec="seconds")
        try:
            attempt = candidate_history.record(
                user_id=user_id, route=route, target_date=target,
                started_at=started_at, finished_at=finished_at,
                result=result, trigger="grab_failed", dry_run=False,
                exception=exception_repr,
            )
            if grab_entry_id and attempt:
                grab_history.attach_candidate_attempt(
                    user_id, grab_entry_id, attempt["id"],
                )
        except Exception:
            log.warning("候补 attempt 落盘失败 user=%s", user_id, exc_info=True)

    def _flush_candidate_notice() -> None:
        if result.get("ok"):
            for notice_args in deferred_ok_notices:
                try:
                    notifier.push(*notice_args)
                except Exception:
                    log.warning("候补已确认，但待支付通知发送异常 user=%s", user_id, exc_info=True)
            return
        label, hint = candidate_history.describe_result(result)
        step = result.get("step")
        event = "error" if step in {"order_check", "confirm_uncertain", "queue_uncertain"} else "candidate_failed"
        body = f"路线：{name}({od})\n车次：{trains}\n目标日期：{target}\n步骤：{step}\n原因：{result.get('msg')}"
        if hint:
            body += "\n" + hint
        notifier.push(user_id, event, f"⚠️ {label} · {target} {name}", body)

    if defer_notify:
        return _flush_candidate_notice
    _flush_candidate_notice()
    return None


def _notify_grab_result(
    user_id: str, route: dict, target: str, entry: Optional[dict], returncode: int
) -> None:
    name = route.get("name") or "?"
    od = f"{route.get('from')}→{route.get('to')}"
    trains = "/".join(route.get("trains") or []) or "?"

    final_status = (entry or {}).get("status") or ("error" if returncode != 0 else "failed")
    if (entry or {}).get("dry_run"):
        return

    if final_status in ("skipped", "paused"):
        label = "当天计划已跳过" if final_status == "skipped" else "抢票已暂停，需核实"
        notifier.push(user_id, "train_update", f"{label} · {target} {name}",
                      f"路线：{od}\n原因：{(entry or {}).get('reason') or '已有行程保护'}\n其他日期的安排保留。")
        return

    if final_status == "success":
        train_no = (entry or {}).get("train_no") or "?"
        seat = (entry or {}).get("seat_label") or "?"
        dep = (entry or {}).get("departure_time") or ""
        arr = (entry or {}).get("arrive_time") or ""
        order_id = (entry or {}).get("order_id") or "?"
        passengers_list = (entry or {}).get("passengers") or []
        passengers = "、".join(passengers_list) or "?"
        timeline = f"{dep}-{arr}" if dep and arr else (dep or "")
        title = f"⏰ 已抢到票，请付款 · {target} {train_no}"
        body = (
            f"路线：{name}({od})\n"
            f"车次：{train_no} {timeline} {seat}\n"
            f"乘车人：{passengers}\n"
            f"订单号：{order_id}\n"
            f"请尽快到 12306 完成支付。"
        )
        sent = notifier.push(user_id, "success", title, body)
        if order_id and order_id != "?":
            try:
                payment_reminder.add(
                    user_id=user_id,
                    order_id=order_id,
                    source="grab",
                    route_name=name,
                    train_no=(entry or {}).get("train_no"),
                    from_station=route.get("from"),
                    to_station=route.get("to"),
                    target_date=target,
                    departure_time=(entry or {}).get("departure_time"),
                    seat_label=(entry or {}).get("seat_label"),
                    passenger="、".join(passengers_list) if passengers_list else None,
                    initial_notified=notifier.was_accepted(sent),
                )
            except Exception:
                log.warning("payment_reminder.add 失败 user=%s order_id=%s", user_id, order_id, exc_info=True)
    elif final_status == "failed":
        no_matching_ticket = bool((entry or {}).get("no_matching_ticket"))
        title = (
            f"⚠️ 未找到可买余票 · {target} {name}"
            if no_matching_ticket else f"⚠️ 抢票未成功 · {target} {name}"
        )
        reason = (
            "查票期间没有找到符合所选车次和席别的可购买车票，未提交订单。"
            if no_matching_ticket else "本次没有形成购票订单，请查看抢票记录确认原因。"
        )
        body = (
            f"路线：{name}({od})\n"
            f"车次：{trains}\n"
            f"席别：{'、'.join(route.get('seats') or []) or '?'}\n"
            f"目标日期：{target}\n"
            f"{reason}"
        )
        active_user = whitelist_store.get_by_user_id(user_id)
        if route.get("use_candidate") and active_user and not active_user.get("disabled"):
            # 候补按提交时刻排位：先向 12306 提交候补锁住排队名次，再顺序发送抢票未成功与候补结果微信通知。
            try:
                flush_candidate = _try_candidate_after_failure(
                    user_id, route, target,
                    grab_entry_id=(entry or {}).get("id"),
                    defer_notify=True,
                )
            except TypeError:
                notifier.push(user_id, "failed", title, body)
                _try_candidate_after_failure(
                    user_id, route, target,
                    grab_entry_id=(entry or {}).get("id"),
                )
            else:
                notifier.push(user_id, "failed", title, body)
                if callable(flush_candidate):
                    flush_candidate()
        else:
            notifier.push(user_id, "failed", title, body)
    elif final_status == "login_required":
        # 登录失效不触发候补（候补也走相同 12306 session，必失败）
        title = f"⚠️ 抢票时登录失效 · {target} {name}"
        body = (
            f"路线：{name}({od})\n"
            f"车次：{trains}\n"
            f"目标日期：{target}\n"
            f"12306 二维码已过期或登录态失效，请在 webapp 重新扫码登录。"
            + notifier.web_ui_link_suffix()
        )
        notifier.push(user_id, "error", title, body)
    else:
        reason = (entry or {}).get("reason") or f"exit_code={returncode}"
        title = f"⚠️ 抢票异常 · {target} {name}"
        body = (
            f"路线：{name}({od})\n"
            f"车次：{trains}\n"
            f"目标日期：{target}\n"
            f"原因：{reason}\n"
            f"请检查容器日志。"
        )
        should_candidate = False
        if final_status == "error" and (entry or {}).get("candidate_allowed"):
            active_user = whitelist_store.get_by_user_id(user_id)
            should_candidate = bool(
                route.get("use_candidate") and active_user and not active_user.get("disabled")
            )
        if should_candidate:
            try:
                flush_candidate = _try_candidate_after_failure(
                    user_id, route, target,
                    grab_entry_id=(entry or {}).get("id"),
                    defer_notify=True,
                )
            except TypeError:
                notifier.push(user_id, "error", title, body)
                _try_candidate_after_failure(
                    user_id, route, target,
                    grab_entry_id=(entry or {}).get("id"),
                )
            else:
                notifier.push(user_id, "error", title, body)
                if callable(flush_candidate):
                    flush_candidate()
        else:
            notifier.push(user_id, "error", title, body)
