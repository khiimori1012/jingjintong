"""复查四处遗漏的离线验证：身份恢复、原数据保留、通知失败和关闭通知。"""
import copy
import asyncio
import json
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import requests
from fastapi import HTTPException, FastAPI
import test_account_identity as identities
import test_review_workflows as workflows
from app import account_recovery, config as cfg, login_service as login, notifier
from app import whitelist_store, owner_store, sessions_store
from app import order_history as oh, payment_reminder, grab_runner, scheduling
from app.routers import auth

REAL_SKIP_REASON = notifier.skip_reason


@contextmanager
def fixture(cls):
    case = cls()
    case.setUp()
    try:
        yield case
    finally:
        case.doCleanups()


def old_user(f):
    admin = whitelist_store.add_whitelist(user_name_12306='admin001')
    owner_store.claim_owner(admin['user_id'])
    old = whitelist_store.add_whitelist(user_name_12306='同名测试人', identity_kind='legacy_name', note='原备注', allow_notifications=True)
    path = cfg.user_session_cookies_file(old['user_id'])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('untrusted-old-credentials')
    return admin, old


class RecoveryTests(unittest.TestCase):
    def test_task_schedule_failure_does_not_destroy_verified_login(self):
        with fixture(identities.AccountIdentityTests) as f:
            entry = whitelist_store.add_whitelist(user_name_12306='alice001')
            owner_store.claim_owner(entry['user_id'])
            with patch.object(auth, '_migrate_temp_runtime'), patch.object(scheduling, 'reload_jobs', side_effect=RuntimeError('synthetic')):
                result = f.scan(f.account())
            self.assertEqual(result['status'], 'ok')
            session = sessions_store._read()['sessions'][0]
            self.assertEqual(sessions_store.resolve_session(session['session_id'])['user_id'], entry['user_id'])

    def test_foreign_old_cookies_cannot_reclaim_owner(self):
        with fixture(identities.AccountIdentityTests) as f:
            old = f.legacy()
            with patch.object(login, 'authed_session') as use_old, patch.object(auth, '_migrate_temp_runtime') as migrate:
                result = f.scan(f.account('bob00001'))
            self.assertEqual(result['status'], 'error')
            self.assertNotIn('is_owner', result)
            use_old.assert_not_called()
            migrate.assert_not_called()
            self.assertEqual(whitelist_store.get_by_user_id(old['user_id']), old)
            self.assertEqual(owner_store.get_owner_user_id(), old['user_id'])
            self.assertEqual(sessions_store._read()['sessions'], [])

    def test_existing_legacy_data_blocks_new_owner_bootstrap(self):
        with fixture(identities.AccountIdentityTests) as f:
            old = whitelist_store.add_whitelist(user_name_12306='同名测试人', identity_kind='legacy_name')
            result = f.scan(f.account('bob00001'))
            self.assertEqual(result['status'], 'error')
            self.assertFalse(owner_store.is_claimed())
            self.assertEqual(whitelist_store.list_whitelist(), [old])

    def test_confirmed_restore_preserves_data_permissions_then_requires_new_scan(self):
        with fixture(identities.AccountIdentityTests) as f:
            old = f.legacy()
            uid = old['user_id']
            saved = {}
            for filename in ('routes.json', 'grab_history.json', 'preferences.json', 'notify_config.json'):
                path = cfg.user_data_dir(uid) / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('{"original": "' + filename + '"}')
                saved[path] = path.read_bytes()
            sid = sessions_store.create_session(uid)
            login._state_set(uid, user_name='旧缓存', account_name='bob00001', passengers_cache=[{'name': '旧缓存'}])
            restored = account_recovery.restore_account(uid, 'alice001', confirmed=True)
            self.assertEqual(restored['user_id'], uid)
            self.assertEqual(restored['note'], old['note'])
            self.assertEqual(owner_store.get_owner_user_id(), uid)
            self.assertFalse(cfg.user_session_cookies_file(uid).exists())
            self.assertIsNone(sessions_store.resolve_session(sid))
            self.assertIsNone(login._state_for(uid)['passengers_cache'])
            for path, before in saved.items():
                self.assertEqual(path.read_bytes(), before)
            with patch.object(auth, '_migrate_temp_runtime'), patch.object(scheduling, 'reload_jobs') as jobs:
                signed_in = f.scan(f.account())
            self.assertEqual(signed_in['status'], 'ok')
            self.assertEqual(signed_in['user_id'], uid)
            self.assertTrue(signed_in['is_owner'])
            jobs.assert_called_once_with(uid)

    def test_conflict_and_invalid_restore_leave_old_credentials_untouched(self):
        with fixture(identities.AccountIdentityTests) as f:
            _, old = old_user(f)
            whitelist_store.add_whitelist(user_name_12306='alice001')
            uid = old['user_id']
            before = cfg.user_session_cookies_file(uid).read_bytes()
            for username, confirmed in (('alice001', True), ('bob00001', False), ('同名测试人', True)):
                with self.subTest(username=username, confirmed=confirmed), self.assertRaises(ValueError):
                    account_recovery.restore_account(uid, username, confirmed=confirmed)
                self.assertEqual(whitelist_store.get_by_user_id(uid), old)
                self.assertEqual(cfg.user_session_cookies_file(uid).read_bytes(), before)

    def test_disabled_user_is_not_reenabled_by_restoration(self):
        with fixture(identities.AccountIdentityTests) as f:
            _, old = old_user(f)
            data = whitelist_store._read()
            for row in data["users"]:
                if row.get("user_id") == old['user_id']:
                    row["disabled"] = True
            whitelist_store._write(data)
            with self.assertRaises(ValueError):
                account_recovery.restore_account(old['user_id'], 'alice001', confirmed=True)
            self.assertTrue(whitelist_store.get_by_user_id(old['user_id'])['disabled'])

    def test_restore_is_idempotent_and_cannot_change_verified_account(self):
        with fixture(identities.AccountIdentityTests) as f:
            _, old = old_user(f)
            uid = old['user_id']
            first = account_recovery.restore_account(uid, 'alice001', confirmed=True)
            path = cfg.user_session_cookies_file(uid)
            path.write_text('fresh-verified-session')
            self.assertEqual(account_recovery.restore_account(uid, 'alice001', confirmed=True), first)
            self.assertEqual(path.read_text(), 'fresh-verified-session')
            with self.assertRaises(ValueError):
                account_recovery.restore_account(uid, 'bob00001', confirmed=True)

    def test_simultaneous_restore_cannot_bind_one_old_user_to_two_accounts(self):
        with fixture(identities.AccountIdentityTests) as f:
            _, old = old_user(f)
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = [pool.submit(account_recovery.restore_account, old['user_id'], name, confirmed=True) for name in ('alice001', 'bob00001')]
                successes, errors = [], []
                for job in jobs:
                    try:
                        successes.append(job.result(timeout=5))
                    except ValueError as exc:
                        errors.append(str(exc))
            self.assertEqual(len(successes), 1)
            self.assertEqual(len(errors), 1)
            self.assertEqual(whitelist_store.get_by_user_id(old['user_id'])['user_name_12306'], successes[0]['user_name_12306'])

    def test_legacy_user_background_jobs_stay_paused(self):
        with fixture(identities.AccountIdentityTests) as f:
            admin, old = old_user(f)
            self.assertEqual(whitelist_store.all_user_ids(), [admin['user_id']])
            route = {'name': 'route-a', 'enabled': True}
            with patch.object(scheduling.scheduler, 'get_jobs', return_value=[]), patch.object(scheduling.rs, 'expire_oneshot_routes', return_value=[]), patch.object(scheduling, '_schedule_one') as add:
                scheduling.reload_jobs(old['user_id'])
            add.assert_not_called()
            with patch.object(grab_runner, 'get_route', return_value=route), patch.object(grab_runner, '_run_route_locked') as run:
                result = grab_runner.run_route(old['user_id'], 'route-a', start_now=True)
            self.assertTrue(result['skipped'])
            self.assertIn('尚未核实', result['reason'])
            run.assert_not_called()

    def test_owner_recovery_command_preserves_owner_and_requires_confirmation(self):
        with fixture(identities.AccountIdentityTests) as f:
            old = f.legacy()
            arguments = ['recovery', '--user-id', old['user_id'], '--account-name', 'alice001']
            with patch.object(sys, 'argv', arguments), self.assertRaises(SystemExit):
                account_recovery.main()
            self.assertEqual(whitelist_store.get_by_user_id(old['user_id']), old)
            with patch.object(sys, 'argv', arguments + ['--confirm']):
                account_recovery.main()
            self.assertEqual(owner_store.get_owner_user_id(), old['user_id'])
            self.assertEqual(whitelist_store.get_by_user_name('alice001')['user_id'], old['user_id'])
            self.assertFalse(cfg.user_session_cookies_file(old['user_id']).exists())


