"""保活失败分类、登录恢复和完整订单查询的回归测试；禁止访问真实网络。"""
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from http.cookiejar import MozillaCookieJar
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import requests
from app import login_service as ls, order_history as orders, grab_runner as grab
from app.routers import orders as order_api
from fastapi import HTTPException


def response(payload=None, error=None, http_error=None):
    r = Mock()
    r.raise_for_status.side_effect = http_error
    r.json.side_effect = error
    r.json.return_value = payload
    return r


def checked(flag):
    return response({'status': True, 'data': {'flag': flag}})


def empty_orders():
    return response({'status': True, 'data': {}})


def candidate_queue_empty():
    return response({'status': True, 'data': {'flag': True, 'isAsync': True, 'status': 2}})


def candidate_list(rows=None):
    return response({'status': True, 'data': {'list': rows or []}})


def candidate_order(stage='processed', code='07'):
    return {'reserve_no': 'candidate-test', 'sequence_no': 'ticket-test',
            '_candidate_stage': stage, 'total_page': '1', 'status_code': code,
            'status_name': '兑现成功' if code == '07' else '已退单',
            'needs': [{'train_date': date.today().isoformat(), 'board_train_code': 'G1',
                       'start_time': '08:30', 'seat_name': '二等座', 'batch_status': '1'}],
            'passengers': [{'passenger_name': '测试乘客'}]}


class KeepaliveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'session.cookies'
        jar = MozillaCookieJar(str(self.path))
        jar.set_cookie(requests.cookies.create_cookie('uamtk', 'test-only', domain='kyfw.12306.cn'))
        jar.save(ignore_discard=True, ignore_expires=True)
        ls.forget_state('test')
        orders._user_states.clear()
        self.patch(ls, 'session_cookies_path', return_value=self.path)
        from app import notifier
        self.push = self.patch(notifier, 'push', return_value={'results': {'serverchan': True}})
        self.patch(requests.sessions.Session, 'request', side_effect=AssertionError('测试禁止真实网络'))
        self.client = ls.SessionClient(SimpleNamespace(session_file=self.path, request_timeout_seconds=1))
        self.post = self.patch(self.client.session, 'post')
        self.patch(self.client.session, 'get', return_value=response({}))
        self.patch(ls, '_client', return_value=self.client)

    def patch(self, obj, name, **kw):
        p = patch.object(obj, name, **kw)
        self.addCleanup(p.stop)
        return p.start()

    def test_valid_login(self):
        self.post.return_value = checked(True)
        self.assertEqual(ls.check_session_live('test'), (True, None))
        self.assertEqual(self.post.call_count, 1)

    def test_network_is_not_logout_and_does_not_overwrite_cookies(self):
        before = self.path.read_bytes()
        self.post.side_effect = requests.ConnectionError('DNS failure')
        self.assertEqual(ls.check_session_live('test'), (False, 'network'))
        self.assertIsNone(ls.business_failed_state('test'))
        self.push.assert_not_called()
        self.assertEqual(before, self.path.read_bytes())

    def test_http_failure_is_not_logout(self):
        self.post.return_value = response(http_error=requests.HTTPError('503'))
        self.assertEqual(ls.check_session_live('test'), (False, 'network'))
        self.push.assert_not_called()

    def test_html_response_is_not_logout(self):
        self.post.return_value = response(error=ValueError('HTML'))
        self.assertEqual(ls.check_session_live('test'), (False, 'verification'))
        self.push.assert_not_called()

    def test_missing_or_ambiguous_flag_is_not_logout(self):
        for payload in [{}, {'status': True, 'data': {}}, {'status': False, 'data': {'flag': False}}, {'status': True, 'data': {'flag': 'false'}}]:
            with self.subTest(payload=payload):
                self.post.return_value = response(payload)
                self.assertEqual(ls.check_session_live('test'), (False, 'verification'))
        self.assertIsNone(ls.business_failed_state('test'))

    def test_recovery_requires_auth_exchange_and_final_verification(self):
        self.post.side_effect = [checked(False), checked(False), response({'result_code': 0, 'newapptk': 'temporary-test-token'}), response({'result_code': 0}), checked(True)]
        self.assertEqual(ls.check_session_live('test'), (True, None))
        paths = [c.args[0].split('.cn')[-1] for c in self.post.call_args_list]
        self.assertEqual(paths, ['/otn/login/checkUser', '/otn/login/checkUser', '/passport/web/auth/uamtk', '/otn/uamauthclient', '/otn/login/checkUser'])
        self.assertIsNone(ls.business_failed_state('test'))

    def test_recovered_credentials_survive_later_order_failure(self):
        self.configure_order_io()
        def restored():
            self.client.session.cookies.set('uamtk', 'renewed-test-token', domain='kyfw.12306.cn', path='/')
            return True, 'restored'
        self.patch(self.client, '_complete_login', side_effect=restored)
        self.post.side_effect = [checked(False), checked(False), checked(True), requests.Timeout('orders')]
        self.assertEqual(orders.auto_refresh_one('test'), 'unavailable')
        saved = MozillaCookieJar(str(self.path))
        saved.load(ignore_discard=True, ignore_expires=True)
        self.assertTrue(any(c.name == 'uamtk' and c.value == 'renewed-test-token' for c in saved))
        self.mark_ok.assert_not_called()

    def test_rejected_recovery_is_bounded_and_notified_once(self):
        self.post.side_effect = [checked(False), checked(False), response({'result_code': 1}), checked(False), checked(False)]
        before = self.path.read_bytes()
        self.assertEqual(ls.check_session_live('test'), (False, 'logged_out'))
        self.assertEqual(ls.check_session_live('test'), (False, 'logged_out'))
        self.assertEqual(self.post.call_count, 5)
        self.assertEqual(self.push.call_count, 1)
        self.assertEqual(before, self.path.read_bytes())

    def test_exchange_success_without_valid_session_is_not_success(self):
        self.post.side_effect = [checked(False), checked(False), response({'result_code': 0, 'newapptk': 'test'}), response({'result_code': 0}), checked(False)]
        self.assertEqual(ls.check_session_live('test'), (False, 'verification'))
        self.assertIsNone(ls._state_for('test')['last_business_ok_at'])

    def test_recovery_network_failure_does_not_claim_logout(self):
        self.post.side_effect = [checked(False), checked(False), requests.Timeout('timeout')]
        self.assertEqual(ls.check_session_live('test'), (False, 'network'))
        self.assertIsNone(ls.business_failed_state('test'))
        self.push.assert_not_called()

    def test_no_recovery_without_authentication_cookie(self):
        self.path.write_text('# Netscape HTTP Cookie File\n')
        self.post.side_effect = [checked(False), checked(False)]
        self.assertEqual(ls.check_session_live('test'), (False, 'logged_out'))
        self.assertEqual(self.post.call_count, 2)

    def test_cooldown_allows_later_retry(self):
        ls._state_set('test', last_recovery_attempt_at=10)
        self.patch(ls.time, 'monotonic', return_value=10 + ls.RECOVERY_INTERVAL_SECONDS)
        self.post.side_effect = [checked(False), checked(False), response({'result_code': 1})]
        self.assertEqual(ls.check_session_live('test'), (False, 'logged_out'))
        self.assertEqual(self.post.call_count, 3)

    def configure_order_io(self):
        self.patch(orders, '_read_cache', return_value={'tickets': [], 'fetched_at': 'old'})
        self.write_cache = self.patch(orders, '_write_cache')
        self.mark_ok = self.patch(ls, 'mark_business_ok')
        self.process_pending = self.patch(orders, '_process_pending_orders')

    def test_complete_order_queries_confirm_keepalive(self):
        self.configure_order_io()
        self.post.side_effect = [checked(True), empty_orders(), empty_orders(), empty_orders(), candidate_queue_empty(), candidate_list(), candidate_list()]
        self.assertEqual(orders.auto_refresh_one('test'), 'ok')
        self.write_cache.assert_called_once()
        self.mark_ok.assert_called_once()
        self.process_pending.assert_called_once()

    def test_pending_failure_preserves_cache_and_payment_reminders(self):
        self.configure_order_io()
        old_cache = {
            'tickets': [{'order_no': 'old-pending', 'is_pending': True}],
            'fetched_at': 'old', 'partial': False,
            'candidate_notifications': {'HB1:candidate_success': {'accepted': True}},
        }
        orders._read_cache.return_value = dict(old_cache)
        self.post.side_effect = [checked(True), empty_orders(), empty_orders(), requests.Timeout('pending')]
        self.assertEqual(orders.auto_refresh_one('test'), 'unavailable')
        # 失败原因可以更新，原订单、查询时间和已接收提醒不能被覆盖。
        self.write_cache.assert_called_once()
        _, saved = self.write_cache.call_args.args
        for field in ('tickets', 'fetched_at', 'candidate_notifications'):
            self.assertEqual(saved[field], old_cache[field])
        self.assertEqual(saved['order_checks'], {})
        self.assertTrue(saved['partial'])
        self.assertFalse(saved['guard_complete'])
        self.assertEqual(saved['fresh_tickets'], [])
        self.assertIn('查询失败', saved['warnings'][0])
        self.mark_ok.assert_not_called()
        self.process_pending.assert_not_called()
        self.assertIsNone(ls.business_failed_state('test'))

    def test_candidate_failure_preserves_orders_and_reports_partial(self):
        self.configure_order_io()
        old_candidate = {'date': date.today().isoformat(), 'order_no': 'test-candidate', 'train_code': 'G1', 'is_candidate': True, 'is_pending': True}
        orders._read_cache.return_value = {'tickets': [old_candidate], 'fetched_at': 'old'}
        self.post.side_effect = [checked(True), empty_orders(), empty_orders(), empty_orders(), response({'status': False})]
        self.assertEqual(orders.auto_refresh_one('test'), 'partial')
        saved = self.write_cache.call_args.args[1]
        self.assertTrue(saved['partial'])
        self.assertTrue(saved['warnings'])
        self.assertIn(old_candidate, saved['tickets'])
        self.assertEqual(saved['last_complete_fetched_at'], 'old')
        self.mark_ok.assert_called_once()
        self.process_pending.assert_called_once_with('test', [old_candidate], candidates_complete=False)
        orders._read_cache.return_value = saved
        cached = orders.query_history('test', date.today(), date.today())
        self.assertTrue(cached['from_cache'])
        self.assertTrue(cached['partial'])
        self.assertEqual(cached['warnings'], saved['warnings'])

    def test_second_page_failure_is_not_partial_success(self):
        self.post.side_effect = [response({'status': True, 'data': {'orders': [{}] * 50}}), requests.Timeout('page 2')]
        with self.assertRaises(requests.Timeout):
            orders._fetch_history_chunk(self.client, date.today(), date.today())

    def test_remote_order_error_is_not_empty_orders(self):
        self.post.return_value = response({'status': False, 'data': {}})
        with self.assertRaises(ls.RailwayResponseError):
            orders._fetch_pending(self.client)

    def test_verified_empty_pending_response_is_valid(self):
        self.post.return_value = response({'status': True, 'httpstatus': 200, 'messages': []})
        self.assertEqual(orders._fetch_pending(self.client), [])

    def test_queued_order_is_not_an_empty_unpaid_list(self):
        self.post.return_value = response({'status': True, 'data': {'to_page': 'cache', 'orderCacheDTO': {}}})
        with self.assertRaises(ls.RailwayResponseError):
            orders._fetch_pending(self.client)

    def test_actual_empty_pending_shape_allows_full_order_refresh(self):
        self.configure_order_io()
        self.post.side_effect = [checked(True), empty_orders(), empty_orders(), response({'status': True, 'httpstatus': 200, 'messages': []}), candidate_queue_empty(), candidate_list(), candidate_list()]
        self.assertEqual(orders.auto_refresh_one('test'), 'ok')
        self.mark_ok.assert_called_once()
        self.assertFalse(self.write_cache.call_args.args[1]['partial'])

    def test_missing_pending_data_with_error_is_not_empty_success(self):
        self.post.return_value = response({'status': True, 'httpstatus': 200, 'messages': ['系统繁忙']})
        with self.assertRaises(ls.RailwayResponseError):
            orders._fetch_pending(self.client)

    def test_missing_history_data_remains_an_error(self):
        self.post.return_value = response({'status': True, 'httpstatus': 200, 'messages': []})
        with self.assertRaises(ls.RailwayResponseError):
            orders._fetch_history_chunk(self.client, date.today(), date.today())

    def test_candidate_uses_official_endpoints_and_all_pages(self):
        first, second = candidate_order('waiting'), candidate_order('waiting')
        first['total_page'] = second['total_page'] = '2'
        second['reserve_no'] = 'second'
        self.post.side_effect = [candidate_queue_empty(), candidate_list([first]),
                                 candidate_list([second]), candidate_list([candidate_order()])]
        result = orders._fetch_candidate(self.client, date.today(), date.today())
        self.assertEqual([x['_candidate_stage'] for x in result], ['waiting', 'waiting', 'processed'])
        calls = self.post.call_args_list
        self.assertTrue(calls[0].args[0].endswith('/otn/afterNateOrder/queryQueue'))
        self.assertTrue(calls[1].args[0].endswith('/queryUnHonourHOrder'))
        self.assertTrue(calls[3].args[0].endswith('/queryProcessedHOrder'))
        self.assertEqual(calls[1].kwargs['data']['page_no'], 0)
        self.assertEqual(calls[2].kwargs['data']['page_no'], 1)

    def test_candidate_date_window_matches_official_page(self):
        from datetime import timedelta
        self.post.side_effect = [candidate_queue_empty(), candidate_list(), candidate_list()]
        today = date.today()
        self.assertEqual(orders._fetch_candidate(self.client, today-timedelta(days=180), today+timedelta(days=30)), [])
        data = self.post.call_args.kwargs['data']
        self.assertEqual(data['query_start_date'], (today-timedelta(days=29)).isoformat())
        self.assertEqual(data['query_end_date'], (today+timedelta(days=29)).isoformat())

    def test_candidate_queue_empty_is_not_ambiguous_failure(self):
        for data in [{}, {'flag': False}, {'flag': True, 'status': 0},
                     {'flag': True, 'status': 1}, {'flag': False, 'isAsync': False, 'msg': '系统繁忙'}]:
            with self.subTest(data=data):
                self.post.return_value = response({'status': True, 'data': data})
                with self.assertRaises(ls.RailwayResponseError):
                    orders._fetch_candidate(self.client, date.today(), date.today())

    def test_candidate_queue_transition_accepts_new_waiting_order(self):
        transition = response({'status': True, 'data': {
            'flag': True, 'status': 1, 'isAsync': True,
        }})
        waiting = candidate_order('waiting') | {'reserve_time': date.today().isoformat()}
        self.post.side_effect = [transition, candidate_list([waiting]), candidate_list()]
        rows = orders._fetch_candidate(self.client, date.today(), date.today())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['_candidate_stage'], 'waiting')

    def test_candidate_queue_transition_without_new_order_remains_uncertain(self):
        transition = response({'status': True, 'data': {
            'flag': True, 'status': 1, 'isAsync': True,
        }})
        self.post.side_effect = [transition, candidate_list(), candidate_list()]
        with self.assertRaises(ls.RailwayResponseError):
            orders._fetch_candidate(self.client, date.today(), date.today())

    def test_processed_candidate_does_not_hide_new_queue_uncertainty(self):
        transition = response({'status': True, 'data': {
            'flag': True, 'status': 1, 'isAsync': True,
        }})
        processed = candidate_order('processed') | {'reserve_time': date.today().isoformat()}
        self.post.side_effect = [transition, candidate_list(), candidate_list([processed])]
        with self.assertRaises(ls.RailwayResponseError):
            orders._fetch_candidate(self.client, date.today(), date.today())

    def test_candidate_requires_list_and_valid_pagination(self):
        for payload in [{}, {'list': None}, {'list': [candidate_order() | {'total_page': None}]},
                        {'list': [candidate_order() | {'total_page': 99}]}]:
            with self.subTest(payload=payload):
                self.post.side_effect = [candidate_queue_empty(), response({'status': True, 'data': payload})]
                with self.assertRaises(ls.RailwayResponseError):
                    orders._fetch_candidate(self.client, date.today(), date.today())

    def test_candidate_second_page_failure_preserves_prior_candidate_cache(self):
        self.configure_order_io()
        row = candidate_order('waiting') | {'total_page': '2'}
        self.post.side_effect = [checked(True), empty_orders(), empty_orders(), empty_orders(),
                                 candidate_queue_empty(), candidate_list([row]), requests.Timeout()]
        self.assertEqual(orders.auto_refresh_one('test'), 'partial')
        self.assertEqual(self.write_cache.call_args.args[1]['tickets'], [])
        self.process_pending.assert_called_once_with('test', [], candidates_complete=False)

    def test_candidate_reads_actual_fields_and_distinguishes_alternative_trains(self):
        row = candidate_order()
        row['needs'].append(row['needs'][0] | {'board_train_code': 'G2', 'batch_status': '3'})
        row['passengers'].append({'passenger_name': '另一位测试乘客'})
        result = orders._normalize_candidate([row])
        self.assertEqual(len(result), 4)
        self.assertEqual({r['order_no'] for r in result}, {'candidate-test'})
        self.assertEqual(result[0]['departure_time'], '08:30')
        self.assertEqual(result[0]['seat_name'], '二等座')
        self.assertIn('已兑现', result[0]['status'])
        self.assertIn('未兑现', result[2]['status'])
        self.assertTrue(all(not r['is_pending'] and not r['requires_payment'] for r in result))

    def test_candidate_waiting_is_not_payment_and_terminal_status_is_not_pending(self):
        payment, waiting, processed = [orders._normalize_candidate([candidate_order(stage, '05')])[0]
                                       for stage in ['payment', 'waiting', 'processed']]
        self.assertTrue(payment['requires_payment'])
        self.assertTrue(waiting['is_pending'])
        self.assertFalse(waiting['requires_payment'])
        self.assertFalse(processed['is_pending'])
        self.assertIn('已退单', processed['status'])

    def test_candidate_bad_details_do_not_silently_drop_orders(self):
        for row in [candidate_order() | {'needs': []}, candidate_order() | {'passengers': []},
                    candidate_order() | {'needs': [{'train_date': 'invalid'}]}]:
            with self.subTest(row=row):
                with self.assertRaises(ls.RailwayResponseError):
                    orders._normalize_candidate([row])

    def test_successful_candidate_refresh_removes_stale_active_rows_only_in_queried_window(self):
        from datetime import timedelta
        self.configure_order_io()
        current = orders._normalize_candidate([candidate_order('waiting')])[0]
        historical = current | {'order_no': 'older', 'date': (date.today()-timedelta(days=80)).isoformat()}
        normal = current | {'order_no': 'ordinary', 'is_candidate': False,
                            'is_pending': False, 'status': '已出票', 'candidate_stage': None}
        orders._read_cache.return_value = {'tickets': [current, historical, normal]}
        self.post.side_effect = [checked(True), empty_orders(), empty_orders(), empty_orders(),
                                 candidate_queue_empty(), candidate_list(), candidate_list()]
        self.assertEqual(orders.auto_refresh_one('test'), 'ok')
        saved = self.write_cache.call_args.args[1]['tickets']
        self.assertNotIn(current, saved)
        self.assertIn(historical, saved)
        self.assertIn(normal, saved)

    def test_waiting_and_processed_candidates_do_not_trigger_payment_notices(self):
        from app import payment_reminder
        self.patch(payment_reminder, 'list_items', return_value=[])
        self.patch(orders.candidate_history, 'submitted_order_ids', return_value={'candidate-test'})
        tick = self.patch(payment_reminder, 'tick')
        add = self.patch(payment_reminder, 'add')
        orders._state_for('test').cold_start_done = True
        orders._process_pending_orders('test', orders._normalize_candidate([
            candidate_order('waiting'), candidate_order('processed')]))
        self.push.assert_not_called()
        add.assert_not_called()
        tick.assert_called_once_with('test', set(), pending_candidate_ids=set())

    def test_unpaid_candidate_is_payment_notice_not_success_notice(self):
        from app import payment_reminder
        self.patch(payment_reminder, 'list_items', return_value=[])
        self.patch(orders.candidate_history, 'submitted_order_ids', return_value={'candidate-test'})
        self.patch(payment_reminder, 'tick')
        self.patch(payment_reminder, 'add')
        orders._state_for('test').cold_start_done = True
        orders._process_pending_orders('test', orders._normalize_candidate([candidate_order('payment')]))
        self.assertEqual(self.push.call_args.args[1], 'payment_pending')
        self.assertIn('候补待支付', self.push.call_args.args[2])

    def test_network_failures_raise_network_notice_not_login_notice(self):
        self.post.side_effect = requests.ConnectionError('offline')
        for _ in range(3):
            self.assertEqual(orders.auto_refresh_one('test'), 'unavailable')
        self.assertEqual(self.push.call_count, 1)
        self.assertEqual(self.push.call_args.args[1], 'network')
        self.assertIsNone(ls.business_failed_state('test'))

    def test_summary_reports_actual_outcomes(self):
        from app import whitelist_store
        self.patch(whitelist_store, 'all_user_ids', return_value=['a','b','c','d','e','f','g'])
        self.patch(orders, 'auto_refresh_one', side_effect=['ok','partial','login_required','unavailable','no_cookies','error','deferred'])
        expected = dict.fromkeys(['ok','partial','login_required','unavailable','no_cookies','error','deferred'], 1)
        self.assertEqual(orders.auto_refresh_all(), {**expected, 'login_only': 0})

    def test_grab_network_failure_never_launches_booking_or_reports_logout(self):
        self.patch(grab, 'resolve_passengers', return_value=['test'])
        self.patch(ls, 'check_session_live', return_value=(False, 'network'))
        self.patch(grab.holiday, 'classify', return_value='outbound')
        self.patch(grab.calendar_overrides, 'get_for', return_value=None)
        record = self.patch(grab.grab_history, 'record', return_value={'status':'error'})
        launch = self.patch(grab.subprocess, 'run')
        result = grab._run_route_locked('test', {'name':'route','mode':'holiday','direction':'home'}, 'route', date.today(), dry_run=True, start_now=False, login_only=False)
        self.assertFalse(result['ok'])
        self.assertEqual(record.call_args.kwargs['status'], 'error')
        launch.assert_not_called()

    def test_api_returns_service_error_not_login_error_for_network(self):
        self.patch(orders, 'query_history', side_effect=requests.Timeout('test'))
        with self.assertRaises(HTTPException) as cm:
            order_api.api_orders_history(user_id='test')
        self.assertEqual(cm.exception.status_code, 502)

    def test_verified_check_user_prevents_fake_logout_during_prolonged_order_errors(self):
        class DayClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 9, 12, 0, 0)

        self.configure_order_io()
        with patch.object(ls, 'datetime', DayClock):
            stale_iso = (DayClock.now() - timedelta(minutes=40)).isoformat(timespec='seconds')
            ls._state_set('test', last_business_ok_at=stale_iso, last_session_verified_at=None, business_failed=False)
            self.assertFalse(ls.is_logged_in('test'))

            self.post.side_effect = [checked(True), requests.Timeout('orders')]
            self.assertEqual(orders.auto_refresh_one('test'), 'unavailable')
            self.mark_ok.assert_not_called()
            state = ls._state_for('test')
            self.assertEqual(state['last_business_ok_at'], stale_iso)
            self.assertIsNotNone(state['last_session_verified_at'])
            self.assertTrue(ls.is_logged_in('test'))

            with patch.object(ls, 'get_cached_passengers', return_value=[]):
                status = ls.login_status('test')
            self.assertTrue(status['logged_in'])
            self.assertTrue(status['last_keepalive_ok'])
            self.assertEqual(status['last_keepalive_at'], state['last_session_verified_at'])

            # 独立核实时间不能触发 30 秒 fresh-ok 宽限，明确判失效时立刻翻未登录并清掉核实时间
            ls.mark_business_failed('test', '12306 确认未登录')
            self.assertIsNone(ls._state_for('test')['last_session_verified_at'])
            self.assertFalse(ls.is_logged_in('test'))

            # logout 同样清空 last_session_verified_at 并返回未登录
            ls._state_set('test', business_failed=False, last_session_verified_at=DayClock.now().isoformat(timespec='seconds'))
            ls.logout('test')
            self.assertIsNone(ls._state_for('test')['last_session_verified_at'])
            self.assertFalse(ls.is_logged_in('test'))

    def test_lenient_grace_and_order_refusal_never_refresh_session_verified_at(self):
        # lenient 宽限放行没有真正核实在线，绝不写入 last_session_verified_at
        ls.mark_business_ok('test')
        ls._state_set('test', last_session_verified_at=None)
        self.post.side_effect = [checked(False), checked(False)]
        self.assertTrue(ls.check_session_with_recovery(self.client, 'test', lenient=True))
        self.assertIsNone(ls._state_for('test')['last_session_verified_at'])

        # 处于订单拒登冷却期时，哪怕 checkUser 返回 True 也不得刷新 last_session_verified_at
        ls._state_set('test', order_login_refused_at=time.monotonic(), last_session_verified_at=None)
        self.post.side_effect = [checked(True)]
        self.assertTrue(ls.check_session_with_recovery(self.client, 'test'))
        self.assertIsNone(ls._state_for('test')['last_session_verified_at'])

    def test_refresh_passport_session_throttles_every_30_minutes_and_saves_only_after_check(self):
        t0 = datetime(2026, 12, 9, 1, 10, 0)

        def post_ok(url, *args, **kwargs):
            if url.endswith('/passport/web/auth/uamtk'):
                self.client.session.cookies.set('uamtk', 'renewed-night-uamtk', domain='kyfw.12306.cn', path='/')
                return response({'result_code': 0, 'newapptk': 'night-newapptk'})
            if url.endswith('/otn/uamauthclient'):
                self.client.session.cookies.set('tk', 'renewed-night-tk', domain='kyfw.12306.cn', path='/')
                return response({'result_code': 0})
            if url.endswith('/otn/login/checkUser'):
                return checked(True)
            raise AssertionError(f'unexpected POST: {url}')

        self.post.side_effect = post_ok
        # 首次 last_passport_refresh_at 为空，应触发 uamtk -> uamauthclient -> checkUser 并落盘
        self.assertEqual(ls.refresh_passport_session('test', now=t0), ('refreshed', None))
        paths = [c.args[0].split('.cn')[-1] for c in self.post.call_args_list]
        self.assertEqual(paths, ['/passport/web/auth/uamtk', '/otn/uamauthclient', '/otn/login/checkUser'])
        self.assertEqual(ls._state_for('test')['last_passport_refresh_at'], '2026-12-09T01:10:00')
        self.assertIsNone(ls._state_for('test')['night_passport_backoff_until'])
        saved = MozillaCookieJar(str(self.path))
        saved.load(ignore_discard=True, ignore_expires=True)
        self.assertTrue(any(c.name == 'uamtk' and c.value == 'renewed-night-uamtk' for c in saved))

        # 未满 30 分钟（29 分 59 秒）直接跳过，0 次网络请求
        self.assertEqual(
            ls.refresh_passport_session('test', now=t0 + timedelta(minutes=29, seconds=59)),
            ('recent', '2026-12-09T01:10:00'),
        )
        self.assertEqual(self.post.call_count, 3)

        # 满 30 分钟再次触发续活
        self.assertEqual(
            ls.refresh_passport_session('test', now=t0 + timedelta(minutes=30)),
            ('refreshed', None),
        )
        self.assertEqual(self.post.call_count, 6)
        self.assertEqual(ls._state_for('test')['last_passport_refresh_at'], '2026-12-09T01:40:00')

        # logout 清空 last_passport_refresh_at 与 night_passport_backoff_until
        ls._state_set('test', night_passport_backoff_until='2026-12-09T05:15:00')
        ls.logout('test')
        self.assertIsNone(ls._state_for('test')['last_passport_refresh_at'])
        self.assertIsNone(ls._state_for('test')['night_passport_backoff_until'])

    def test_refresh_passport_session_backs_off_until_0515_and_preserves_cookies_on_any_failure(self):
        cases = (
            ('maintenance', [response({'result_code': 1, 'result_message': '系统维护中，请稍后再试'})], 'error'),
            ('timeout', [requests.Timeout('night-timeout')], 'error'),
            ('uamtk_rejected', [response({'result_code': 1, 'result_message': '用户未登录'})], 'rejected'),
            ('uamauthclient_rejected', [
                response({'result_code': 0, 'newapptk': 'tmp-tk'}),
                response({'result_code': 1, 'result_message': '登录状态已失效'}),
            ], 'rejected'),
            ('check_user_false', [
                response({'result_code': 0, 'newapptk': 'tmp-tk'}),
                response({'result_code': 0}),
                checked(False),
            ], 'unverified'),
        )
        for name, replies, expected_status in cases:
            with self.subTest(case=name):
                ls.forget_state('test')
                jar = MozillaCookieJar(str(self.path))
                jar.set_cookie(requests.cookies.create_cookie('uamtk', 'original-good-uamtk', domain='kyfw.12306.cn'))
                jar.save(ignore_discard=True, ignore_expires=True)
                before_bytes = self.path.read_bytes()
                self.client.session.cookies.clear()
                self.client.load_cookies()

                seq = list(replies)
                def responder(url, *args, **kwargs):
                    # 模拟失败响应在内存里污染 cookie，验证绝不落盘覆盖原文件
                    self.client.session.cookies.set('uamtk', 'corrupted-in-memory', domain='kyfw.12306.cn', path='/')
                    item = seq.pop(0)
                    if isinstance(item, Exception):
                        raise item
                    return item

                self.post.reset_mock()
                self.post.side_effect = responder
                status, _ = ls.refresh_passport_session('test', now=datetime(2026, 12, 9, 2, 10, 0))
                self.assertEqual(status, expected_status)
                self.assertFalse(self.client.login_verified)
                self.assertEqual(self.path.read_bytes(), before_bytes)
                self.assertIsNone(ls.business_failed_state('test'))
                self.assertEqual(ls._state_for('test')['night_passport_backoff_until'], '2026-12-09T05:15:00')
                self.push.assert_not_called()

                # 当晚 05:14:59 之前均处于退避期，0 次网络重试
                calls_after_fail = self.post.call_count
                self.assertEqual(
                    ls.refresh_passport_session('test', now=datetime(2026, 12, 9, 5, 14, 59)),
                    ('backoff', '2026-12-09T05:15:00'),
                )
                self.assertEqual(self.post.call_count, calls_after_fail)

                # 05:15:00 退避解除，允许再次尝试
                self.client.session.cookies.clear()
                self.client.load_cookies()
                self.post.side_effect = [
                    response({'result_code': 0, 'newapptk': 'morning-tk'}),
                    response({'result_code': 0}),
                    checked(True),
                ]
                self.assertEqual(
                    ls.refresh_passport_session('test', now=datetime(2026, 12, 9, 5, 15, 0)),
                    ('refreshed', None),
                )
                self.assertIsNone(ls._state_for('test')['night_passport_backoff_until'])

    def test_complete_login_rejection_logs_sanitized_result_code_without_leaking_secrets(self):
        # 1. uamtk 被拒：记脱敏 result_code 与公共提示，绝不泄露注入的私密内容，返回文案保持不变
        self.post.side_effect = [
            response({
                'result_code': 1,
                'result_message': '用户未登录 敏感姓名 13812345678 110101199001011234 uamtk=SECRET_COOKIE_VAL',
                'newapptk': 'SECRET_NEWAPPTK_VAL',
            })
        ]
        with self.assertLogs('train.login', 'WARNING') as cap1:
            ok1, msg1 = self.client._complete_login()
        self.assertFalse(ok1)
        self.assertEqual(msg1, '12306 不接受现有登录凭证，请重新扫码')
        joined1 = '\n'.join(cap1.output)
        self.assertIn('result_code=1', joined1)
        self.assertIn('用户未登录', joined1)
        for secret in ('敏感姓名', '13812345678', '110101199001011234', 'SECRET_COOKIE_VAL', 'SECRET_NEWAPPTK_VAL'):
            self.assertNotIn(secret, joined1)

        # 2. uamauthclient 被拒：同样记脱敏 result_code 与公共提示，返回文案保持不变
        self.post.side_effect = [
            response({'result_code': 0, 'newapptk': 'SECRET_TEMP_TOKEN'}),
            response({'result_code': 3, 'result_message': '登录状态已失效，请重新登录 tk=SECRET_TK_999'}),
        ]
        with self.assertLogs('train.login', 'WARNING') as cap2:
            ok2, msg2 = self.client._complete_login()
        self.assertFalse(ok2)
        self.assertEqual(msg2, '12306 未能恢复购票登录，请重新扫码')
        joined2 = '\n'.join(cap2.output)
        self.assertIn('result_code=3', joined2)
        self.assertIn('登录状态已失效', joined2)
        for secret in ('SECRET_TEMP_TOKEN', 'SECRET_TK_999'):
            self.assertNotIn(secret, joined2)

    def test_exchange_saved_login_respects_night_passport_backoff_until(self):
        class NightClock(datetime):
            current = datetime(2026, 12, 9, 2, 30, 0)

            @classmethod
            def now(cls, tz=None):
                return cls.current

        ls._state_set('test', night_passport_backoff_until='2026-12-09T05:15:00')
        with patch.object(ls, 'datetime', NightClock):
            # 1. 退避期内：check_session_live 触发的被动换票直接返回 False，0 次 /uamtk 且不污染冷却时间戳
            self.post.side_effect = [checked(False), checked(False)]
            self.assertEqual(ls.check_session_live('test'), (False, 'logged_out'))
            self.assertEqual(self.post.call_count, 2)
            self.assertIsNone(ls._state_for('test')['last_recovery_attempt_at'])

            # 2. 退避期内：recover_order_login 同样遵守退避，不绕过熔断发 /uamtk
            self.post.reset_mock()
            with self.assertRaises(ls.LoginRequiredError):
                ls.recover_order_login(self.client, 'test')
            self.post.assert_not_called()

            # 3. 到达 05:15:00 退避到期（无其他拒登冷却时），正常恢复并清掉 night_passport_backoff_until
            ls._state_set('test', order_login_refused_at=None, business_failed=False)
            NightClock.current = datetime(2026, 12, 9, 5, 15, 0)
            self.post.side_effect = [
                checked(False),
                checked(False),
                response({'result_code': 0, 'newapptk': 'morning-token'}),
                response({'result_code': 0}),
                checked(True),
            ]
            self.assertEqual(ls.check_session_live('test'), (True, None))
            self.assertIsNone(ls._state_for('test')['night_passport_backoff_until'])

    def test_recover_order_login_supports_non_session_client_and_saves_atomically(self):
        # 模拟抢票子进程的非 SessionClient 实例（共享同一 requests.Session，初始无 recovered_login）
        plain_client = SimpleNamespace(
            cfg=SimpleNamespace(session_file=self.path, request_timeout_seconds=1),
            session=self.client.session,
        )
        self.assertFalse(isinstance(plain_client, ls.SessionClient))
        self.assertFalse(hasattr(plain_client, 'recovered_login'))

        def post_recover(url, *args, **kwargs):
            if url.endswith('/passport/web/auth/uamtk'):
                plain_client.session.cookies.set('uamtk', 'renewed-plain-uamtk', domain='kyfw.12306.cn', path='/')
                return response({'result_code': 0, 'newapptk': 'plain-newapptk'})
            if url.endswith('/otn/uamauthclient'):
                plain_client.session.cookies.set('tk', 'renewed-plain-tk', domain='kyfw.12306.cn', path='/otn')
                return response({'result_code': 0})
            if url.endswith('/otn/login/checkUser'):
                return checked(True)
            raise AssertionError(f'unexpected POST: {url}')

        self.post.side_effect = post_recover
        ls.recover_order_login(plain_client, 'test')
        self.assertTrue(plain_client.recovered_login)
        self.assertTrue(plain_client.login_verified)
        saved = MozillaCookieJar(str(self.path))
        saved.load(ignore_discard=True, ignore_expires=True)
        self.assertTrue(any(c.name == 'uamtk' and c.value == 'renewed-plain-uamtk' for c in saved))
        self.assertTrue(any(c.name == 'tk' and c.value == 'renewed-plain-tk' for c in saved))

        # 拒绝时抛出 LoginRequiredError 且绝不覆写磁盘旧凭证
        before_bytes = self.path.read_bytes()
        ls._state_set('test', order_login_refused_at=None, last_recovery_attempt_at=None)
        plain_rejected = SimpleNamespace(
            cfg=SimpleNamespace(session_file=self.path, request_timeout_seconds=1),
            session=self.client.session,
        )
        self.post.side_effect = [response({'result_code': 1, 'result_message': '用户未登录'})]
        with self.assertRaises(ls.LoginRequiredError):
            ls.recover_order_login(plain_rejected, 'test')
        self.assertFalse(getattr(plain_rejected, 'recovered_login', False))
        self.assertEqual(self.path.read_bytes(), before_bytes)


if __name__ == '__main__':
    unittest.main(verbosity=2)
