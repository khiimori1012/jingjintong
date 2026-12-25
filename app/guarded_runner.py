"""普通抢票入口：开抢前核对一次行程，下单期间只检查本地状态。"""
from __future__ import annotations

import argparse
import importlib.util
import logging
import sys
import time
from datetime import timedelta
from pathlib import Path
from contextlib import nullcontext

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import booking_session, calendar_overrides, config, login_service, order_diagnostics, routes_store, sale_query, trip_guard, whitelist_store


_install_order_diagnostics = order_diagnostics.install

CANDIDATE_EARLY_STOP_SECONDS = 15.0
CANDIDATE_POST_REJECT_EARLY_STOP_SECONDS = 3.0
CANDIDATE_SOLD_OUT_STREAK = 3
CANDIDATE_POST_REJECT_SOLD_OUT_STREAK = 1
_SHORTAGE_MARKERS = (
    "没有足够的票", "余票不足", "排队人数现已超过余票", "排队人数已经超过余票",
    "目前排队人数已经超过余票", "票额不足", "已售完",
)


def _is_shortage_message(message: object) -> bool:
    text = str(message or "")
    return any(marker in text for marker in _SHORTAGE_MARKERS)


def _stock_enough_for_passengers(stock: object, passenger_count: int) -> bool:
    """多人同行时跳过精确余票数少于乘车人数的车次，避免空烧下单回合。"""
    if passenger_count <= 1:
        return True
    text = str(stock or "").strip()
    if text.isdigit():
        return int(text) >= passenger_count
    return True