class NoticeRecoveryTests(unittest.TestCase):
    def test_notification_setting_read_error_does_not_discard_fresh_orders(self):
        with fixture(workflows.WorkflowTests) as f:
            _, final = f.notification_query()
            with patch.object(notifier, 'skip_reason', side_effect=OSError('synthetic-config-read')):
                result = f.web_refresh()
            self.assertFalse(result['partial'])
            self.assertEqual(result['tickets'], [final])
            self.assertTrue(oh._read_cache(f.uid)['candidate_notifications'])
            oh._send_saved_candidate_notices(f.uid)
            f.push.assert_called_once()

    def test_saved_notice_is_sent_on_timeout_partial_logout_missing_cookies_and_error(self):
        failures = [('timeout', requests.Timeout('synthetic')), ('partial', None),
                    ('logout', login.LoginRequiredError('synthetic')), ('missing', None), ('error', ValueError('synthetic'))]
        for kind, error in failures:
            with self.subTest(kind=kind), fixture(workflows.WorkflowTests) as f:
                _, final = f.notification_query()
                f.web_refresh()
                oh._user_states.clear()
                if kind == 'missing':
                    cfg.user_session_cookies_file(f.uid).unlink()
                with patch.object(oh, 'query_history', side_effect=error, return_value=f.fresh([final], partial=kind == 'partial')):
                    oh.auto_refresh_one(f.uid)
                f.push.assert_called_once()
                self.assertTrue(next(iter(oh._read_cache(f.uid)['candidate_notifications'].values()))['accepted'])

    def test_send_failure_retries_after_restart_without_waiting_for_order_recovery(self):
        with fixture(workflows.WorkflowTests) as f:
            f.notification_query()
            f.web_refresh()
            with patch.object(oh, 'query_history', side_effect=requests.Timeout('synthetic')), patch.object(oh, '_record_network_fail'):
                f.push.return_value = {'subscribed': True, 'results': {'serverchan': False}}
                oh.auto_refresh_one(f.uid)
                notice = next(iter(oh._read_cache(f.uid)['candidate_notifications'].values()))
                self.assertFalse(notice['accepted'])
                self.assertNotIn('skipped_reason', notice)
                oh._user_states.clear()
                f.push.return_value = copy.deepcopy(workflows.ACCEPTED)
                oh.auto_refresh_one(f.uid)
                oh.auto_refresh_one(f.uid)
            self.assertEqual(f.push.call_count, 2)

    def test_saved_notice_retries_on_minutes_without_order_refresh(self):
        with fixture(workflows.WorkflowTests) as f:
            f.notification_query()
            f.web_refresh()
            oh._state_for(f.uid).cold_start_done = True
            with patch.object(whitelist_store, 'all_user_ids', return_value=[f.uid]), patch.object(oh, 'query_history') as query:
                oh.auto_refresh_all(pending_only=True)
            query.assert_not_called()
            f.push.assert_called_once()

    def test_event_muted_at_discovery_is_not_replayed_when_enabled_before_first_send(self):
        for reason in ('not_subscribed', 'not_allowed', 'not_configured'):
            with self.subTest(reason=reason), fixture(workflows.WorkflowTests) as f:
                f.notification_query()
                config = {'events': ['candidate_success'], 'serverchan_key': 'synthetic-key'}
                if reason == 'not_subscribed':
                    config['events'] = []
                if reason == 'not_configured':
                    config['serverchan_key'] = ''
                with patch.object(notifier, 'skip_reason', wraps=REAL_SKIP_REASON), \
                        patch.object(notifier, 'is_user_allowed', return_value=reason != 'not_allowed') as allowed, \
                        patch.object(notifier.notify_config, 'get', return_value=config):
                    f.web_refresh()
                    config.update(events=['candidate_success'], serverchan_key='synthetic-key')
                    allowed.return_value = True
                    oh._user_states.clear()
                    oh.auto_refresh_one(f.uid)
                f.push.assert_not_called()
                notice = next(iter(oh._read_cache(f.uid)['candidate_notifications'].values()))
                self.assertEqual(notice['skipped_reason'], reason)
                self.assertFalse(notice['accepted'])

    def test_disabled_after_queueing_is_terminal_and_not_a_send_failure(self):
        with fixture(workflows.WorkflowTests) as f:
            f.notification_query()
            f.web_refresh()
            with patch.object(notifier, 'skip_reason', return_value='not_allowed'):
                oh.auto_refresh_one(f.uid)
            oh.auto_refresh_one(f.uid)
            f.push.assert_not_called()
            notice = next(iter(oh._read_cache(f.uid)['candidate_notifications'].values()))
            self.assertEqual(notice['skipped_reason'], 'not_allowed')

    def test_subscription_changed_during_send_is_not_replayed(self):
        with fixture(workflows.WorkflowTests) as f:
            f.notification_query()
            f.web_refresh()
            f.push.return_value = {'subscribed': False, 'results': {}}
            oh.auto_refresh_one(f.uid)
            f.push.return_value = workflows.ACCEPTED
            oh._user_states.clear()
            oh.auto_refresh_one(f.uid)
            f.push.assert_called_once()
            self.assertEqual(next(iter(oh._read_cache(f.uid)['candidate_notifications'].values()))['skipped_reason'], 'not_subscribed')

    def test_send_exception_keeps_pending_notice_for_retry(self):
        with fixture(workflows.WorkflowTests) as f:
            f.notification_query()
            f.web_refresh()
            f.push.side_effect = OSError('synthetic-notification-failure')
            oh.auto_refresh_one(f.uid)
            self.assertFalse(next(iter(oh._read_cache(f.uid)['candidate_notifications'].values()))['accepted'])
            f.push.side_effect = None
            oh.auto_refresh_one(f.uid)
            self.assertEqual(f.push.call_count, 2)

    def test_simultaneous_refresh_and_senders_do_not_repeat_notice(self):
        with fixture(workflows.WorkflowTests) as f:
            f.notification_query()
            f.web_refresh()
            with ThreadPoolExecutor(max_workers=3) as pool:
                jobs = [pool.submit(oh._send_saved_candidate_notices, f.uid) for _ in range(2)]
                jobs.append(pool.submit(f.web_refresh))
                for job in jobs:
                    job.result(timeout=5)
            oh._send_saved_candidate_notices(f.uid)
            f.push.assert_called_once()


if __name__ == '__main__':
    unittest.main()
