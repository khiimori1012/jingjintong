"""只用模拟订单验证核对结果，不联网、不下单、不发通知。"""
import json
import tempfile
import unittest
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app import (booking_session, candidate_history, config, grab_history, login_service, notifier,
                 order_history, payment_reminder, routes_store, trip_guard, whitelist_store)
from app.routers import orders


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 10, 27, 20, 0, 0)


class OrderReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.uid = 'reconcile-test'
        self.start, self.end = date(2026, 10, 1), date(2026, 11, 26)
        self.attempt = {'id': 'attempt-1', 'order_id': 'ORDER1', 'target_date': '2026-11-08',
                        'train_no': 'C2594', 'status': 'success', 'dry_run': False,
                        'finished_at': '2026-10-25T16:00:43'}
        for target, name, value in [
            (config, 'USERS_DIR', Path(self.temp.name)),
            (order_history, 'datetime', Clock),
            (login_service, 'authed_session', lambda uid: nullcontext(object())),
            (order_history, '_preflight_orders', lambda *args: None),
            (login_service, 'mark_business_ok', lambda *args: None),
        ]:
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        for name in ('_fetch_history_chunk', '_fetch_pending', '_fetch_candidate'):
            p = patch.object(order_history, name, return_value=[])
            setattr(self, name, p.start())
            self.addCleanup(p.stop)
        self.addCleanup(lambda: grab_history._stores.pop(self.uid, None))
        self.addCleanup(lambda: candidate_history._stores.pop(self.uid, None))
        self.addCleanup(lambda: grab_history._migrated_users.discard(self.uid))
        self.addCleanup(lambda: order_history._user_states.pop(self.uid, None))
        self.write_attempts([self.attempt])

    def write_attempts(self, attempts):
        p = config.user_grab_history_file(self.uid)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({'history': attempts}))

    def pending(self, **extra):
        return {'sequence_no': 'ORDER1', 'train_code_name': 'C2594',
                'start_train_date_page': '2026-11-08 20:17',
                'ticket_status_name': '待支付', **extra}

    def completed(self, status='已出票'):
        return {'sequence_no': 'ORDER1', 'tickets': [{
            'train_code_name': 'C2594', 'start_train_date_page': '2026-11-08 20:17',
            'ticket_status_name': status, 'passenger_name': '测试',
        }]}

    def query(self, **kwargs):
        return order_history.query_history(self.uid, self.start, self.end, force=True, merge=True, **kwargs)

    def check(self, result):
        return result['order_checks']['attempt-1']

    def test_pending_then_missing_saves_actual_result_without_inventing_cause(self):
        self._fetch_pending.return_value = [self.pending()]
        self.assertEqual(self.check(self.query())['state'], 'found')
        self._fetch_pending.return_value = []
        result = self.query()
        self.assertEqual(result['tickets'], [])
        check = self.check(result)
        self.assertEqual(check['state'], 'not_found')
        self.assertEqual(check['checked_at'], '2026-10-27T20:00:00')
        self.assertIn('原因未知', check['reason'])
        self.assertNotIn('取消', check['reason'])
        self.assertNotIn('付款失败', check['reason'])
        self.assertEqual(json.loads(config.user_grab_history_file(self.uid).read_text())['history'], [self.attempt])

    def test_missing_then_paid_is_rechecked_and_becomes_found(self):
        self.query()
        self._fetch_history_chunk.return_value = [self.completed()]
        result = self.query()
        self.assertEqual(self.check(result)['state'], 'found')
        self.assertEqual(result['tickets'][0]['status'], '已出票')

    def test_old_paid_ticket_cannot_override_fresh_missing_result(self):
        self._fetch_history_chunk.return_value = [self.completed()]
        self.query()
        self._fetch_history_chunk.return_value = []
        result = self.query()
        self.assertEqual(result['tickets'], [])
        self.assertEqual(self.check(result)['state'], 'not_found')

    def test_explicit_terminal_results_are_preserved(self):
        for status in ('已取消', '支付失败', '已退票', '已改签'):
            with self.subTest(status=status):
                self._fetch_history_chunk.return_value = [self.completed(status)]
                result = self.query()
                self.assertEqual(self.check(result)['state'], 'found')
                self.assertEqual([t['status'] for t in result['tickets']], [status])

    def test_network_failure_invalidates_previous_missing_result(self):
        previous = self.query()
        self._fetch_pending.side_effect = OSError('offline')
        with self.assertRaises(OSError):
            self.query()
        result = order_history.cached_history(self.uid, self.start, self.end)
        check = self.check(result)
        self.assertEqual(check['state'], 'unverified')
        self.assertIsNone(check['checked_at'])
        self.assertIn('查询失败', check['reason'])
        self.assertEqual(result['fetched_at'], previous['fetched_at'])

    def test_network_failure_keeps_last_verified_order_for_display(self):
        self._fetch_history_chunk.return_value = [self.completed()]
        verified_at = self.check(self.query())['checked_at']
        self._fetch_pending.side_effect = OSError('offline')
        with self.assertRaises(OSError):
            self.query()
        cached = order_history.cached_history(self.uid, self.start, self.end)
        self.assertEqual(self.check(cached)['state'], 'found')
        self.assertEqual(self.check(cached)['checked_at'], verified_at)
        self.assertIn('查询失败', self.check(cached)['refresh_error'])
        self.assertEqual(cached['tickets'][0]['status'], '已出票')
        self.assertFalse(cached['guard_complete'])
        self.assertEqual(cached['fresh_tickets'], [])

    def test_positive_ordinary_order_can_be_verified_without_candidate_result(self):
        self._fetch_history_chunk.return_value = [self.completed()]
        self._fetch_candidate.side_effect = OSError('offline')
        result = self.query()
        self.assertEqual(self.check(result)['state'], 'found')
        self.assertNotIn('refresh_error', self.check(result))
        self.assertTrue(result['partial'])
        self.assertFalse(result['guard_complete'])

    def test_returned_order_is_recognized_even_if_booked_before_window(self):
        self._fetch_history_chunk.return_value = [self.completed()]
        self.start = date(2026, 11, 1)
        self.assertEqual(self.check(self.query())['state'], 'found')

    def test_login_failure_is_saved_as_unverified(self):
        with patch.object(order_history, '_preflight_orders', side_effect=login_service.LoginRequiredError('expired')):
            with self.assertRaises(login_service.LoginRequiredError):
                self.query()
        check = self.check(order_history.cached_history(self.uid, self.start, self.end))
        self.assertEqual(check['state'], 'unverified')
        self.assertIn('登录失效', check['reason'])

    def test_removed_login_credentials_invalidate_previous_result(self):
        self.query()
        with patch.object(login_service, 'session_cookies_path', return_value=Path(self.temp.name) / 'missing'), \
                patch.object(order_history, 'date') as clock_date:
            clock_date.today.return_value = date(2026, 10, 27)
            self.assertEqual(order_history.auto_refresh_one(self.uid), 'no_cookies')
        check = self.check(order_history.cached_history(self.uid, self.start, self.end))
        self.assertEqual(check['state'], 'unverified')
        self.assertIn('尚未登录', check['reason'])

    def test_partial_query_never_reports_missing(self):
        self.query()
        self._fetch_candidate.side_effect = OSError('offline')
        result = self.query()
        self.assertTrue(result['partial'])
        self.assertEqual(self.check(result)['state'], 'unverified')

    def test_pending_query_must_be_included_before_reporting_missing(self):
        result = self.query(include_pending=False)
        self.assertEqual(self.check(result)['state'], 'unverified')
        self._fetch_pending.assert_not_called()

    def test_missing_or_out_of_range_submission_time_is_not_negative_evidence(self):
        for value in (None, '2026-09-01T16:00:00', '2026-10-27T20:00:01'):
            self.write_attempts([{**self.attempt, 'finished_at': value}])
            self.assertEqual(self.check(self.query())['state'], 'unverified')

    def test_missing_order_number_cannot_be_reconciled(self):
        self.write_attempts([{**self.attempt, 'order_id': None}])
        self.assertEqual(self.check(self.query())['state'], 'unverified')

    def test_incomplete_same_order_or_unknown_order_id_is_not_absence(self):
        for raw in ({'sequence_no': 'ORDER1'}, {'unrecognized_field': 'value'}):
            self._fetch_pending.return_value = [raw]
            self.assertEqual(self.check(self.query())['state'], 'unverified')

    def test_same_order_wrong_journey_is_not_absence(self):
        self._fetch_pending.return_value = [self.pending(train_code_name='C2596')]
        self.assertEqual(self.check(self.query())['state'], 'unverified')

    def test_new_submission_during_query_is_not_marked_missing(self):
        def add_attempt(*args):
            self.write_attempts([self.attempt, {**self.attempt, 'id': 'attempt-2', 'order_id': 'ORDER2'}])
            return []
        self._fetch_pending.side_effect = add_attempt
        result = self.query()
        self.assertNotIn('attempt-2', result['order_checks'])

    def test_dry_runs_and_failed_attempts_are_ignored(self):
        self.write_attempts([{**self.attempt, 'dry_run': True},
                             {**self.attempt, 'id': 'attempt-2', 'status': 'failed'}])
        self.assertEqual(self.query()['order_checks'], {})

    def test_cache_read_does_not_create_negative_evidence_or_access_railway(self):
        order_history._write_cache(self.uid, {'tickets': [], 'range': ['2026-10-01', '2026-11-26'],
                                              'fetched_at': '2026-10-27T20:00:00'})
        result = order_history.query_history(self.uid, self.start, self.end, merge=True)
        self.assertTrue(result['from_cache'])
        self.assertEqual(result['order_checks'], {})
        self._fetch_history_chunk.assert_not_called()
        self._fetch_pending.assert_not_called()

    def test_poll_endpoint_only_reads_saved_result(self):
        expected = self.query()['order_checks']
        with patch.object(order_history, 'query_history') as live:
            result = orders.api_orders_history(start=self.start.isoformat(), end=self.end.isoformat(),
                                                cached_only=True, user_id=self.uid)
        live.assert_not_called()
        self.assertEqual(result['order_checks'], expected)

    def register_test_payment(self, *, order_no='ORDER1'):
        class PaymentClock(datetime):
            current = datetime.combine(date.today(), datetime.min.time()).replace(hour=16, minute=15, second=41)

            @classmethod
            def now(cls, tz=None):
                return cls.current

        self.clock = PaymentClock
        self.start = date.today() - timedelta(days=7)
        self.end = date.today() + timedelta(days=30)
        self.target = (date.today() + timedelta(days=14)).isoformat()
        self.route = {
            'name': trip_guard.TEST_PAYMENT_ROUTE, 'mode': 'daily', 'enabled': True,
            'from': '天津', 'to': '北京南', 'trains': ['C2206'], 'passengers': ['测试'],
        }
        self.write_attempts([])
        for obj, attr, value in ((order_history, 'datetime', self.clock), (trip_guard, 'datetime', self.clock),
                                 (routes_store, 'get_route', lambda uid, name: self.route)):
            p = patch.object(obj, attr, value)
            p.start()
            self.addCleanup(p.stop)
        trip_guard.begin_confirmation(self.uid, self.route, self.target, 'ordinary')
        trip_guard.track_test_payment(self.uid, self.route, 'C2206', {'orderId': order_no})

    def test_test_order_releases_only_its_own_stale_payment_after_deadline(self):
        self.register_test_payment()
        pending = self.pending(start_train_date_page=self.target + ' 08:01', train_code_name='C2206')
        self._fetch_pending.return_value = [pending, dict(pending, sequence_no='OTHER')]
        trip_guard.observe_orders(self.uid, self.query())
        self._fetch_pending.return_value = [dict(pending, sequence_no='OTHER')]
        self.clock.current += timedelta(minutes=30, seconds=-1)
        trip_guard.observe_orders(self.uid, self.query())
        before = trip_guard.snapshot(self.uid)
        self.assertTrue(next(t for t in before['seen'].values() if t['order_no'] == 'ORDER1')['missing'])
        self.assertIn('pending_submission', before)
        self.clock.current += timedelta(seconds=1)
        self.query()
        after = trip_guard.snapshot(self.uid)
        self.assertNotIn('pending_submission', after)
        self.assertEqual(after['test_payment_orders'], {})
        self.assertEqual(after['seen'], {k: t for k, t in before['seen'].items() if t['order_no'] == 'OTHER'})

    def test_query_started_before_deadline_cannot_release_even_if_it_finishes_after(self):
        self.register_test_payment()
        self.clock.current += timedelta(minutes=30, seconds=-1)

        def finish_after_deadline(*args):
            self.clock.current += timedelta(seconds=2)
            return []

        self._fetch_pending.side_effect = finish_after_deadline
        self.query()
        self.assertIn('pending_submission', trip_guard.snapshot(self.uid))

    def test_official_deadline_is_used_after_pending_order_disappears(self):
        self.register_test_payment()
        deadline = self.clock.current + timedelta(minutes=45)
        self._fetch_pending.return_value = [self.pending(start_train_date_page=self.target + ' 08:01',
                                                        lose_time=deadline.isoformat(sep=' ') + '+08:00')]
        self.query()
        self._fetch_pending.return_value = []
        self.clock.current += timedelta(minutes=31)
        self.query()
        state = trip_guard.snapshot(self.uid)
        self.assertIn('pending_submission', state)
        self.assertEqual(state['test_payment_orders']['ORDER1']['recheck_at'], deadline.isoformat())
        self.clock.current = deadline
        self.query()
        self.assertNotIn('pending_submission', trip_guard.snapshot(self.uid))

    def test_paid_ticket_replaces_only_its_stale_unpaid_record(self):
        self.register_test_payment()
        self._fetch_pending.return_value = [self.pending(start_train_date_page=self.target + ' 08:01')]
        trip_guard.observe_orders(self.uid, self.query())
        self.clock.current += timedelta(minutes=31)
        self._fetch_pending.return_value = []
        paid = self.completed()
        paid['tickets'][0].update(start_train_date_page=self.target + ' 08:01', train_code_name='C2206',
                                  from_station_name='天津', to_station_name='北京南')
        self._fetch_history_chunk.return_value = [paid]
        self.query()
        state = trip_guard.snapshot(self.uid)
        self.assertNotIn('pending_submission', state)
        self.assertEqual([t['status'] for t in state['seen'].values()], ['已出票'])

    def test_expired_test_order_stays_protected_when_pending_or_unverified(self):
        self.register_test_payment()
        self.clock.current += timedelta(minutes=31)
        for rows in ([self.pending(start_train_date_page=self.target + ' 08:01')],
                     [self.pending(sequence_no=None, start_train_date_page=self.target + ' 08:01')]):
            with self.subTest(rows=rows):
                self._fetch_pending.return_value = rows
                self.query()
                self.assertIn('pending_submission', trip_guard.snapshot(self.uid))
        self._fetch_pending.return_value = []
        self._fetch_candidate.side_effect = OSError('offline')
        self.assertTrue(self.query()['partial'])
        self.assertIn('pending_submission', trip_guard.snapshot(self.uid))
        self._fetch_pending.side_effect = OSError('offline')
        with self.assertRaises(OSError):
            self.query()
        self.assertIn('pending_submission', trip_guard.snapshot(self.uid))

    def test_old_submission_without_receipt_remains_protected(self):
        self.register_test_payment(order_no=None)
        self.clock.current += timedelta(minutes=31)
        self.query()
        self.assertIn('pending_submission', trip_guard.snapshot(self.uid))

    def test_background_due_check_waits_for_booking_and_then_reuses_regular_query(self):
        self.register_test_payment()
        receipt_time = self.clock.current
        state = order_history._state_for(self.uid)
        state.next_background_refresh_at = receipt_time + timedelta(minutes=36)
        state.last_background_query_started_at = receipt_time + timedelta(minutes=27)
        cookie_file = Path(self.temp.name) / 'fake-session'
        cookie_file.touch()
        with patch.object(whitelist_store, 'all_user_ids', return_value=[self.uid]), \
                patch.object(payment_reminder, 'list_items', return_value=[]), \
                patch.object(login_service, 'session_cookies_path', return_value=cookie_file), \
                patch.object(order_history, '_process_pending_orders'), \
                patch.object(order_history, '_send_saved_candidate_notices'), \
                patch.object(trip_guard, 'refresh_plans'):
            self.clock.current = receipt_time.replace(second=0) + timedelta(minutes=30)
            order_history.auto_refresh_due()
            self._fetch_pending.assert_not_called()
            self.clock.current += timedelta(minutes=1)
            with booking_session.booking(self.uid):
                self.assertEqual(order_history.auto_refresh_due()['deferred'], 1)
                self._fetch_pending.assert_not_called()
            self.assertEqual(order_history.auto_refresh_due()['ok'], 1)
            self._fetch_pending.assert_called_once()
            self.assertNotIn('pending_submission', trip_guard.snapshot(self.uid))
            self.assertEqual(order_history.auto_refresh_due()['ok'], 0)


    def write_candidate_submission(self):
        config.user_candidate_history_file(self.uid).write_text(json.dumps({
            'attempts': [{'ok': True, 'dry_run': False, 'order_no': 'HB1'}]}))

    def test_web_refresh_saves_order_checks_and_candidate_notice_together(self):
        self.write_candidate_submission()
        waiting = {'order_no': 'HB1', 'date': '2026-11-08', 'train_code': 'C2594',
                   'passenger_name': '测试', 'is_candidate': True, 'is_pending': True,
                   'candidate_stage': 'waiting'}
        fulfilled = {**waiting, 'is_pending': False, 'candidate_stage': 'processed',
                     'candidate_outcome': 'fulfilled'}
        order_history._write_cache(self.uid, {'tickets': [waiting]})
        self._fetch_pending.return_value = [self.pending()]
        self._fetch_candidate.return_value = [fulfilled]
        with patch.object(order_history, '_normalize_candidate', side_effect=lambda rows: rows), \
                patch.object(notifier, 'skip_reason', return_value=None), \
                patch.object(notifier, 'push', return_value={'results': {'serverchan': True}}) as push:
            result = self.query()
            self.assertEqual(self.check(result)['state'], 'found')
            saved = order_history._read_cache(self.uid)
            self.assertEqual(saved['order_checks'], result['order_checks'])
            self.assertFalse(saved['candidate_notifications']['HB1:candidate_success']['accepted'])
            with patch.object(order_history, 'query_history') as live:
                cached = orders.api_orders_history(start=self.start.isoformat(), end=self.end.isoformat(),
                                                   cached_only=True, user_id=self.uid)
            live.assert_not_called()
            self.assertEqual(cached['order_checks'], result['order_checks'])
            push.assert_not_called()
            order_history._send_saved_candidate_notices(self.uid)
            self.query()
            order_history._send_saved_candidate_notices(self.uid)
            push.assert_called_once()
            saved = order_history._read_cache(self.uid)
            self.assertEqual(saved['order_checks'], result['order_checks'])
            self.assertTrue(saved['candidate_notifications']['HB1:candidate_success']['accepted'])

    def seed_saved_notice(self):
        self.write_candidate_submission()
        self.query()
        cache = order_history._read_cache(self.uid)
        cache['candidate_notifications'] = {'HB1:candidate_success': {
            'event': 'candidate_success', 'title': '模拟候补兑现', 'body': '模拟内容', 'accepted': False}}
        order_history._write_cache(self.uid, cache)

    def test_query_failure_updates_order_check_and_still_sends_saved_notice(self):
        self.seed_saved_notice()
        cookie = Path(self.temp.name) / 'synthetic-cookie'
        cookie.touch()
        self._fetch_pending.side_effect = OSError('offline')
        with patch.object(login_service, 'session_cookies_path', return_value=cookie), \
                patch.object(order_history, '_record_network_fail'), \
                patch.object(order_history, 'date') as clock_date, \
                patch.object(notifier, 'skip_reason', return_value=None), \
                patch.object(notifier, 'push', return_value={'results': {'serverchan': True}}) as push:
            clock_date.today.return_value = date(2026, 10, 27)
            self.assertEqual(order_history.auto_refresh_one(self.uid), 'unavailable')
            self.assertEqual(order_history.auto_refresh_one(self.uid), 'unavailable')
            push.assert_called_once()
        saved = order_history._read_cache(self.uid)
        self.assertEqual(self.check(saved)['state'], 'unverified')
        self.assertIn('查询失败', self.check(saved)['reason'])
        self.assertTrue(saved['candidate_notifications']['HB1:candidate_success']['accepted'])

    def test_missing_login_updates_order_check_and_retries_failed_saved_notice(self):
        self.seed_saved_notice()
        with patch.object(login_service, 'session_cookies_path', return_value=Path(self.temp.name) / 'missing'), \
                patch.object(order_history, 'date') as clock_date, \
                patch.object(notifier, 'skip_reason', return_value=None), \
                patch.object(notifier, 'push', side_effect=[{'results': {'serverchan': False}},
                                                         {'results': {'serverchan': True}}]) as push:
            clock_date.today.return_value = date(2026, 10, 27)
            self.assertEqual(order_history.auto_refresh_one(self.uid), 'no_cookies')
            saved = order_history._read_cache(self.uid)
            self.assertEqual(self.check(saved)['state'], 'unverified')
            self.assertIn('尚未登录', self.check(saved)['reason'])
            self.assertFalse(saved['candidate_notifications']['HB1:candidate_success']['accepted'])
            self.assertEqual(order_history.auto_refresh_one(self.uid), 'no_cookies')
            self.assertEqual(order_history.auto_refresh_one(self.uid), 'no_cookies')
            self.assertEqual(push.call_count, 2)
        saved = order_history._read_cache(self.uid)
        self.assertTrue(saved['candidate_notifications']['HB1:candidate_success']['accepted'])


if __name__ == '__main__':
    unittest.main()
