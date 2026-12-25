"""账号唯一身份与旧记录迁移的离线回归；所有外部请求均用模拟数据。"""
import json
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import Response
from starlette.requests import Request
from app import config as cfg, login_service as login, whitelist_store, owner_store
from app import sessions_store, notifier
from app import account_recovery
from app.routers import auth
from app.store import JSONStore


def reply(payload, status=200):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    return response


def profile_reply(username='alice001', name='同名测试人'):
    return reply({'status': True, 'data': {'userDTO': {'loginUserDTO': {'name': name, 'user_name': username}}}})


def current_login(username='alice001', name='同名测试人', logged='Y'):
    return reply({'status': True, 'data': {'is_login': logged, 'name': name, 'user_name': username}})


class ImmediateThread:
    def __init__(self, target, **kwargs):
        self.target = target
    def start(self):
        self.target()


class AccountIdentityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.patch(cfg, 'RUNTIME_USERS_DIR', self.base / 'runtime')
        self.patch(cfg, 'USERS_DIR', self.base / 'users')
        for module, name, default in (
            (whitelist_store, 'whitelist', {'users': []}),
            (owner_store, 'owner', {}),
            (sessions_store, 'sessions', {'sessions': []}),
        ):
            self.patch(module, '_store', JSONStore(self.base / (name + '.json'), default))
        self.patch(login, '_login_states', {})
        self.push = self.mock(notifier, 'push_to_owner')
        self.mock(login.requests.sessions.Session, 'request', side_effect=AssertionError('禁止真实网络'))
        self.temp_id = 'pending_' + 'a' * 32
        self.request = Request({'type': 'http', 'headers': [(b'cookie', ('scan_temp_id=' + self.temp_id).encode())]})

    def patch(self, obj, name, value):
        p = patch.object(obj, name, value)
        self.addCleanup(p.stop)
        return p.start()

    def mock(self, obj, name, **kwargs):
        p = patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def account(self, username='alice001', name='同名测试人'):
        client = SimpleNamespace(cfg=SimpleNamespace(request_timeout_seconds=1), session=SimpleNamespace(
            post=Mock(return_value=current_login(username, name))))
        return login._read_account_identity(client)

    def scan(self, info):
        with patch.object(login, 'login_status', return_value={'result': 'success', **info}):
            return auth.api_scan_status(self.request, Response())

    def test_username_is_separate_from_display_name(self):
        a, b = self.account(), self.account('bob00001')
        self.assertEqual(a['self_name'], b['self_name'])
        self.assertNotEqual(a['account_name'], b['account_name'])

    def test_same_name_other_account_cannot_claim_owner_or_replace_credentials(self):
        entry = whitelist_store.add_whitelist(user_name_12306='alice001')
        owner_store.claim_owner(entry['user_id'])
        with patch.object(auth, '_migrate_temp_runtime') as migrate:
            result = self.scan(self.account('bob00001'))
        self.assertEqual(result['status'], 'error')
        self.assertIn('单用户', result['message'])
        self.assertEqual(owner_store.get_owner_user_id(), entry['user_id'])
        self.assertEqual(sessions_store._read()['sessions'], [])
        migrate.assert_not_called()
        self.push.assert_not_called()

    def test_missing_username_does_not_fall_back_to_name_or_bootstrap_owner(self):
        info = {'account_name': None, 'self_name': '同名测试人', 'passengers': []}
        result = self.scan(info)
        self.assertEqual(result['status'], 'error')
        self.assertFalse(owner_store.is_claimed())
        self.assertEqual(whitelist_store.list_whitelist(), [])

    def test_verified_account_can_sign_in_with_display_name_change(self):
        entry = whitelist_store.add_whitelist(user_name_12306='alice001')
        owner_store.claim_owner(entry['user_id'])
        with patch.object(auth, '_migrate_temp_runtime') as migrate:
            result = self.scan(self.account(name='更新后的显示姓名'))
        self.assertEqual(result['user_id'], entry['user_id'])
        self.assertTrue(result['is_owner'])
        migrate.assert_called_once_with(self.temp_id, entry['user_id'])
        session = sessions_store._read()['sessions'][0]
        self.assertEqual(sessions_store.resolve_session(session['session_id'])['user_id'], entry['user_id'])

    def legacy(self, name='同名测试人'):
        entry = whitelist_store.add_whitelist(user_name_12306=name, identity_kind='legacy_name', note='原设置')
        owner_store.claim_owner(entry['user_id'])
        path = cfg.user_session_cookies_file(entry['user_id'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('synthetic-old-session')
        return entry

    def test_old_name_even_if_it_looks_like_username_cannot_authorize_login(self):
        entry = self.legacy('alice001')
        self.assertIsNone(whitelist_store.get_by_user_name('alice001'))
        with patch.object(login, 'authed_session') as old_session:
            self.assertEqual(self.scan(self.account('alice001', 'alice001'))['status'], 'error')
        old_session.assert_not_called()
        self.assertEqual(whitelist_store.get_by_user_id(entry['user_id'])['identity_kind'], 'legacy_name')

    def test_legacy_binding_never_uses_old_directory_credentials_as_proof(self):
        entry = self.legacy()
        with patch.object(login, 'authed_session', return_value=nullcontext(object())) as session, \
                patch.object(login, 'check_session_with_recovery', return_value=True), \
                patch.object(login, '_read_account_identity', return_value=self.account('bob00001')):
            self.assertEqual(self.scan(self.account('alice001'))['status'], 'error')
        session.assert_not_called()
        self.assertIsNone(whitelist_store.get_by_user_name('alice001'))

    def test_verified_legacy_binding_preserves_user_owner_and_settings(self):
        entry = self.legacy()
        old_session = sessions_store.create_session(entry['user_id'])
        data = sessions_store._read()
        data['sessions'][0].pop('identity_version')
        sessions_store._write(data)
        bound = account_recovery.restore_account(entry['user_id'], 'alice001', confirmed=True)
        self.assertEqual(bound['user_id'], entry['user_id'])
        self.assertEqual(bound['note'], '原设置')
        self.assertTrue(owner_store.is_owner(entry['user_id']))
        self.assertIsNone(sessions_store.resolve_session(old_session))
        self.assertFalse(cfg.user_session_cookies_file(entry['user_id']).exists())
        new_session = sessions_store.create_session(entry['user_id'])
        self.assertIsNotNone(sessions_store.resolve_session(new_session))

    def test_expired_legacy_credentials_keep_existing_records(self):
        entry = self.legacy()
        with patch.object(login, 'authed_session', side_effect=OSError('offline')):
            self.assertEqual(self.scan(self.account('alice001'))['status'], 'error')
        self.assertEqual(whitelist_store.get_by_user_id(entry['user_id']), entry)
        self.assertEqual(cfg.user_session_cookies_file(entry['user_id']).read_text(), 'synthetic-old-session')

    def test_manual_recovery_cannot_reassign_an_already_bound_account(self):
        a = whitelist_store.add_whitelist(user_name_12306='alice001')
        b = self.legacy()
        with self.assertRaises(ValueError):
            whitelist_store.bind_verified_account(b['user_id'], 'alice001')
        with self.assertRaises(ValueError):
            whitelist_store.bind_verified_account(a['user_id'], 'bob00001')

    def run_scan(self, uid, replies, *, already_online=False):
        path = cfg.user_session_cookies_file(uid)
        path.parent.mkdir(parents=True, exist_ok=True)
        client = Mock()
        client.cfg = SimpleNamespace(login_qr_timeout_seconds=1, login_qr_poll_seconds=0,
                                     request_timeout_seconds=1)
        client.check_session.return_value = already_online
        client._create_qr_code.return_value = (self.base / 'qr.png', 'test-qr')
        client._check_qr_status.return_value = ('2', 'ok')
        client._complete_login.return_value = (True, 'ok')
        client.session.post.side_effect = replies
        client.save_cookies.side_effect = lambda: path.write_text('verified-test-session')
        with patch.object(login.threading, 'Thread', ImmediateThread), \
                patch.object(login.time, 'sleep'), patch.object(login, '_client', return_value=client) as create:
            login.start_login_async(uid)
        create.assert_called_once_with(uid)
        client.session.close.assert_called_once_with()
        return client

    def test_relogin_checks_account_before_saving_new_cookies(self):
        uid = whitelist_store.add_whitelist(user_name_12306='alice001')['user_id']
        path = cfg.user_session_cookies_file(uid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('old-test-session')
        for responses, reason, detail_reads in (
            ([current_login('bob00001')], '账号不一致', 0),
            ([current_login(None), profile_reply('   ')] * 3, '缺少登录用户名', 3),
            ([current_login('alice001', logged='N')] * 3, '尚未确认', 0),
            ([current_login('alice001', logged=None)] * 3, '尚未确认', 0),
            ([current_login('ali***01')], '部分用户名', 0),
            ([current_login(None), profile_reply('bob00001')], '账号不一致', 1),
        ):
            with self.subTest(reason=reason):
                client = self.run_scan(uid, responses)
                profile_calls = [c for c in client.session.post.call_args_list if 'initQueryUserInfoApi' in c.args[0]]
                self.assertEqual(len(profile_calls), detail_reads)
                self.assertEqual(client.session.post.call_count, len(responses))
                self.assertIn(reason, login._state_for(uid)['result'])
                client.save_cookies.assert_not_called()
                self.assertEqual(path.read_text(), 'old-test-session')

    def test_one_scan_retries_profile_and_saves_verified_login_once(self):
        uid = whitelist_store.add_whitelist(user_name_12306='alice001')['user_id']
        client = self.run_scan(uid, [requests.Timeout('private-test-value'), current_login(logged='N'),
                                     current_login()])
        self.assertEqual(login.login_status(uid)['result'], 'success')
        self.assertTrue(login.login_status(uid)['logged_in'])
        self.assertEqual(login._state_for(uid)['account_name'], 'alice001')
        client._create_qr_code.assert_called_once_with()
        client._complete_login.assert_called_once_with()
        self.assertEqual(client.session.post.call_count, 3)
        for call in client.session.post.call_args_list:
            self.assertEqual(call.args[0], 'https://kyfw.12306.cn/otn/login/conf')
            self.assertIs(call.kwargs['allow_redirects'], False)
        client.save_cookies.assert_called_once_with()

    def test_profile_errors_have_safe_distinct_messages_and_bounded_retries(self):
        bad_json = reply({})
        bad_json._content = b'private-test-value'
        html = reply({})
        html._content = b'<html>private-test-value</html>'
        redirected = reply({}, 302)
        redirected.headers['Location'] = 'https://www.12306.cn/mormhweb/logFiles/error.html?private-test-value'
        prompt = reply({'status': True, 'data': {'is_login': 'Y', 'user_name': 'alice001'},
                        'message': '请在手机上完成人脸识别 private-test-value'})
        for failed, message, count in (
            (requests.Timeout('private-test-value'), '超时', 3),
            (requests.exceptions.SSLError('private-test-value'), '安全连接失败', 3),
            (requests.ConnectionError('private-test-value'), '未能连上', 3),
            (bad_json, '无法识别', 3),
            (html, '返回了网页', 1),
            (redirected, '网络错误页', 1),
            (prompt, '本人验证', 1),
            (reply({'status': False, 'messages': ['访问受限 private-test-value']}), '不允许访问', 1),
            (reply({'status': False, 'message': 'private-test-value'}), '返回查询失败', 3),
            (reply({'status': False, 'messages': ['系统维护中 private-test-value']}), '维护', 1),
            (reply({'status': True, 'data': []}), '缺少账号资料', 3),
            (reply({}, 503), '503', 3),
            (reply({}, 429), '稍后再查询', 1),
            (reply({}, 403), '拒绝', 1),
        ):
            with self.subTest(message=message):
                client = self.run_scan(self.temp_id, [failed] * count)
                outcome = auth.api_scan_status(self.request, Response())
                self.assertEqual(outcome['status'], 'error')
                self.assertIn(message, outcome['message'])
                self.assertNotIn('private-test-value', outcome['message'])
                self.assertNotIn('RailwayResponseError', outcome['message'])
                self.assertEqual(client.session.post.call_count, count)
                self.assertTrue(all(c.args[0].endswith('/otn/login/conf') for c in client.session.post.call_args_list))
                client.save_cookies.assert_not_called()

    def test_web_scan_finishes_with_the_identity_verified_on_the_phone_session(self):
        uid = whitelist_store.add_whitelist(user_name_12306='alice001')['user_id']
        client = self.run_scan(self.temp_id, [current_login()])
        with patch.object(login, '_client', side_effect=AssertionError('不得重新向12306索取身份')):
            result = auth.api_scan_status(self.request, Response())
        self.assertEqual(result['user_id'], uid)
        self.assertEqual(cfg.user_session_cookies_file(uid).read_text(), 'verified-test-session')
        self.assertEqual(client.session.post.call_count, 1)
        client._complete_login.assert_called_once_with()

    def test_recovered_stored_login_is_verified_without_generating_a_qr_code(self):
        uid = whitelist_store.add_whitelist(user_name_12306='alice001')['user_id']
        login._state_set(uid, business_failed=True)
        client = self.run_scan(uid, [current_login()], already_online=True)
        self.assertEqual(login.login_status(uid)['result'], 'already-logged-in')
        self.assertTrue(login.login_status(uid)['logged_in'])
        client._create_qr_code.assert_not_called()

    def test_force_login_skips_session_check_clears_temp_cookies_and_preserves_disk_on_cancel(self):
        uid = whitelist_store.add_whitelist(user_name_12306='alice001')['user_id']
        path = cfg.user_session_cookies_file(uid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('existing-online-session')
        login.mark_business_ok(uid)
        login._state_set(uid, night_passport_backoff_until='2026-12-09T05:15:00')

        # 1. force=True 时跳过 check_session、先清空临时内存 cookie，再生成全新二维码；取消不改动原磁盘与在线态
        cancel_client = Mock()
        cancel_client.cfg = SimpleNamespace(login_qr_timeout_seconds=1, login_qr_poll_seconds=0, request_timeout_seconds=1)
        cancel_client.check_session.return_value = True
        cancel_client._create_qr_code.return_value = (self.base / 'qr-force.png', 'force-qr')

        def cancel_during_poll(_uuid):
            login.cancel_user_scan(uid)
            return '0', 'waiting'

        cancel_client._check_qr_status.side_effect = cancel_during_poll
        with patch.object(login.threading, 'Thread', ImmediateThread), \
                patch.object(login.time, 'sleep'), \
                patch.object(login, '_client', return_value=cancel_client):
            login.start_login_async(uid, force=True)

        cancel_client.check_session.assert_not_called()
        cancel_client.session.cookies.clear.assert_called_once_with()
        cancel_client._prefetch_login_cookies.assert_called_once_with()
        cancel_client._create_qr_code.assert_called_once_with()
        cancel_client.save_cookies.assert_not_called()
        self.assertEqual(path.read_text(), 'existing-online-session')
        self.assertTrue(login.is_logged_in(uid))
        self.assertTrue(login.login_status(uid)['logged_in'])

        # 2. force=True 且扫码核实成功后，原子替换凭证、刷新 last_passport_refresh_at 并清掉退避
        ok_client = Mock()
        ok_client.cfg = SimpleNamespace(login_qr_timeout_seconds=1, login_qr_poll_seconds=0, request_timeout_seconds=1)
        ok_client.check_session.return_value = True
        ok_client._create_qr_code.return_value = (self.base / 'qr-force-2.png', 'force-qr-2')
        ok_client._check_qr_status.return_value = ('2', 'ok')
        ok_client._complete_login.return_value = (True, 'ok')
        ok_client.session.post.side_effect = [current_login()]
        ok_client.save_cookies.side_effect = lambda: path.write_text('fresh-forced-session')

        with patch.object(login.threading, 'Thread', ImmediateThread), \
                patch.object(login.time, 'sleep'), \
                patch.object(login, '_client', return_value=ok_client):
            login.start_login_async(uid, force=True)

        ok_client.check_session.assert_not_called()
        ok_client.session.cookies.clear.assert_called_once_with()
        ok_client._create_qr_code.assert_called_once_with()
        ok_client.save_cookies.assert_called_once_with()
        self.assertEqual(path.read_text(), 'fresh-forced-session')
        self.assertEqual(login.login_status(uid)['result'], 'success')
        self.assertIsNotNone(login._state_for(uid)['last_passport_refresh_at'])
        self.assertIsNone(login._state_for(uid)['night_passport_backoff_until'])

    def test_relogin_force_false_clears_stale_memory_cookies_without_touching_disk(self):
        uid = whitelist_store.add_whitelist(user_name_12306='alice001')['user_id']
        path = cfg.user_session_cookies_file(uid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('old-disk-session')

        session = requests.Session()
        self.addCleanup(session.close)
        session.cookies.set('JSESSIONID', 'stale-mem-jsid', domain='kyfw.12306.cn', path='/otn')
        session.cookies.set('tk', 'stale-mem-tk', domain='kyfw.12306.cn', path='/otn')

        observed_cookies_at_prefetch: list[dict] = []
        client = Mock()
        client.cfg = SimpleNamespace(login_qr_timeout_seconds=1, login_qr_poll_seconds=0, request_timeout_seconds=1)
        client.session = session
        client.check_session.return_value = False
        client._prefetch_login_cookies.side_effect = lambda: observed_cookies_at_prefetch.append(
            dict(session.cookies.items())
        )
        client._create_qr_code.return_value = (self.base / 'qr-clean.png', 'clean-qr')

        def cancel_on_poll(_uuid):
            login.cancel_user_scan(uid)
            return '0', 'waiting'

        client._check_qr_status.side_effect = cancel_on_poll
        with patch.object(login.threading, 'Thread', ImmediateThread), \
                patch.object(login.time, 'sleep'), \
                patch.object(login, '_client', return_value=client):
            login.start_login_async(uid, force=False)

        client.check_session.assert_called_once_with()
        self.assertEqual(observed_cookies_at_prefetch, [{}])
        client._create_qr_code.assert_called_once_with()
        client.save_cookies.assert_not_called()
        self.assertEqual(path.read_text(), 'old-disk-session')

    def test_scan_complete_login_holds_call_lock_without_deadlock_while_polling_stays_cancellable(self):
        import threading

        uid = whitelist_store.add_whitelist(user_name_12306='alice001')['user_id']
        path = cfg.user_session_cookies_file(uid)
        path.parent.mkdir(parents=True, exist_ok=True)

        # 1. 轮询二维码阶段不持 _12306_call_lock，哪怕另一线程持锁，取消扫码也能立即退出
        poll_started = threading.Event()
        poll_allow_return = threading.Event()
        cancel_client = Mock()
        cancel_client.cfg = SimpleNamespace(login_qr_timeout_seconds=5, login_qr_poll_seconds=0.02, request_timeout_seconds=1)
        cancel_client.check_session.return_value = False
        cancel_client._create_qr_code.return_value = (self.base / 'qr-poll.png', 'poll-qr')

        def poll_waiting(_uuid):
            poll_started.set()
            poll_allow_return.wait(timeout=2)
            return '0', 'waiting'

        cancel_client._check_qr_status.side_effect = poll_waiting
        with patch.object(login, '_client', return_value=cancel_client):
            login.start_login_async(uid, force=False)
            self.assertTrue(poll_started.wait(timeout=2))
            # 轮询期间外部线程能立刻拿到 _12306_call_lock，证明轮询无锁
            lock = login._12306_call_lock(uid)
            acquired = lock.acquire(blocking=False)
            self.assertTrue(acquired)
            try:
                login.cancel_user_scan(uid)
                poll_allow_return.set()
                deadline = login.time.monotonic() + 2
                while login._user_scan_workers.get(uid) is not None and login.time.monotonic() < deadline:
                    login.time.sleep(0.01)
                self.assertIsNone(login._user_scan_workers.get(uid))
            finally:
                lock.release()

        # 2. 手机确认扫码（code == "2"）时，_complete_login 与 _finish_scan_login 全程持有 _12306_call_lock，无死锁且互斥后台任务
        in_complete = threading.Event()
        release_complete = threading.Event()
        events: list[str] = []

        ok_client = Mock()
        ok_client.cfg = SimpleNamespace(login_qr_timeout_seconds=5, login_qr_poll_seconds=0, request_timeout_seconds=1)
        ok_client.check_session.return_value = False
        ok_client._create_qr_code.return_value = (self.base / 'qr-lock.png', 'lock-qr')
        ok_client._check_qr_status.return_value = ('2', 'ok')

        def slow_complete():
            events.append('complete_start')
            in_complete.set()
            release_complete.wait(timeout=3)
            events.append('complete_end')
            return True, 'ok'

        def read_conf(*args, **kwargs):
            events.append('profile_read')
            return current_login()

        def save_ck():
            events.append('saved')
            path.write_text('locked-scan-session')

        ok_client._complete_login.side_effect = slow_complete
        ok_client.session.post.side_effect = read_conf
        ok_client.save_cookies.side_effect = save_ck

        contender_done = threading.Event()

        def contender():
            with login._12306_call_lock(uid):
                events.append('contender_acquired')
            contender_done.set()

        with patch.object(login, '_client', return_value=ok_client):
            login.start_login_async(uid, force=False)
            self.assertTrue(in_complete.wait(timeout=2))
            bg = threading.Thread(target=contender, daemon=True)
            bg.start()
            # 在换票尚未结束前，竞争线程拿不到 _12306_call_lock
            self.assertFalse(contender_done.wait(timeout=0.1))
            release_complete.set()
            self.assertTrue(contender_done.wait(timeout=3))
            bg.join(timeout=2)

        self.assertEqual(events, ['complete_start', 'complete_end', 'profile_read', 'saved', 'contender_acquired'])
        self.assertEqual(login.login_status(uid)['result'], 'success')
        self.assertEqual(path.read_text(), 'locked-scan-session')

    def test_logged_in_without_username_can_use_verified_details_from_the_same_session(self):
        uid = whitelist_store.add_whitelist(user_name_12306='alice001')['user_id']
        older_profile = reply({'data': profile_reply().json()['data']})
        client = self.run_scan(uid, [current_login(None), older_profile])
        self.assertEqual(login.login_status(uid)['result'], 'success')
        urls = [c.args[0] for c in client.session.post.call_args_list]
        self.assertEqual(urls, ['https://kyfw.12306.cn/otn/login/conf',
                                'https://kyfw.12306.cn/otn/modifyUser/initQueryUserInfoApi'])
        client.save_cookies.assert_called_once_with()

    def test_contacts_are_read_on_demand_after_scan_and_keep_their_cache_behavior(self):
        uid = whitelist_store.add_whitelist(user_name_12306='alice001')['user_id']
        scan = self.run_scan(uid, [current_login()])
        self.assertTrue(login.login_status(uid)['logged_in'])
        self.assertEqual(scan.session.post.call_count, 1)
        self.assertIsNone(login._state_for(uid)['passengers_cache'])
        client = Mock()
        client.cfg.request_timeout_seconds = 1
        client.session.post.side_effect = [current_login(), reply({'data': {'datas': [
            'malformed', {'passenger_name': '测试人', 'passenger_type_name': '成人'}]}})]
        with patch.object(login, 'authed_session', return_value=nullcontext(client)), \
                patch.object(login, 'check_session_with_recovery', return_value=True):
            info = login.get_passengers(uid, use_cache=True)
            self.assertEqual(info['passengers'], [{'name': '测试人', 'type': '成人', 'id_tail': ''}])
            self.assertEqual(login.get_passengers(uid, use_cache=True), info)
            self.assertEqual(client.session.post.call_count, 2)

    def test_qr_auth_url_exposed_only_during_scan_and_cleared_on_all_terminal_states(self):
        uid = whitelist_store.add_whitelist(user_name_12306='alice001')['user_id']
        raw_uuid = 'uuid-abc/123+=='
        expected_url = (
            'https://mobile.12306.cn/otsmobile/h5/otsbussiness/downloadapp/downloadapp.html'
            '?loginUUID=uuid-abc%2F123%2B%3D%3D'
        )
        self.assertEqual(login.build_qr_auth_url(raw_uuid), expected_url)
        self.assertIsNone(login.build_qr_auth_url('   '))

        # 1. 扫码进行中（匿名与正式）透出编码后的 qr_auth_url；扫码成功自动清空 qr_path/uuid/qr_auth_url
        seen_during_poll: list[dict] = []
        ok_client = Mock()
        ok_client.cfg = SimpleNamespace(login_qr_timeout_seconds=1, login_qr_poll_seconds=0, request_timeout_seconds=1)
        ok_client.check_session.return_value = False
        ok_client._create_qr_code.return_value = (self.base / 'qr-ok.png', raw_uuid)
        ok_client._complete_login.return_value = (True, 'ok')
        ok_client.session.post.side_effect = [current_login()]
        ok_client.save_cookies.side_effect = lambda: (
            cfg.user_session_cookies_file(uid).parent.mkdir(parents=True, exist_ok=True),
            cfg.user_session_cookies_file(uid).write_text('ok-session'),
        )

        def poll_then_succeed(_uuid):
            seen_during_poll.append(login.login_status(uid))
            return '2', 'ok'

        ok_client._check_qr_status.side_effect = poll_then_succeed
        with patch.object(login.threading, 'Thread', ImmediateThread), \
                patch.object(login.time, 'sleep'), \
                patch.object(login, '_client', return_value=ok_client):
            login.start_login_async(uid)

        self.assertEqual(seen_during_poll[0]['qr_auth_url'], expected_url)
        after_ok = login.login_status(uid)
        self.assertFalse(after_ok['in_progress'])
        self.assertIsNone(after_ok['qr_path'])
        self.assertIsNone(after_ok['qr_auth_url'])
        self.assertIsNone(login._state_for(uid)['uuid'])

        # 2. 匿名接口 /api/auth/scan-start 与 /api/auth/scan-status 仅在扫码中且 qr_ready=True 透出 qr_auth_url
        login._state_set(self.temp_id, in_progress=True, qr_path=str(self.base / 'anon.png'), uuid=raw_uuid)
        scanning = auth.api_scan_status(self.request, Response())
        self.assertEqual(scanning['status'], 'scanning')
        self.assertTrue(scanning['qr_ready'])
        self.assertEqual(scanning['qr_auth_url'], expected_url)

        login._state_set(self.temp_id, in_progress=True, qr_path=None, uuid=None)
        not_ready = auth.api_scan_status(self.request, Response())
        self.assertEqual(not_ready['status'], 'scanning')
        self.assertFalse(not_ready['qr_ready'])
        self.assertIsNone(not_ready['qr_auth_url'])

        # 3. 过期、超时、报错、取消、退出登录均清空 qr_path/uuid/qr_auth_url
        for case_name, setup_client in (
            ('expired', lambda c: setattr(c._check_qr_status, 'return_value', ('3', 'expired'))),
            ('timeout', lambda c: setattr(c.cfg, 'login_qr_timeout_seconds', 0)),
            ('complete_fail', lambda c: (
                setattr(c._check_qr_status, 'return_value', ('2', 'ok')),
                setattr(c._complete_login, 'return_value', (False, 'rejected')),
            )),
            ('exception', lambda c: setattr(c._check_qr_status, 'side_effect', RuntimeError('boom'))),
        ):
            with self.subTest(case=case_name):
                c = Mock()
                c.cfg = SimpleNamespace(login_qr_timeout_seconds=1, login_qr_poll_seconds=0, request_timeout_seconds=1)
                c.check_session.return_value = False
                c._create_qr_code.return_value = (self.base / f'qr-{case_name}.png', raw_uuid)
                setup_client(c)
                with patch.object(login.threading, 'Thread', ImmediateThread), \
                        patch.object(login.time, 'sleep'), \
                        patch.object(login, '_client', return_value=c):
                    login.start_login_async(uid, force=True)
                st = login.login_status(uid)
                self.assertFalse(st['in_progress'])
                self.assertIsNone(st['qr_path'])
                self.assertIsNone(st['qr_auth_url'])
                self.assertIsNone(login._state_for(uid)['uuid'])

        # cancel_user_scan 清空 qr_path 与 uuid
        login._state_set(uid, in_progress=True, qr_path='/tmp/x.png', uuid=raw_uuid)
        login.cancel_user_scan(uid)
        self.assertIsNone(login._state_for(uid)['qr_path'])
        self.assertIsNone(login._state_for(uid)['uuid'])
        self.assertIsNone(login.login_status(uid)['qr_auth_url'])

        # logout 清空 qr_path 与 uuid
        login._state_set(uid, in_progress=False, qr_path='/tmp/x.png', uuid=raw_uuid)
        login.logout(uid)
        self.assertIsNone(login._state_for(uid)['qr_path'])
        self.assertIsNone(login._state_for(uid)['uuid'])
        self.assertIsNone(login.login_status(uid)['qr_auth_url'])


if __name__ == '__main__':
    unittest.main()
