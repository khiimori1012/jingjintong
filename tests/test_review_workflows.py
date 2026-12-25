"""候补、通知、首次查票、超时与路由的离线回归测试。"""
import asyncio
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import requests
from fastapi import FastAPI
from app import config as cfg, candidate_purchase as cp, order_history as oh, login_service as ls
from app import notifier, payment_reminder as payment, routes_store, grab_runner, grab_history, candidate_history
from app import train_query, scheduling
from app import trip_guard
from app.routers import routes, holiday, orders
from app.auth import require_owner

ACCEPTED = {'results': {'serverchan': True}}
REJECTED = {'results': {'serverchan': False}}


def response(payload, text=''):
    return SimpleNamespace(ok=True, json=lambda: copy.deepcopy(payload), text=text, raise_for_status=lambda: None)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.uid = 'workflow-user'
        self.target = (date.today() + timedelta(days=7)).isoformat()
        self.route = {'name': 'route-a', 'from': '甲站', 'to': '乙站', 'trains': ['G1'], 'passengers': ['甲'],
                      'start_at': '12:45:00', 'enabled': True, 'use_candidate': True}
        self.patch(cfg, 'USERS_DIR', self.base / 'users')
        self.patch(cfg, 'RUNTIME_USERS_DIR', self.base / 'runtime')
        self.patch(cfg, 'LOG_USERS_DIR', self.base / 'logs')
        for module, name in ((cp, '_attempted_keys'), (cp, '_submission_locks'), (oh, '_user_states'),
                             (payment, '_stores'), (grab_history, '_stores'), (candidate_history, '_stores')):
            self.patch(module, name, {})
        self.patch(grab_history, '_migrated_users', set())
        self.push = self.mock(notifier, 'push', return_value=copy.deepcopy(ACCEPTED))
        self.mock(notifier, 'skip_reason', return_value=None)
        self.mock(requests.sessions.Session, 'request', side_effect=AssertionError('禁止真实网络'))
        cookie = cfg.user_session_cookies_file(self.uid)
        cookie.parent.mkdir(parents=True)
        cookie.write_text('synthetic')

    def patch(self, obj, name, value):
        p = patch.object(obj, name, value)
        self.addCleanup(p.stop)
        return p.start()

    def mock(self, obj, name, **kwargs):
        p = patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def fresh(self, tickets=None, **kw):
        return {'tickets': tickets or [], 'from_cache': False, 'partial': False, 'warnings': [], **kw}

    def candidate_client(self, confirm, *, queue=None):
        # 每个模拟场景都有独立的最终提交记录；同一场景的连续调用仍共用记录。
        (cfg.user_data_dir(self.uid) / 'trip_guard.json').unlink(missing_ok=True)
        payloads = {
            'submitOrderRequest': {'status': True, 'data': {'flag': True}},
            'getPassengerDTOs': {'status': True, 'data': {'normal_passengers': [{
                'passenger_name': '甲', 'passenger_type': '1', 'passenger_id_type_code': '1',
                'passenger_id_no': 'synthetic-id', 'allEncStr': 'synthetic-enc'}]}},
            'passengerInitApi': {'status': True, 'data': {'hbTrainList': [{
                'station_train_code': 'G1', 'train_date': self.target, 'seat_type_code': 'O'}], 'jzdhDiffSelect': ['360']}},
            'confirmHB': confirm,
            'queryQueue': queue if queue is not None else {'status': True, 'data': {'flag': True, 'status': '1'}},
        }
        def post(url, **kw):
            value = payloads[url.rsplit('/', 1)[-1]]
            if isinstance(value, Exception):
                raise value
            return response(value)
        client = SimpleNamespace(cfg=SimpleNamespace(request_timeout_seconds=1), session=SimpleNamespace(get=Mock(), post=Mock(side_effect=post)))
        self.mock(cp, '_stations_map', return_value={'甲站': 'AAA', '乙站': 'BBB'})
        self.mock(ls, 'authed_session', return_value=nullcontext(client))
        self.mock(ls, 'check_session_with_recovery', return_value=True)
        self.mock(cp, '_find_target_ticket', return_value={'secret_str': 'fake', 'station_train_code': 'G1'})
        self.mock(oh, 'query_history', return_value=self.fresh())
        self.mock(oh, 'query_guard_orders', return_value=self.fresh())
        return client

    def test_incomplete_candidate_confirmation_never_releases_repeat_protection(self):
        for payload in ({}, [], 'text', {'status': True, 'data': {}}, {'status': False}, {'status': True, 'data': {'flag': True, 'msg': 'unknown'}}):
            with self.subTest(payload=payload):
                cp._attempted_keys.clear()
                client = self.candidate_client(payload)
                first = cp.try_book_for_route(self.uid, self.route, self.target)
                second = cp.try_book_for_route(self.uid, self.route, self.target)
                self.assertEqual(first['step'], 'confirm_uncertain')
                self.assertEqual(second['step'], 'dedup')
                self.assertEqual(sum(c.args[0].endswith('/confirmHB') for c in client.session.post.call_args_list), 1)

    def test_confirm_network_failure_and_bad_queue_keep_protection(self):
        for confirm, queue in ((requests.Timeout('synthetic'), None),
                               ({'status': True, 'data': {'flag': True}}, {'status': False, 'data': {'flag': False, 'status': -1}})):
            with self.subTest(confirm=confirm):
                cp._attempted_keys.clear()
                self.candidate_client(confirm, queue=queue)
                result = cp.try_book_for_route(self.uid, self.route, self.target)
                self.assertIn(result['step'], ('confirm_uncertain', 'queue_uncertain'))
                self.assertEqual(cp.try_book_for_route(self.uid, self.route, self.target)['step'], 'dedup')

    def test_explicit_rejection_allows_retry_only_after_another_order_check(self):
        client = self.candidate_client({'status': True, 'data': {'flag': False, 'msg': '明确拒绝'}})
        for _ in range(2):
            self.assertEqual(cp.try_book_for_route(self.uid, self.route, self.target)['step'], 'confirmHB')
        self.assertEqual(oh.query_history.call_count, 2)
        self.assertEqual(oh.query_guard_orders.call_count, 0)
        self.assertEqual(sum(c.args[0].endswith('/confirmHB') for c in client.session.post.call_args_list), 2)

    def test_manual_candidate_checks_existing_orders_and_incomplete_queries(self):
        self.mock(routes_store, 'get_route', return_value=self.route)
        submit = self.mock(cp, '_submit_for_route', return_value={'ok': True})
        for result in (self.fresh([{'is_pending': True, 'order_no': 'existing'}]),
                       self.fresh(partial=True), self.fresh(from_cache=True)):
            with self.subTest(result=result), patch.object(oh, 'query_history', return_value=result) as query:
                returned = routes.api_try_candidate('route-a', target_date=self.target, dry_run=False, user_id=self.uid)
                self.assertEqual(returned['step'], 'order_check')
                self.assertTrue(query.call_args.kwargs['force'])
                self.assertTrue(query.call_args.kwargs['include_pending'])
        submit.assert_not_called()

    def test_automatic_candidate_uses_the_same_existing_order_guard(self):
        with patch.object(oh, 'query_history', return_value=self.fresh([{'is_pending': True}])), \
                patch.object(cp, '_submit_for_route') as submit:
            grab_runner._try_candidate_after_failure(self.uid, self.route, self.target)
        submit.assert_not_called()
        self.assertIn('候补暂未提交', self.push.call_args.args[2])

    def test_candidate_history_and_notification_agree(self):
        stamp = datetime.now().isoformat(timespec='seconds')
        grab = grab_history.record(
            user_id=self.uid, route=self.route, target_date=self.target, started_at=stamp,
            finished_at=stamp, status='failed', dry_run=False, log_file=None, log_text=None,
        )
        for step, msg, label in (
            ('confirm_uncertain', '回复不完整', '候补待核实'),
            ('queue_uncertain', '排队超时', '候补待核实'),
            ('confirmHB', '网络/解析异常: timeout', '候补待核实'),  # 旧版记录
            ('confirmHB', '12306 拒绝: 不接受请求', '候补未成功'),
            ('queryQueue', '排队失败', '候补未成功'),
            ('order_check', '需先核对已有订单', '候补暂未提交'),
        ):
            result = {'ok': False, 'step': step, 'msg': msg}
            with self.subTest(step=step, msg=msg), patch.object(cp, 'try_book_for_route', return_value=result):
                grab_runner._try_candidate_after_failure(self.uid, self.route, self.target, grab_entry_id=grab['id'])
                entry, = orders.api_grab_history_by_date(self.target, user_id=self.uid)['history']
                candidate = entry['candidate']
                self.assertEqual(candidate['status_label'], label)
                self.assertIn(label, self.push.call_args.args[2])
                if label == '候补待核实':
                    self.assertIn('12306', candidate['verification_hint'])
                    self.assertIn('候补订单', candidate['verification_hint'])
                    self.assertIn(candidate['verification_hint'], self.push.call_args.args[3])
                else:
                    self.assertFalse(candidate['verification_hint'])

    def test_new_process_still_checks_official_orders_before_manual_candidate(self):
        cp._attempted_keys.clear()
        self.mock(routes_store, 'get_route', return_value=self.route)
        ticket = {'date': self.target, 'train_code': 'G1', 'from_station': '甲站', 'to_station': '乙站',
                  'passenger_name': '甲', 'is_candidate': True, 'candidate_stage': 'waiting'}
        with patch.object(oh, 'query_history', return_value=self.fresh([ticket])), patch.object(cp, '_submit_for_route') as submit:
            result = routes.api_try_candidate('route-a', target_date=self.target, dry_run=False, user_id=self.uid)
        self.assertEqual(result['step'], 'order_check')
        submit.assert_not_called()

    def add_reminder(self, oid, source):
        item = payment.add(user_id=self.uid, order_id=oid, source=source, route_name='route-a', train_no='G1',
                           from_station='甲站', to_station='乙站', target_date=self.target,
                           departure_time=None, seat_label=None, passenger='甲')
        data = payment._read(self.uid)
        for row in data['items']:
            if row['order_id'] == oid:
                row['next_remind_at'] = (datetime.now() - timedelta(minutes=1)).isoformat()
        payment._write(self.uid, data)
        return next(row for row in data['items'] if row['order_id'] == oid)

    def record_grab(self, oid):
        now = datetime.now().isoformat()
        grab_history.record(user_id=self.uid, route=self.route, target_date=self.target,
                            started_at=now, finished_at=now, status='auto', dry_run=False,
                            log_file=None, log_text=f'抢票成功，订单号: {oid}')

    def record_candidate(self, oid, *, uid=None, ok=True, dry_run=False):
        now = datetime.now().isoformat()
        candidate_history.record(user_id=uid or self.uid, route=self.route, target_date=self.target,
                                 started_at=now, finished_at=now, trigger='grab_failed', dry_run=dry_run,
                                 result={'ok': ok, 'step': 'queryQueue', 'order_no': oid})

    def test_tool_and_official_app_orders_on_the_same_trip(self):
        self.record_grab('TOOL123')
        self.candidate_client({'status': True, 'data': {'flag': True}}, queue={
            'status': True, 'data': {'flag': True, 'status': '1', 'order': {
                'reserve_no': 'TOOLHB', 'sequence_no': 'NOT-THE-CANDIDATE-NUMBER'}}})
        self.mock(routes_store, 'get_route', return_value=self.route)
        reply = routes.api_try_candidate('route-a', target_date=self.target, dry_run=False, user_id=self.uid)
        self.assertEqual(reply.get('order_no'), 'TOOLHB')
        self.assertEqual(self.push.call_args.args[1], 'candidate_submitted')
        self.push.reset_mock()
        base = {'date': self.target, 'train_code': 'G1', 'passenger_name': '甲',
                'from_station': '甲站', 'to_station': '乙站', 'is_pending': True}
        ordinary = [dict(base, order_no=oid) for oid in ('APP123', 'TOOL123')]
        candidates = [dict(base, order_no=oid, is_candidate=True, requires_payment=True,
                           candidate_stage='payment') for oid in ('APPHB', 'TOOLHB')]
        oh._process_pending_orders(self.uid, ordinary + candidates)
        self.assertEqual([c.args[1] for c in self.push.call_args_list], ['payment_pending'] * 2)
        self.assertIn('TOOL123', self.push.call_args_list[0].args[3])
        self.assertIn('TOOLHB', self.push.call_args_list[1].args[3])
        self.assertEqual({r['order_id'] for r in payment.list_items(self.uid)}, {'TOOL123', 'TOOLHB'})
        self.push.reset_mock()
        done = [dict(t, candidate_stage='processed', candidate_outcome='fulfilled') for t in candidates]
        oh._process_candidate_changes(self.uid, candidates, done)
        self.push.assert_called_once()
        self.assertIn('TOOLHB', self.push.call_args.args[3])
        self.assertEqual(set(oh._read_cache(self.uid)['candidate_notifications']), {'TOOLHB:candidate_success'})

    def test_old_reminders_and_queued_candidate_messages_recheck_who_submitted(self):
        self.record_candidate('KNOWN')
        self.record_candidate('TRIAL', dry_run=True)
        self.record_candidate('FAILED', ok=False)
        self.record_candidate('OTHER', uid='other-account')
        self.record_candidate(None)
        ids = ('KNOWN', 'MANUAL', 'TRIAL', 'FAILED', 'OTHER')
        for oid in ids:
            self.add_reminder(oid, 'candidate')
        self.add_reminder('MANUAL-TICKET', 'order_refresh')
        self.add_reminder('DIRECT', 'grab')
        oh._write_cache(self.uid, {'candidate_notifications': {
            f'{oid}:candidate_ended': {'event': 'candidate_ended', 'title': '候补结束',
                                       'body': oid, 'accepted': False} for oid in ids}})
        oh._user_states.clear()
        tickets = [dict(order_no=oid, is_pending=True, is_candidate=True, requires_payment=True) for oid in ids]
        tickets += [dict(order_no=oid, is_pending=True) for oid in ('MANUAL-TICKET', 'DIRECT')]
        oh._process_pending_orders(self.uid, tickets)
        self.assertEqual({r['order_id'] for r in payment.list_items(self.uid)}, {'KNOWN', 'DIRECT'})
        self.assertEqual(self.push.call_count, 2)
        self.push.reset_mock()
        oh._send_saved_candidate_notices(self.uid)
        oh._user_states.clear()
        oh._send_saved_candidate_notices(self.uid)
        self.push.assert_called_once_with(self.uid, 'candidate_ended', '候补结束', 'KNOWN')

    def test_candidate_confirmation_without_a_unique_receipt_only_notifies_at_submission(self):
        cases = [
            ({'flag': True}, {'order': {'sequence_no': 'TICKET-ONLY'}}),
            ({'flag': True, 'reserve_no': 'FIRST'}, {'order': {'reserve_no': 'OTHER'}}),
        ]
        self.mock(routes_store, 'get_route', return_value=self.route)
        for confirm, queue in cases:
            with self.subTest(confirm=confirm):
                cp._attempted_keys.clear()
                self.candidate_client({'status': True, 'data': confirm}, queue={
                    'status': True, 'data': {'flag': True, 'status': '1', **queue}})
                result = routes.api_try_candidate('route-a', target_date=self.target, dry_run=False, user_id=self.uid)
                self.assertTrue(result['ok'])
                self.assertIsNone(result.get('order_no'))
                self.assertEqual(self.push.call_args.args[1], 'candidate_submitted')
                self.assertIn('未能核对候补单号', self.push.call_args.args[3])
                self.push.reset_mock()
                tickets = [{'order_no': oid, 'date': self.target, 'train_code': 'G1', 'passenger_name': '甲',
                            'is_pending': True, 'is_candidate': True, 'requires_payment': True}
                           for oid in ('TICKET-ONLY', 'FIRST', 'OTHER')]
                oh._process_pending_orders(self.uid, tickets)
                self.push.assert_not_called()
                self.assertEqual(payment.list_items(self.uid), [])

    def test_official_app_orders_still_show_up_and_prevent_duplicate_booking(self):
        self.mock(ls, 'authed_session', return_value=nullcontext(object()))
        self.mock(oh, '_preflight_orders')
        self.mock(oh, '_fetch_history_chunk', return_value=[])
        self.mock(oh, '_fetch_pending', return_value=[{
            'sequence_no': 'APP123', 'train_code_name': 'G1', 'start_train_date_page': self.target,
            'from_station_name': '甲站', 'to_station_name': '乙站', 'passenger_name': '甲'}])
        self.mock(oh, '_fetch_candidate', return_value=[{
            'reserve_no': 'APPHB', '_candidate_stage': 'payment', 'passengers': [{'passenger_name': '甲'}],
            'needs': [{'train_date': self.target, 'board_train_code': 'G1', 'from_station_name': '甲站',
                       'to_station_name': '乙站'}]}])
        oh.auto_refresh_one(self.uid)
        view = oh.cached_history(self.uid, date.today(), date.today() + timedelta(days=30))
        self.assertEqual({t['order_no'] for t in view['tickets']}, {'APP123', 'APPHB'})
        reason = oh.candidate_block_reason(self.uid, self.route, self.target)
        self.assertIn('待支付', reason)
        self.push.assert_not_called()

    def test_partial_candidate_query_keeps_candidate_reminder_and_sends_ordinary_reminder(self):
        candidate_before = self.add_reminder('candidate', 'candidate')
        self.add_reminder('ordinary', 'grab')
        tickets = [{'order_no': 'ordinary', 'is_pending': True},
                   {'order_no': 'stale-candidate', 'is_pending': True, 'is_candidate': True, 'requires_payment': True}]
        with patch.object(oh, 'query_history', return_value=self.fresh(tickets, partial=True)):
            self.assertEqual(oh.auto_refresh_one(self.uid), 'partial')
        self.push.assert_called_once()
        self.assertIn('ordinary', self.push.call_args.args[3])
        saved = {r['order_id']: r for r in payment.list_items(self.uid)}
        self.assertEqual(saved['candidate'], candidate_before)
        self.assertNotIn('stale-candidate', saved)
        self.assertEqual(saved['ordinary']['remind_count'], 1)

    def test_partial_query_registers_new_ordinary_payment_and_clears_paid_ordinary_only(self):
        self.record_grab('new')
        candidate_before = self.add_reminder('candidate', 'candidate')
        self.add_reminder('paid', 'grab')
        with patch.object(oh, 'query_history', return_value=self.fresh([{'order_no': 'new', 'is_pending': True}], partial=True)):
            oh.auto_refresh_one(self.uid)
        saved = {r['order_id']: r for r in payment.list_items(self.uid)}
        self.assertEqual(set(saved), {'candidate', 'new'})
        self.assertEqual(saved['candidate'], candidate_before)
        self.push.assert_called_once()

    def notification_query(self):
        self.record_candidate('HB-test')
        waiting = {'date': self.target, 'order_no': 'HB-test', 'train_code': 'G1', 'passenger_name': '甲',
                   'is_candidate': True, 'is_pending': True, 'candidate_stage': 'waiting'}
        final = {**waiting, 'is_pending': False, 'candidate_stage': 'processed', 'candidate_outcome': 'fulfilled'}
        oh._write_cache(self.uid, {'tickets': [waiting]})
        self.mock(ls, 'authed_session', return_value=nullcontext(object()))
        self.mock(oh, '_preflight_orders')
        self.mock(oh, '_fetch_history_chunk', return_value=[])
        self.mock(oh, '_fetch_pending', return_value=[])
        self.mock(oh, '_fetch_candidate', return_value=[final])
        self.mock(oh, '_normalize_candidate', side_effect=lambda rows: rows)
        self.mock(oh, '_process_pending_orders')
        return waiting, final

    def web_refresh(self):
        return oh.query_history(self.uid, date.today(), date.today() + timedelta(days=30), force=True, merge=True)

    def test_web_refresh_then_background_sends_candidate_notice_once(self):
        self.notification_query()
        self.web_refresh()
        self.web_refresh()
        self.push.assert_not_called()
        oh.auto_refresh_one(self.uid)
        oh.auto_refresh_one(self.uid)
        self.push.assert_called_once()
        self.assertEqual(self.push.call_args.args[1], 'candidate_success')

    def test_notification_survives_restart_and_failed_delivery_then_stops_after_acceptance(self):
        self.notification_query()
        self.web_refresh()
        oh._user_states.clear()
        self.push.return_value = REJECTED
        oh.auto_refresh_one(self.uid)
        self.assertEqual(self.push.call_count, 1)
        self.web_refresh()
        oh._user_states.clear()
        self.push.return_value = ACCEPTED
        oh.auto_refresh_one(self.uid)
        oh.auto_refresh_one(self.uid)
        self.assertEqual(self.push.call_count, 2)
        notices = oh._read_cache(self.uid)['candidate_notifications']
        self.assertTrue(next(iter(notices.values()))['accepted'])

    def test_old_processed_orders_do_not_create_new_notifications(self):
        _, final = self.notification_query()
        oh._write_cache(self.uid, {'tickets': [final]})
        self.web_refresh()
        oh.auto_refresh_one(self.uid)
        self.push.assert_not_called()

    def station_client(self, station_js):
        path = cfg.user_runtime_dir(self.uid) / 'stations.json'
        client = SimpleNamespace(cfg=SimpleNamespace(station_cache_file=path, station_cache_days=7, request_timeout_seconds=1),
                                 session=SimpleNamespace(get=Mock(return_value=response({}, station_js))),
                                 query_tickets=Mock(return_value=[{'station_train_code': 'G1', 'from_station': '甲站', 'to_station': '乙站',
                                                                 'start_time': '08:00', 'arrive_time': '09:00'}]))
        self.mock(ls, 'authed_session', return_value=nullcontext(client))
        self.mock(ls, 'check_session_with_recovery', return_value=True)
        return client, path

    def test_first_train_query_downloads_station_codes_and_reuses_cache(self):
        client, path = self.station_client("var station_names ='@a|甲站|AAA@b|乙站|BBB';")
        self.assertFalse(path.exists())
        for _ in range(2):
            self.assertEqual(train_query.list_trains(self.uid, '甲站', '乙站', self.target)['total'], 1)
        self.assertTrue(path.exists())
        self.assertEqual(client.session.get.call_count, 1)
        client.query_tickets.assert_called_with('AAA', 'BBB')
        self.assertEqual(cp._stations_map(self.uid), {'甲站': 'AAA', '乙站': 'BBB'})

    def test_failed_station_download_does_not_claim_login_is_missing(self):
        _, path = self.station_client('unexpected reply')
        with self.assertRaisesRegex(RuntimeError, '车站编码暂时无法获取'):
            train_query.list_trains(self.uid, '甲站', '乙站', self.target)
        self.assertFalse(path.exists())

    def test_stale_station_cache_is_retained_when_refresh_fails(self):
        client, path = self.station_client('unexpected reply')
        path.write_text(json.dumps({'fetched_at': 0, 'stations': {'甲站': 'AAA', '乙站': 'BBB'}}))
        self.assertEqual(train_query.list_trains(self.uid, '甲站', '乙站', self.target)['total'], 1)
        self.assertEqual(client.session.get.call_count, 1)

    def test_timeout_budget_includes_wait_for_sale_and_supports_date_start(self):
        now = datetime(2026, 10, 27, 12, 15)
        for lead in (0, 5, 30, 60):
            start = now + timedelta(minutes=lead)
            for value in (start.strftime('%H:%M:%S'), start.strftime('%Y-%m-%d %H:%M:%S')):
                self.assertEqual(grab_runner._process_timeout(value, now), lead * 60 + 1500)
        self.assertEqual(grab_runner._process_timeout('12:00:00', now), 1500)
        self.assertEqual(grab_runner._process_timeout('2026-10-28 00:00:30', datetime(2026, 10, 27, 23, 59, 30)), 1560)

    def test_timeout_bytes_preserve_confirmation_evidence_and_block_candidate(self):
        log = '[FINAL_CONFIRM_STARTED] 最终确认购票\n'.encode() + b'\xff'
        self.mock(grab_runner, 'get_route', return_value=self.route)
        self.mock(grab_runner.whitelist_store, 'get_by_user_id', return_value={'disabled': False, 'identity_kind': 'username'})
        self.mock(grab_runner, '_render_config', return_value=self.base / 'config.py')
        self.mock(oh, 'query_history', return_value=self.fresh())
        self.mock(grab_runner.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['synthetic'], 1500, output=log))
        with patch('app.train_schedule.backfill_route'), patch.object(grab_runner, '_try_candidate_after_failure') as candidate:
            result = grab_runner.run_route(self.uid, 'route-a', dry_run=False, start_now=True)
        candidate.assert_not_called()
        self.assertTrue(result['timed_out'])
        text = Path(result['log_file']).read_text()
        self.assertIn('最终确认购票', text)
        rows = grab_history.for_date(self.uid, result['target_date'])
        self.assertIn('订单结果不明', rows[0]['reason'])
        self.assertFalse(rows[0]['candidate_allowed'])

    def test_refresh_endpoint_reaches_refresh_handler_without_body(self):
        app = FastAPI()
        app.include_router(holiday.router)
        app.dependency_overrides[require_owner] = lambda: 'owner'
        async def call():
            messages = []
            async def receive():
                return {'type': 'http.request', 'body': b'', 'more_body': False}
            async def send(message):
                messages.append(message)
            await app({'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'scheme': 'http',
                       'method': 'POST', 'path': '/api/sale-times/refresh', 'raw_path': b'/api/sale-times/refresh',
                       'root_path': '', 'query_string': b'', 'headers': [], 'client': ('127.0.0.1', 1), 'server': ('test', 80)}, receive, send)
            return messages
        with patch.object(scheduling, 'refresh_sale_times_and_routes', return_value={'updated': 2}) as refresh, \
                patch.object(holiday.st, 'set_override') as set_station:
            messages = asyncio.run(call())
        self.assertEqual(messages[0]['status'], 200)
        self.assertEqual(json.loads(messages[1]['body']), {'updated': 2})
        refresh.assert_called_once()
        set_station.assert_not_called()


if __name__ == '__main__':
    unittest.main()