def protected_runner(base, user_id: str, route_name: str):
    from ticket_app.clock import ServerClock
    from ticket_app.configuration import AppError, BASE_URL, SEAT_SPECS
    from ticket_app.helpers import _is_terminal_order_failure

    class ScheduledClock(ServerClock):
        def __init__(self, session, cfg, target_start):
            super().__init__(session, cfg)
            self.target_start = target_start

        def sync(self):
            remaining = (self.target_start - self.now()).total_seconds()
            sample = sale_query.read_network_time() if remaining >= 1 else None
            if sample is None:
                self._base_server_timestamp = time.time()
                self._base_perf_counter = time.perf_counter()
                self.offset_seconds = 0.0
                logging.info("[SALE_CLOCK] 使用系统时间，未应用额外校时")
                return
            self._base_server_timestamp = sample.timestamp
            self._base_perf_counter = sample.measured_at
            self.offset_seconds = sample.offset
            logging.info("[SALE_CLOCK] 已对时，来源=%s，系统时间补偿=%+.1fms，往返=%.1fms",
                         sample.server, sample.offset * 1000, sample.round_trip * 1000)

    class ProtectedRunner(base):
        def _use_scheduled_timing(self):
            # 定时配置从开售时刻查询；立即任务使用完整日期和原有提前量。
            return (len(getattr(self.cfg, "start_at", "")) == 8
                    and getattr(self.cfg, "pre_query_seconds", None) == 0)

        def _ensure_saved_login(self):
            try:
                if login_service.session_cookies_path(user_id).exists():
                    verifier = login_service.SessionClient(self.cfg, session=self.client.session)
                    verifier.session.cookies.clear()
                    verifier.load_cookies()
                    if login_service.check_session_with_recovery(verifier, user_id):
                        return
            except (requests.exceptions.RequestException, login_service.RailwayResponseError, OSError):
                raise AppError("[LOGIN_CHECK_FAILED] 12306 登录检查暂时无法完成，请稍后重试。") from None
            raise AppError("[LOGIN_REQUIRED] 12306 登录已失效或尚未扫码，请在网页重新扫码。")

        def run(self):
            self._run_started_clock = None
            self._sold_out_streak = 0
            self._last_candidates_keys = []
            self._shortage_rejections = {}
            self._had_shortage_rejection = False
            self._early_stop_triggered = False
            self._last_round_unopened = False
            self._use_candidate = None
            self._query_node_pool = None
            self.client.ensure_login = self._ensure_saved_login
            if getattr(self.cfg, "session_file", None):
                cookie_helper = login_service.SessionClient(self.cfg, session=self.client.session)
                self.client.save_cookies = cookie_helper.save_cookies
                self.client.load_cookies = cookie_helper.load_cookies
            if self._use_scheduled_timing():
                self.clock = ScheduledClock(self.client.session, self.cfg, self._resolve_target_start())
                fast_ip_cache_path = config.user_runtime_dir(user_id) / "fast_ip_cache.json"
                self._query_node_pool = sale_query.QueryNodePool(
                    self.client.session,
                    f"{BASE_URL}/otn/leftTicket/init",
                    cache_path=fast_ip_cache_path,
                )
            try:
                if not self.cfg.auto_submit:
                    with booking_session.booking(user_id):
                        return super().run()
                diagnostics = _install_order_diagnostics(self.client)
                logging.info("[ORDER_REFRESH_WAIT] 任务=%s，等待同账号已有查询或抢票结束", diagnostics.run_id)
                wait_started = time.perf_counter()
                with booking_session.booking(user_id):
                    logging.info("[ORDER_REFRESH_PAUSED] 任务=%s，开始抢票，同账号其他订单查询暂停，等待已有查询结束=%.1fms",
                                 diagnostics.run_id, (time.perf_counter() - wait_started) * 1000)
                    try:
                        return super().run()
                    finally:
                        logging.info("[ORDER_REFRESH_RELEASED] 任务=%s，抢票结束，允许其他订单查询恢复", diagnostics.run_id)
            finally:
                if self._query_node_pool is not None:
                    self._query_node_pool.close()

        def _wait_for_query_start(self, target_start):
            effective_start = target_start
            self._run_started_clock = target_start
            if self._use_scheduled_timing() and target_start is not None:
                pool = getattr(self, "_query_node_pool", None)
                if pool is not None:
                    sale_query.record_queries(self.client, self.clock, SEAT_SPECS, pool)
                else:
                    sale_query.record_queries(self.client, self.clock, SEAT_SPECS)
                logging.info("[SALE_OPENING] 计划起售时间 %s", target_start.isoformat(timespec="seconds"))
                init_url = f"{BASE_URL}/otn/leftTicket/init"
                prepare_at = target_start - timedelta(seconds=sale_query.WARMUP_LEAD_SECONDS)
                keepalive_at = target_start - timedelta(seconds=sale_query.KEEPALIVE_LEAD_SECONDS)
                if self.clock.now() < prepare_at:
                    self.clock.sleep_until(prepare_at)
                did_prepare = False
                remaining = (target_start - self.clock.now()).total_seconds()
                if remaining >= 0.35:
                    did_prepare = True
                    if pool is not None:
                        sale_query.prepare_connection(self.client.session, init_url, pool, remaining)
                    else:
                        sale_query.prepare_connection(self.client.session, init_url)
                if did_prepare and self.clock.now() < keepalive_at:
                    self.clock.sleep_until(keepalive_at)
                    if (target_start - self.clock.now()).total_seconds() >= 0.35:
                        sale_query.keepalive_connection(self.client.session, init_url, pool)
                lead_seconds = sale_query.compute_pre_query_lead(pool)
                if lead_seconds > 0:
                    candidate_start = target_start - timedelta(seconds=lead_seconds)
                    if candidate_start > self.clock.now():
                        effective_start = candidate_start
                        logging.info("[SALE_OPENING] 按温连接 RTT/2 应用 %.1fms 提前发出首查", lead_seconds * 1000)
            return super()._wait_for_query_start(effective_start)

        def _guard_route(self, *, preflight=False):
            if hasattr(self, "_resolve_stop_at") and super()._should_stop(self._resolve_stop_at(self._resolve_target_start())):
                raise AppError("[TRIP_GUARD_SKIP] 等待核对期间已超过原定抢票截止时间，本次不补跑。")
            route = routes_store.get_route(user_id, route_name)
            account = whitelist_store.get_by_user_id(user_id)
            if not account or account.get("disabled") or account.get("identity_kind") != "username":
                raise AppError("[TRIP_GUARD_HOLD] 用户已停用或归属尚未核实，停止下单。")
            if not route or not route.get("enabled", True):
                raise AppError("[TRIP_GUARD_SKIP] 任务已停用或删除，停止下单。")
            passengers = [p for p in (route.get("passengers") or []) if p] or (
                [config.PASSENGER_NAME_DEFAULT] if config.PASSENGER_NAME_DEFAULT else []
            )
            cfg_seats = getattr(self.cfg, "seat_types", None)
            route_seats = route.get("seats") or ["二等座"]
            seats_changed = cfg_seats is not None and list(cfg_seats) != list(route_seats)
            if (route["from"] != self.cfg.from_station or route["to"] != self.cfg.to_station
                    or set(passengers) != set(self.cfg.passenger_names)
                    or {n.upper() for n in route["trains"]} != set(self.cfg.preferred_trains)
                    or seats_changed):
                raise AppError("[TRIP_GUARD_HOLD] 任务已修改，停止按旧计划下单，请重新安排。")
            if calendar_overrides.get_for(user_id, self.cfg.train_date, route_name) == "skip":
                raise AppError("[TRIP_GUARD_SKIP] 你已设置当天跳过，停止下单。")
            self._use_candidate = bool(route.get("use_candidate"))
            if preflight:
                # 在等待开售前完成，不能插进已取得购票凭证的提交过程。
                check = trip_guard.check_route(user_id, route, self.cfg.train_date, client=self.client)
                if check["state"] != "allow":
                    marker = "SKIP" if check["state"] == "skip" else "HOLD"
                    raise AppError(f"[TRIP_GUARD_{marker}] {check['reason']}")
                self._preflight_done = True
                logging.info("[TRIP_PREFLIGHT_OK] 抢票前行程已核对，本轮下单不再联网查询已有订单和车次时刻")
            else:
                if not getattr(self, "_preflight_done", False):
                    raise AppError("[TRIP_GUARD_HOLD] 本轮尚未完成抢票前核对，停止下单。")
                if trip_guard.snapshot(user_id).get("pending_submission"):
                    raise AppError("[TRIP_GUARD_HOLD] 前次最终提交尚未核实，停止再次下单。")
            return route

        def _find_candidates(self, tickets):
            if getattr(self, "_run_started_clock", None) is None:
                self._run_started_clock = self.clock.now()
            candidates = super()._find_candidates(tickets)
            passenger_count = len(getattr(self.cfg, "passenger_names", None) or [])
            if passenger_count > 1:
                candidates = [
                    c for c in candidates
                    if _stock_enough_for_passengers(c.get("stock"), passenger_count)
                ]
            rejections = getattr(self, "_shortage_rejections", {})
            if rejections and len(candidates) > 1:
                candidates.sort(
                    key=lambda c: 1 if rejections.get(
                        (c["ticket"]["station_train_code"].upper(), str(c["seat_label"])), 0
                    ) >= 1 else 0
                )
            self._last_candidates_keys = [
                (c["ticket"]["station_train_code"].upper(), str(c["seat_label"]))
                for c in candidates
            ]
            stations = getattr(self, "stations", None)
            from_code = stations.code(self.cfg.from_station) if stations is not None else None
            to_code = stations.code(self.cfg.to_station) if stations is not None else None
            preferred_trains = getattr(self.cfg, "preferred_trains", None)
            only_preferred = getattr(self.cfg, "only_preferred_trains", False)
            preferred_order = getattr(self, "preferred_order", ())
            seat_seq = getattr(self, "seat_sequence", None)
            matched = []
            for row in tickets:
                if stations is not None and (
                    row.get("from_station_telecode") != from_code
                    or row.get("to_station_telecode") != to_code
                ):
                    continue
                train_code = str(row.get("station_train_code") or "").upper()
                if preferred_trains and only_preferred and train_code not in preferred_order:
                    continue
                matched.append(row)
            unopened = bool(matched) and any(
                "起售" in str(row.get("button_text") or "")
                or (
                    any((row.get("seats") or {}).get(spec.stock_key) == "*" for _, spec in seat_seq)
                    if seat_seq is not None
                    else any(v == "*" for v in (row.get("seats") or {}).values())
                )
                for row in matched
            )
            self._last_round_unopened = unopened
            if candidates:
                self._sold_out_streak = 0
                # 两轮之间刚过 3 秒时，仅在无未开售备选且当前可买项均已被拒过时提前转候补。
                if getattr(self, "_had_shortage_rejection", False) and self._check_early_stop_after_round(None):
                    return []
            else:
                if not matched or unopened:
                    self._sold_out_streak = 0
                else:
                    self._sold_out_streak = getattr(self, "_sold_out_streak", 0) + 1
            return candidates

        def _check_early_stop_after_round(self, target_start) -> bool:
            if getattr(self, "_early_stop_triggered", False):
                return True
            if not getattr(self.cfg, "auto_submit", False):
                return False
            if getattr(self, "_last_round_unopened", False):
                return False
            anchor = target_start or getattr(self, "_run_started_clock", None)
            if anchor is None:
                return False
            had_reject = bool(getattr(self, "_had_shortage_rejection", False))
            min_elapsed = (
                CANDIDATE_POST_REJECT_EARLY_STOP_SECONDS
                if had_reject
                else CANDIDATE_EARLY_STOP_SECONDS
            )
            if (self.clock.now() - anchor).total_seconds() < min_elapsed:
                return False
            use_candidate = getattr(self, "_use_candidate", None)
            if use_candidate is None:
                route = routes_store.get_route(user_id, route_name)
                use_candidate = bool(route and route.get("use_candidate"))
                self._use_candidate = use_candidate
            if not use_candidate:
                return False
            last_keys = getattr(self, "_last_candidates_keys", [])
            needed_streak = (
                CANDIDATE_POST_REJECT_SOLD_OUT_STREAK
                if had_reject
                else CANDIDATE_SOLD_OUT_STREAK
            )
            if not last_keys and getattr(self, "_sold_out_streak", 0) >= needed_streak:
                self._early_stop_triggered = True
                logging.info(
                    "[EARLY_STOP_FOR_CANDIDATE] 首波余票已售罄（连续 %d 轮无票），提前结束查票并优先提交候补",
                    self._sold_out_streak,
                )
                return True
            rejections = getattr(self, "_shortage_rejections", {})
            if last_keys and all(rejections.get(key, 0) >= 1 for key in last_keys):
                self._early_stop_triggered = True
                logging.info(
                    "[EARLY_STOP_FOR_CANDIDATE] 本轮可选车次和席别均已被明确告知缺票或排队已满，提前转候补"
                )
                return True
            return False

        def _current_query_interval(self, target_start):
            if self._check_early_stop_after_round(target_start):
                return 0.0
            if target_start is not None:
                now = self.clock.now()
                lead_slack = timedelta(seconds=sale_query.MAX_PRE_QUERY_LEAD_SECONDS + 0.04)
                if (getattr(self, "_last_round_unopened", False)
                        and target_start - lead_slack <= now <= target_start + timedelta(seconds=sale_query.SALE_FLIP_WINDOW_SECONDS)):
                    return sale_query.SALE_UNOPENED_BURST_INTERVAL_SECONDS
                burst_start = target_start - max(
                    timedelta(seconds=getattr(self.cfg, "pre_query_seconds", 0.0)),
                    lead_slack,
                )
                burst_end = target_start + timedelta(seconds=sale_query.SALE_BURST_WINDOW_SECONDS)
                if burst_start <= now <= burst_end:
                    return sale_query.SALE_BURST_INTERVAL_SECONDS
            return super()._current_query_interval(target_start)

        def _should_stop(self, stop_at):
            if getattr(self, "_early_stop_triggered", False):
                return True
            return super()._should_stop(stop_at)

        def _select_passengers(self):
            _install_order_diagnostics(self.client)
            # 上游按姓名选人；同名联系人不能悄悄取最后一个人。
            original = self.client.get_passengers

            def checked_passengers():
                rows = original()
                for name in self.cfg.passenger_names:
                    if sum(p.get("passenger_name") == name for p in rows) != 1:
                        raise AppError("[TRIP_GUARD_HOLD] 乘车人缺失或存在同名联系人，请先核实乘车人。")
                return rows

            self.client.get_passengers = checked_passengers
            try:
                selected = super()._select_passengers()
            finally:
                self.client.get_passengers = original
            if not getattr(self, "_preflight_done", False):
                with trip_guard.submission_lock(user_id):
                    self._guard_route(preflight=True)
            return selected

        def _book_ticket(self, candidate, prepared_passengers):
            diagnostics = getattr(self.client, "_order_diagnostics", None)
            if not isinstance(diagnostics, order_diagnostics.OrderDiagnostics):
                diagnostics = None
            with diagnostics.attempt(candidate) if diagnostics else nullcontext():
                result = self._protected_book_ticket(candidate, prepared_passengers)
                if diagnostics:
                    diagnostics.result = "已生成订单" if result else "未成功"
                return result

        def _protected_book_ticket(self, candidate, prepared_passengers):
            with trip_guard.submission_lock(user_id):
                route = self._guard_route()
                pool = getattr(self, "_query_node_pool", None)
                if pool is not None:
                    pool.ensure_booking_node()
                preconfirm = {}
                confirm = self.client.confirm_single_for_queue
                wait = getattr(self.client, "query_order_wait_time", None)
                started = False
                cand_key = (
                    candidate.get("ticket", {}).get("station_train_code", "").upper(),
                    str(candidate.get("seat_label") or ""),
                )

                def record_shortage():
                    self._had_shortage_rejection = True
                    self._shortage_rejections[cand_key] = self._shortage_rejections.get(cand_key, 0) + 1

                def guarded_preconfirm(method, *, queue):
                    def checked(*args, **kwargs):
                        ok, data = method(*args, **kwargs)
                        if ok is False and _is_shortage_message(data):
                            record_shortage()
                        elif queue and ok and isinstance(data, dict):
                            full = str(data.get("op_2")).lower() == "true"
                            retry = (self._use_candidate and self._shortage_rejections.get(cand_key, 0) >= 1
                                     and str(data.get("op_1")).lower() == "true")
                            if full or retry:
                                record_shortage()
                                return False, "排队人数现已超过余票上限" if full else "此前已缺票，本次排队仍拥挤"
                        return ok, data
                    return checked

                def guarded_confirm(*args, **kwargs):
                    nonlocal started, route
                    route = self._guard_route()
                    trip_guard.begin_confirmation(user_id, route, self.cfg.train_date, "ordinary")
                    started = True
                    result = confirm(*args, **kwargs)
                    if result[0] is False:
                        trip_guard.confirmation_rejected(user_id)
                        started = False
                        if _is_shortage_message(result[1]):
                            record_shortage()
                    return result

                def guarded_wait(*args, **kwargs):
                    nonlocal started
                    result = wait(*args, **kwargs)
                    details = result[1]
                    if isinstance(details, dict):
                        if started and result[0] and details.get("orderId"):
                            train_code = candidate.get("ticket", {}).get("station_train_code", "").upper()
                            try:
                                trip_guard.track_test_payment(user_id, route, train_code, details)
                            except (KeyError, TypeError, ValueError, OSError):
                                logging.warning("已收到订单号，但无法保存到期复查时间，保留原保护", exc_info=True)
                        elif started and not details.get("orderId"):
                            message = details.get("msg")
                            wait_time = details.get("waitTime")
                            active_queue_wait = (
                                isinstance(wait_time, int)
                                and not isinstance(wait_time, bool)
                                and (wait_time >= 0 or wait_time in (-100, -4, -1))
                            )
                            terminal = _is_terminal_order_failure(message)
                            shortage = _is_shortage_message(message) and (terminal or not active_queue_wait)
                            if not terminal and not shortage:
                                return result
                            trip_guard.confirmation_rejected(user_id)
                            started = False
                            if shortage:
                                record_shortage()
                                # 让上游也结束等待并清除本次确认标记，保留原始拒绝原因。
                                if not terminal:
                                    return False, {**details, "msg": f"出票失败：{message}"}
                    return result

                self.client.confirm_single_for_queue = guarded_confirm
                if callable(wait):
                    self.client.query_order_wait_time = guarded_wait
                try:
                    for name in ("submit_order_request", "check_order_info", "get_queue_count"):
                        method = getattr(self.client, name, None)
                        if callable(method):
                            preconfirm[name] = method
                            setattr(self.client, name, guarded_preconfirm(method, queue=name == "get_queue_count"))
                    return super()._book_ticket(candidate, prepared_passengers)
                except Exception:
                    if started:
                        raise AppError("[ORDER_RESULT_UNCERTAIN] 最终确认后结果尚未核实，请到12306查看订单；本次不再下单或候补。") from None
                    raise
                finally:
                    for name, method in preconfirm.items():
                        setattr(self.client, name, method)
                    self.client.confirm_single_for_queue = confirm
                    if callable(wait):
                        self.client.query_order_wait_time = wait

    return ProtectedRunner


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--route-name", required=True)
    args, remaining = parser.parse_known_args(argv)
    sys.path.insert(0, str(config.FAIRTICKET_DIR))
    path = config.FAIRTICKET_DIR / "main.py"
    spec = importlib.util.spec_from_file_location("fairticket_guarded_main", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.TicketRunner = protected_runner(module.TicketRunner, args.user_id, args.route_name)
    return module.main(remaining)


if __name__ == "__main__":
    raise SystemExit(main())
