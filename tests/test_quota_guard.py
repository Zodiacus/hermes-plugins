"""Offline quota-guard regression tests; no credentials or provider requests."""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_guard():
    path = ROOT / 'quota-guard' / '__init__.py'
    spec = importlib.util.spec_from_file_location('quota_guard_test', path,
                                                submodule_search_locations=[str(path.parent)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue((ROOT / 'quota-guard' / '__init__.py').exists(), 'plugin must exist')
        self.g = load_guard()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        p = patch.object(self.g.quota_status, 'hermes_home', return_value=self.home)
        p.start()
        self.addCleanup(p.stop)
        # Refresh scheduling is observed, but provider subprocesses never run in this suite.
        self.real_refresh_background = self.g.quota_status._refresh_background
        p = patch.object(self.g.quota_status, '_refresh_background')
        self.refresh = p.start()
        self.addCleanup(p.stop)
        self.config = {'delegation': {'backend': 'model_map', 'backends': {'model_map': {
            'options': [
                {'name': 'deep', 'provider': 'anthropic', 'model': 'claude-test'},
                {'name': 'code', 'provider': 'openai-codex', 'model': 'gpt-test'},
                {'name': 'local', 'provider': 'custom:local', 'model': 'qwen'},
            ]}}}}
        p = patch.object(self.g, 'load_config_readonly', side_effect=lambda: self.config)
        self.config_loader = p.start()
        self.addCleanup(p.stop)
        self.values = {}
        self.hooks = {}
        outer = self
        class Context:
            def get_config(self, key, default=None):
                return outer.values.get(key, default)
            def register_hook(self, name, fn):
                outer.hooks[name] = fn
        self.g.register(Context())
        self.out = self.home / 'data' / 'quota-guard'
        self.cache = self.home / 'cache' / 'quota-status' / 'snapshot.json'
        with closing(sqlite3.connect(self.home / 'state.db')) as con, con:
            con.execute('CREATE TABLE sessions (source TEXT, model TEXT, billing_provider TEXT, '
                        'ended_at REAL, last_activity_at REAL)')
        self.snapshot()

    def snapshot(self, claude=20, codex=20, age=0):
        providers = {}
        for pid, used in [('anthropic', claude), ('openai-codex', codex)]:
            # a successful check sets both times; failed/unsupported checks are built by the tests that need them
            providers[pid] = {'checked': time.time() - age, 'error': None,
                              'good': {'session': used, 'week': 45, 'fetched': time.time() - age}}
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        self.cache.write_text(json.dumps({'schema': 1, 'providers': providers, 'local': {}}))

    def call(self, option='deep', **kwargs):
        return self.hooks['pre_tool_call'](tool_name='delegate_task',
                                           args={'goal': 'test', 'option': option}, **kwargs)

    def test_delegate_snapshot(self):
        self.assertIsNone(self.call())
        self.snapshot(claude=70)
        self.assertEqual(self.call()['action'], 'block')
        self.snapshot(age=1201)
        result = self.call()
        self.assertIn('refreshed', result['message'])
        self.assertIn('minute', result['message'])
        self.assertTrue(self.refresh.called)
        self.assertIsNone(self.call('code'))
        self.cache.unlink()
        self.assertEqual(self.call()['action'], 'block')
        self.assertIsNone(self.call('code'))
        self.assertIn('WARN', (self.out / 'guard.log').read_text())
        self.snapshot(claude=None, codex=None)
        self.assertEqual(self.call()['action'], 'block')

    def set_entry(self, pid, **fields):
        data = json.loads(self.cache.read_text())
        data['providers'][pid].update(fields)
        self.cache.write_text(json.dumps(data))

    def test_good_fetched_not_checked_controls_freshness(self):
        self.snapshot(age=1201)
        self.set_entry('anthropic', checked=time.time(), error='quota check failed')  # just failed, old good
        result = self.call()
        self.assertIn('Claude quota could not be read', result['message'])
        self.assertIn('hermes usage --provider anthropic', result['message'])
        self.assertFalse(self.refresh.called)  # a check failed <2 min ago: no new check on every retry
        self.set_entry('anthropic', checked=time.time() - 121)
        self.assertIn('being refreshed', self.call()['message'])
        self.assertTrue(self.refresh.called)
        self.snapshot()
        data = json.loads(self.cache.read_text())
        data['providers']['anthropic'].update(checked=0, error='quota check failed')
        self.cache.write_text(json.dumps(data))
        self.assertIsNone(self.call())

    def test_multi_task_and_explicit_routes(self):
        hook = self.hooks['pre_tool_call']
        result = hook(tool_name='delegate_task', args={'tasks': [{'option': 'deep'}, {'option': 'deep'}]})
        self.assertIn('at most ONE', result['message'])
        result = hook(tool_name='delegate_task', args={'tasks': [{'option': 'local'}, {'goal': 'oops'}]})
        self.assertIn('explicit option', result['message'])
        self.assertIsNone(hook(tool_name='delegate_task', args={'tasks': [{'option': 'local'}, {'option': 'code'}]}))
        self.assertIn('unknown option', self.call('not-a-route')['message'])

    def test_unrouted(self):
        result = self.hooks['pre_tool_call'](tool_name='delegate_task', args={'goal': 'read'})
        self.assertIn('explicit option', result['message'])

    def test_unreadable_routes_fail_closed(self):
        self.config = {'delegation': {'backend': 'model_map'}}
        self.assertIn('admission check failed', self.call()['message'])
        self.config_loader.side_effect = OSError('not included in log or output')
        result = self.call()
        self.assertIn(str(self.out / 'guard.log'), result['message'])
        self.assertNotIn('not included', (self.out / 'guard.log').read_text())

    def test_route_removed_from_config_is_refused(self):
        self.assertIsNone(self.call('local'))
        options = self.config['delegation']['backends']['model_map']['options']
        options[:] = [r for r in options if r['name'] != 'local']
        self.assertIn('unknown option', self.call('local')['message'])

    def test_claude_model_behind_alias_provider(self):
        self.config['delegation']['backends']['model_map']['options'].append(
            {'name': 'alias', 'provider': 'custom:proxy', 'model': 'anthropic/CLAUDE-test'})
        self.snapshot(claude=75)
        self.assertEqual(self.call('alias')['action'], 'block')

    def test_control_actions_allowed(self):
        self.config_loader.side_effect = OSError('must not read routes')
        for action in ('list', 'steer', 'stop', 'continue'):
            self.assertIsNone(self.hooks['pre_tool_call'](tool_name='delegate_task', args={'action': action}))

    def test_corrupt_cache(self):
        self.cache.write_text('corrupt quota!')
        self.assertIn('refreshed', self.call()['message'])
        self.assertIsNone(self.call('code'))

    def test_invalid_snapshot_numbers(self):
        for used in (float('nan'), float('inf'), -1, 101, True, '85'):
            with self.subTest(used=used):
                self.snapshot(claude=used)  # a just-finished check without a valid session percentage
                self.assertIn('Claude quota could not be read', self.call()['message'])
                self.assertFalse(self.refresh.called)

    def insert_workers(self, rows):
        with closing(sqlite3.connect(self.home / 'state.db')) as con, con:
            con.execute('DELETE FROM sessions')
            con.executemany('INSERT INTO sessions VALUES (?,?,?,?,?)', rows)

    def expire_reservation(self):
        path = self.out / 'claude-admission.json'
        if path.exists():
            path.write_text(json.dumps({'ts': time.time() - self.g.RESERVE_AGE - 1}))

    def test_running_claude(self):
        self.insert_workers([
            ('desktop', 'claude-test', None, None, time.time()),
            ('subagent', 'claude-test', None, time.time(), time.time()),
            ('subagent', 'claude-test', None, None, time.time() - 601)])
        self.assertIsNone(self.call())
        self.assertIn('admitted', self.call()['message'])
        self.expire_reservation()
        self.insert_workers([('subagent', 'claude-test', None, None, time.time())])
        self.assertIn('already running', self.call()['message'])
        self.assertIsNone(self.call('code'))

    def test_running_claude_provider_alias_after_reservation_expiry(self):
        self.assertIsNone(self.call())
        for provider, model in [('anthropic', 'opus-alias'), ('custom:Claude-proxy', 'opus-alias'),
                                ('custom:proxy', 'anthropic/CLAUDE-test'), (None, 'claude-test'),
                                ('anthropic', None)]:
            with self.subTest(provider=provider, model=model):
                self.expire_reservation()
                self.insert_workers([('subagent', model, provider, None, time.time())])
                self.assertIn('already running', self.call()['message'])

    def test_db_failure_refuses_claude_admission(self):
        with patch.object(self.g.sqlite3, 'connect', side_effect=sqlite3.OperationalError('private details')):
            self.assertIn('admission check failed', self.call()['message'])
        self.assertNotIn('private details', (self.out / 'guard.log').read_text())

    def test_schema_failure_refuses_claude_admission(self):
        with closing(sqlite3.connect(self.home / 'state.db')) as con, con:
            con.execute('DROP TABLE sessions')
        self.assertIn('admission check failed', self.call()['message'])

    def test_atomic_claude_admission(self):
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.call(), range(8)))
        self.assertEqual(sum(r is None for r in results), 1)

    def test_default_backend_with_delegation_provider(self):
        self.config = {'delegation': {'provider': 'anthropic', 'model': 'opus-alias'}}
        self.snapshot(claude=70)
        self.assertEqual(self.call(None)['action'], 'block')
        self.config['delegation'] = {'backend': 'default', 'provider': 'openai-codex', 'model': 'gpt-test'}
        self.snapshot(codex=70)
        self.assertEqual(self.call(None)['action'], 'block')

    def test_default_backend_inherits_parent_model(self):
        self.config = {'model': {'provider': 'anthropic'}, 'delegation': {}}
        self.hooks['pre_llm_call'](session_id='parent', platform='desktop', model='claude-test')
        self.snapshot(claude=70)
        self.assertEqual(self.call(None, session_id='parent')['action'], 'block')
        self.assertIsNone(self.call(None, session_id='unseen'))

    def test_unknown_backend_allowed_log_once(self):
        self.config = {'delegation': {'backend': 'profile_routes'}}
        self.assertIsNone(self.call())
        self.assertIsNone(self.call())
        self.assertEqual((self.out / 'guard.log').read_text().count('cannot classify delegation backend'), 1)

    def test_no_tracked_claude_provider_not_guarded(self):
        self.values['providers'] = ['openai-codex']
        self.snapshot(claude=99)
        self.assertIsNone(self.call())
        self.expire_reservation()
        self.assertIsNone(self.call())
        self.assertEqual((self.out / 'guard.log').read_text().count('no tracked Claude provider'), 1)
        # one_claude_worker still applies: it limits concurrency, not quota
        self.assertIn('admitted', self.call()['message'])

    def test_settings_override_thresholds(self):
        self.values['limits'] = {'Claude': {'delegate': 50}, 'Codex': {'delegate': 90}}
        self.snapshot(claude=50, codex=89)
        self.assertEqual(self.call()['action'], 'block')
        self.assertIsNone(self.call('code'))
        self.snapshot(codex=90)
        self.assertEqual(self.call('code')['action'], 'block')

    def test_invalid_settings_fall_back_and_log(self):
        self.values.update(limits=['not', 'a', 'mapping'], max_age_minutes=0,
                           refresh_minutes='soon', one_claude_worker='yes', require_option=1,
                           ledger=None, providers=[7])
        self.snapshot(claude=70)
        self.assertEqual(self.call()['action'], 'block')
        expected = dict(self.g.DEFAULTS, limits=self.g.parse_limits(None))
        self.assertEqual(self.g.settings(), expected)
        log = (self.out / 'guard.log').read_text()
        self.assertIn('invalid setting limits', log)
        self.assertIn('invalid setting refresh_minutes', log)

    # ---- per-subscription limits

    def limits(self, raw):
        self.values['limits'] = raw
        self.g._settings_cache.clear()
        return self.g.settings()['limits']

    def test_limits_defaults(self):
        self.assertEqual(self.limits(None), {'Claude': {'delegate': 70.0, 'stop': 85.0, 'strict': True},
                                             'Codex': {'delegate': 70.0, 'stop': 70.0, 'strict': False}})

    def test_limits_merge_per_field_and_case_insensitive(self):
        got = self.limits({'claude': {'stop': 90}, 'OLLAMA': {'delegate': '80'}})
        self.assertEqual(got['Claude'], {'delegate': 70.0, 'stop': 90.0, 'strict': True})
        self.assertEqual(got['Codex'], {'delegate': 70.0, 'stop': 70.0, 'strict': False})
        self.assertEqual(got['Ollama'], {'delegate': 80.0, 'stop': None, 'strict': False})

    def test_limits_off_forms(self):
        for off in ('off', 'OFF', None, False, 'none', 'disabled'):
            with self.subTest(off=off):
                got = self.limits({'Codex': off, 'Claude': {'stop': off}})
                self.assertNotIn('Codex', got)
                self.assertIsNone(got['Claude']['stop'])
                self.assertEqual(got['Claude']['delegate'], 70.0)

    def test_limits_invalid_parts_keep_defaults_and_log_once(self):
        bad = {'Claude': {'delegate': 150, 'stop': float('nan'), 'strict': 'yes', 'colour': 1},
               'Codex': 'soon', 'Gemini': {'delegate': 10}, 7: {}}
        for _ in range(3):
            got = self.limits(bad)
        self.assertEqual(got['Claude'], {'delegate': 70.0, 'stop': 85.0, 'strict': True})
        self.assertEqual(got['Codex'], {'delegate': 70.0, 'stop': 70.0, 'strict': False})
        self.assertNotIn('Gemini', got)
        log = (self.out / 'guard.log').read_text()
        for text in ('limits.Claude.delegate', 'limits.Claude.stop', 'limits.Claude.strict',
                     'limits.Claude.colour', 'limits.Codex: expected', "unknown subscription 'Gemini'"):
            self.assertEqual(log.count(text), 1, text)

    def test_limits_booleans_and_strings_as_numbers(self):
        got = self.limits({'Claude': {'delegate': True, 'stop': ' 60 '}})
        self.assertEqual(got['Claude']['delegate'], 70.0)  # a boolean is not a percent
        self.assertEqual(got['Claude']['stop'], 60.0)

    def ollama_setup(self, used=50, age=0):
        options = self.config.get('delegation', {}).get('backends', {}).get('model_map', {}).get('options')
        if options is not None and not any(o['name'] == 'kimi' for o in options):
            options.append({'name': 'kimi', 'provider': 'ollama-cloud', 'model': 'kimi-k3'})
            options.append({'name': 'oss', 'provider': 'ollama-cloud', 'model': 'gpt-oss:120b'})
        data = json.loads(self.cache.read_text())
        data['providers']['ollama-cloud'] = {'checked': time.time() - age, 'error': None,
                                             'good': {'session': used, 'week': 10, 'fetched': time.time() - age}}
        self.cache.write_text(json.dumps(data))

    def test_ollama_not_limited_by_default(self):
        self.ollama_setup(used=99)
        self.assertIsNone(self.call('kimi'))

    def test_ollama_limit_added(self):
        self.values['limits'] = {'Ollama': {'delegate': 80, 'stop': 90}}
        self.ollama_setup(used=79)
        self.assertIsNone(self.call('kimi'))
        self.ollama_setup(used=80)
        self.assertEqual(self.call('kimi')['message'], 'quota-guard: Ollama at 80% -- delegation refused.')
        # a gpt-oss model on Ollama Cloud draws on Ollama, not Codex
        self.assertEqual(self.call('oss')['message'], 'quota-guard: Ollama at 80% -- delegation refused.')
        self.snapshot(codex=99)
        self.ollama_setup(used=10)
        self.assertIsNone(self.call('oss'))

    def test_ollama_running_worker_stop_and_chat_warning(self):
        self.values['limits'] = {'Ollama': {'stop': 90}}
        self.ollama_setup(used=90)
        hook, tool, post = self.hooks['pre_llm_call'], self.hooks['pre_tool_call'], self.hooks['post_api_request']
        hook(session_id='kid', platform='subagent', model='kimi-k3')
        self.assertIsNone(tool(tool_name='read_file', session_id='kid'))  # provider not known yet
        post(session_id='kid', platform='subagent', provider='ollama-cloud', model='kimi-k3', usage={})
        self.assertEqual(tool(tool_name='read_file', session_id='kid')['message'],
                         'quota-guard: Ollama at 90% -- write your checkpoint/progress into your final answer now '
                         'and stop.')
        post(session_id='chat', platform='desktop', provider='ollama-cloud', model='kimi-k3', usage={})
        self.assertIn('Ollama at 90%', hook(session_id='chat', platform='desktop', model='kimi-k3')['context'])
        self.assertIsNone(hook(session_id='chat', platform='desktop', model='kimi-k3'))

    def test_provider_forgotten_when_model_changes(self):
        self.values['limits'] = {'Ollama': {'stop': 90}}
        self.ollama_setup(used=95)
        hook, post = self.hooks['pre_llm_call'], self.hooks['post_api_request']
        post(session_id='chat', platform='desktop', provider='ollama-cloud', model='kimi-k3', usage={})
        self.assertIsNone(hook(session_id='chat', platform='desktop', model='qwen-local'))
        self.assertIsNone(self.g._sessions[self.g.session_key('chat')].get('provider'))

    def test_ollama_missing_reading_allowed_unless_strict(self):
        self.values['limits'] = {'Ollama': {'delegate': 80}}
        self.ollama_setup(used=10, age=5000)
        self.assertIsNone(self.call('kimi'))
        self.assertIn('Ollama quota reading missing/stale', (self.out / 'guard.log').read_text())
        self.values['limits'] = {'Ollama': {'delegate': 80, 'strict': True}}
        self.g._settings_cache.clear()
        self.assertIn('Ollama quota reading is being refreshed', self.call('kimi')['message'])
        self.set_entry('ollama-cloud', checked=time.time(), error=self.g.quota_status.ERR_FETCH)
        self.assertEqual(self.call('kimi')['message'], 'quota-guard: Ollama quota could not be read (check '
                         'OLLAMA_API_KEY); use a non-Ollama route or ask the user.')
        self.set_entry('ollama-cloud', error=self.g.quota_status.ERR_NO_KEY, good=None)
        self.assertIsNone(self.call('kimi'))  # no key at all: Ollama cannot be guarded, logged once
        self.assertIn('Ollama returned no quota data', (self.out / 'guard.log').read_text())

    # ---- Codex plans without a session window

    def weekly_snapshot(self, week=45, *, pid='openai-codex', session=None, session_resets=None, age=0):
        now = time.time() - age
        self.set_entry(pid, checked=now, error=None, good={
            'session': session, 'session_resets': session_resets, 'week': week,
            'week_resets': '2030-01-05T10:00:00+00:00', 'fetched': now})

    def test_codex_weekly_only_delegate_boundaries(self):
        for used in (0, 69, 70, 72, 100):
            with self.subTest(used=used):
                self.weekly_snapshot(used)
                result = self.call('code')
                if used < 70:
                    self.assertIsNone(result)
                else:
                    self.assertEqual(result, {'action': 'block', 'message':
                        f'quota-guard: Codex weekly quota at {used}% -- delegation refused.'})

    def test_codex_weekly_only_custom_delegate_limit(self):
        self.limits({'Codex': {'delegate': 60}})
        self.weekly_snapshot(59)
        self.assertIsNone(self.call('code'))
        self.weekly_snapshot(60)
        self.assertEqual(self.call('code'), {'action': 'block', 'message':
                         'quota-guard: Codex weekly quota at 60% -- delegation refused.'})

    def test_codex_weekly_only_running_worker_stop(self):
        self.limits({'Codex': {'stop': 80}})
        self.weekly_snapshot(79)
        self.hooks['pre_llm_call'](session_id='kid', platform='subagent', model='gpt-1-test')
        tool = self.hooks['pre_tool_call']
        self.assertIsNone(tool(tool_name='read_file', session_id='kid'))
        self.weekly_snapshot(80)
        self.assertEqual(tool(tool_name='read_file', session_id='kid'), {'action': 'block', 'message':
                         'quota-guard: Codex weekly quota at 80% -- write your checkpoint/progress '
                         'into your final answer now and stop.'})

    def test_codex_weekly_only_chat_warning_once(self):
        self.weekly_snapshot(72)
        hook = self.hooks['pre_llm_call']
        self.assertEqual(hook(session_id='chat', platform='cli', model='gpt-1-test'), {'context':
                         'quota-guard: Codex weekly quota at 72% -- quota is high; '
                         'checkpoint progress and avoid further Codex delegation.'})
        self.assertIsNone(hook(session_id='chat', platform='cli', model='gpt-1-test'))
        self.assertIsNone(self.hooks['pre_tool_call'](tool_name='read_file', session_id='chat'))

    def test_codex_weekly_only_stale_is_missing(self):
        self.limits({'Codex': {'strict': True}})
        for max_age, age in ((20, 1201), (1, 61)):
            with self.subTest(max_age=max_age, age=age):
                self.values['max_age_minutes'] = max_age
                self.g._settings_cache.clear()
                self.weekly_snapshot(99, age=age)
                self.assertIn('being refreshed', self.call('code')['message'])
                self.hooks['pre_llm_call'](session_id='kid', platform='subagent', model='gpt-1-test')
                self.assertIsNone(self.hooks['pre_tool_call'](tool_name='read_file', session_id='kid'))
        self.assertTrue(self.refresh.called)

    def test_codex_missing_session_with_reset_is_not_weekly_only(self):
        self.limits({'Codex': {'strict': True}})
        self.weekly_snapshot(45, session_resets='2030-01-01T10:00:00+00:00')
        self.assertIn('Codex quota could not be read', self.call('code')['message'])
        self.assertFalse(self.refresh.called)

    def test_codex_invalid_session_is_not_weekly_only(self):
        self.limits({'Codex': {'strict': True}})
        for used in (float('nan'), float('inf'), -1, 101, True, '10'):
            with self.subTest(used=used):
                self.weekly_snapshot(45, session=used)
                self.assertIn('Codex quota could not be read', self.call('code')['message'])
                self.assertFalse(self.refresh.called)

    def test_codex_weekly_only_invalid_week_is_missing(self):
        self.limits({'Codex': {'strict': True}})
        for used in (None, float('nan'), float('inf'), -1, 101, True, '45'):
            with self.subTest(used=used):
                self.weekly_snapshot(used)
                self.assertIn('Codex quota could not be read', self.call('code')['message'])
                self.assertFalse(self.refresh.called)

    def test_codex_session_takes_precedence_over_week(self):
        self.weekly_snapshot(95, session=10)
        self.assertIsNone(self.call('code'))
        self.hooks['pre_llm_call'](session_id='kid', platform='subagent', model='gpt-1-test')
        self.assertIsNone(self.hooks['pre_tool_call'](tool_name='read_file', session_id='kid'))
        self.assertIsNone(self.hooks['pre_llm_call'](session_id='chat', platform='cli', model='gpt-1-test'))
        self.weekly_snapshot(95, session=70)
        self.assertEqual(self.call('code')['message'], 'quota-guard: Codex at 70% -- delegation refused.')

    def test_claude_missing_session_does_not_use_week(self):
        self.weekly_snapshot(45, pid='anthropic')
        self.assertIn('Claude quota could not be read', self.call()['message'])

    def test_ollama_missing_session_does_not_use_week(self):
        self.limits({'Ollama': {'delegate': 70, 'strict': True}})
        self.ollama_setup(used=None)
        self.weekly_snapshot(45, pid='ollama-cloud')
        self.assertIn('Ollama quota could not be read', self.call('kimi')['message'])

    def test_codex_weekly_only_satisfies_strict(self):
        self.limits({'Codex': {'strict': True}})
        for resets in (None, ''):
            with self.subTest(session_resets=resets):
                self.weekly_snapshot(45, session_resets=resets)
                self.assertIsNone(self.call('code'))

    def test_codex_weekly_only_has_no_warning_or_forced_refresh(self):
        for age in (0, 121):
            with self.subTest(age=age):
                self.weekly_snapshot(45, age=age)
                with patch.object(self.g.quota_status, 'get_snapshot', wraps=self.g.quota_status.get_snapshot) as snap:
                    self.assertIsNone(self.call('code'))
                self.assertEqual(snap.call_count, 1)
                self.assertEqual(snap.call_args.kwargs['mode'], 'cache')
                self.refresh.assert_not_called()
                log = (self.out / 'guard.log').read_text() if (self.out / 'guard.log').exists() else ''
                self.assertNotIn('WARN', log)

    def test_codex_weekly_only_is_not_a_recent_failure(self):
        self.weekly_snapshot(45)
        providers = self.g.quota_status.resolve_providers(self.config)
        snap = self.g.quota_status.get_snapshot(providers, config=self.config, mode='cache')
        entries = self.g.scoped(snap, 'Codex', 'openai-codex')
        self.assertFalse(self.g.failed_recently(entries, 120))

    def test_codex_weekly_only_off_allows_delegation_worker_and_chat(self):
        self.limits({'Codex': 'off'})
        self.weekly_snapshot(100)
        self.assertIsNone(self.call('code'))
        hook = self.hooks['pre_llm_call']
        hook(session_id='kid', platform='subagent', model='gpt-1-test')
        self.assertIsNone(self.hooks['pre_tool_call'](tool_name='read_file', session_id='kid'))
        self.assertIsNone(hook(session_id='chat', platform='cli', model='gpt-1-test'))

    def test_codex_off_allows_codex_at_any_level(self):
        self.values['limits'] = {'Codex': 'off'}
        self.snapshot(codex=100)
        self.assertIsNone(self.call('code'))
        self.hooks['pre_llm_call'](session_id='kid', platform='subagent', model='gpt-6.1-sol')
        self.assertIsNone(self.hooks['pre_tool_call'](tool_name='read_file', session_id='kid'))

    def test_claude_off_still_one_worker_at_a_time(self):
        self.values['limits'] = {'Claude': 'off'}
        self.snapshot(claude=100)
        self.assertIsNone(self.call())
        self.assertIn('admitted', self.call()['message'])

    def test_stop_off_keeps_delegate_limit(self):
        self.values['limits'] = {'Claude': {'stop': 'off'}}
        self.snapshot(claude=99)
        self.assertEqual(self.call()['action'], 'block')
        self.hooks['pre_llm_call'](session_id='kid', platform='subagent', model='claude-test')
        self.assertIsNone(self.hooks['pre_tool_call'](tool_name='read_file', session_id='kid'))
        self.assertIsNone(self.hooks['pre_llm_call'](session_id='chat', platform='cli', model='claude-test'))

    def test_login_without_quota_windows_is_not_guarded(self):
        qs = self.g.quota_status
        self.set_entry('anthropic', checked=time.time(), error=qs.ERR_UNSUPPORTED, good=None)
        self.assertIsNone(self.call())
        self.assertIn('Claude returned no quota data', (self.out / 'guard.log').read_text())
        # the same login after a transient failure, a generic empty answer, or before any check: still refused
        for fields, text in (({'error': qs.ERR_FETCH}, 'could not be read'), ({'error': qs.ERR_EMPTY}, 'could not be read'),
                             ({'error': None, 'checked': None}, 'being refreshed')):
            with self.subTest(fields=fields):
                self.expire_reservation()
                self.set_entry('anthropic', **{'checked': time.time(), 'good': None, **fields})
                self.assertIn(text, self.call()['message'])

    def test_unreadable_second_provider_does_not_block_family(self):
        self.values['providers'] = ['anthropic', 'claude-subscription-directsdk-experimental', 'openai-codex']
        data = json.loads(self.cache.read_text())
        data['providers']['claude-subscription-directsdk-experimental'] = {
            'checked': time.time(), 'error': self.g.quota_status.ERR_UNSUPPORTED, 'good': None}
        self.cache.write_text(json.dumps(data))
        self.assertIsNone(self.call())  # anthropic reads 20%; the API-key login is skipped
        self.snapshot(claude=75)
        self.cache.write_text(self.cache.read_text().replace('"providers": {', '"providers": {'
                              '"claude-subscription-directsdk-experimental": {"checked": 1, "error": '
                              f'"{self.g.quota_status.ERR_UNSUPPORTED}", "good": null}}, ', 1))
        self.expire_reservation()
        self.assertIn('Claude at 75%', self.call()['message'])

    def test_openrouter_claude_model_is_not_the_claude_subscription(self):
        self.config['delegation']['backends']['model_map']['options'].append(
            {'name': 'router', 'provider': 'openrouter', 'model': 'anthropic/claude-test'})
        self.snapshot(claude=99)
        self.assertIsNone(self.call('router'))
        self.assertFalse((self.out / 'claude-admission.json').exists())

    def test_running_worker_classified_by_reported_provider(self):
        self.snapshot(codex=99)
        self.values['limits'] = {'Ollama': {'stop': 90}}
        self.ollama_setup(used=10)
        hook, tool, post = self.hooks['pre_llm_call'], self.hooks['pre_tool_call'], self.hooks['post_api_request']
        # gpt-oss on Ollama Cloud: not Codex by name, and Ollama once the provider is reported
        hook(session_id='kid', platform='subagent', model='gpt-oss:120b')
        self.assertIsNone(tool(tool_name='read_file', session_id='kid'))
        post(session_id='kid', platform='subagent', provider='ollama-cloud', model='gpt-oss:120b', usage={})
        hook(session_id='kid', platform='subagent', model='gpt-oss:120b')  # next turn keeps the provider
        self.assertEqual(self.g._sessions[self.g.session_key('kid')]['provider'], 'ollama-cloud')
        self.assertIsNone(tool(tool_name='read_file', session_id='kid'))
        # a GPT model through OpenRouter is not the Codex subscription
        post(session_id='kid2', platform='subagent', provider='openrouter', model='openai/gpt-6.1', usage={})
        hook(session_id='kid2', platform='subagent', model='openai/gpt-6.1')
        self.assertIsNone(tool(tool_name='read_file', session_id='kid2'))

    # ---- regressions from the adversarial review

    def entry(self, used=None, error=None, checked=None, age=0):
        good = None if used is None else {'session': used, 'week': 1, 'fetched': time.time() - age}
        return {'checked': time.time() - age if checked is None else checked, 'error': error, 'good': good}

    def write_entries(self, **entries):
        data = {'schema': 1, 'providers': {k.replace('_', '-'): v for k, v in entries.items()}, 'local': {}}
        self.cache.write_text(json.dumps(data))

    def test_r1_directsdk_timeout_keeps_strict_claude_refusing(self):
        # A DirectSDK usage timeout is a transient ERR_FETCH (see test_quota_status); the guard must refuse.
        self.config['delegation']['backends']['model_map']['options'][0]['provider'] = \
            'claude-subscription-directsdk-experimental'
        self.write_entries(**{'claude_subscription_directsdk_experimental':
                              self.entry(error=self.g.quota_status.ERR_FETCH, checked=time.time())})
        self.assertIn('Claude quota could not be read', self.call()['message'])

    def test_r2_model_only_override_keeps_parent_provider(self):
        self.values['limits'] = {'Ollama': {'delegate': 50}}
        self.config = {'model': {'provider': 'custom:local'}, 'delegation': {'model': 'kimi-k3'}}
        self.write_entries(ollama_cloud=self.entry(95))
        post, hook = self.hooks['post_api_request'], self.hooks['pre_llm_call']
        post(session_id='p', platform='cli', provider='ollama-cloud', model='glm-5', usage={})
        hook(session_id='p', platform='cli', model='glm-5')
        self.assertEqual(self.call(None, session_id='p')['message'], 'quota-guard: Ollama at 95% -- delegation refused.')
        # a model-only override named like Codex still runs on the parent's (Ollama) provider
        self.config['delegation'] = {'model': 'gpt-oss:120b'}
        self.assertIn('Ollama at 95%', self.call(None, session_id='p')['message'])

    def test_r2_route_resolution_matches_hermes(self):
        r = self.g.resolve_route
        self.assertEqual(r({}, 'ollama-cloud', 'kimi'), ('ollama-cloud', 'kimi'))
        self.assertEqual(r({'model': 'm'}, 'openai-codex', 'x'), ('openai-codex', 'm'))
        self.assertEqual(r({'provider': 'anthropic'}, 'ollama-cloud', 'x'), ('anthropic', 'x'))
        self.assertEqual(r({'base_url': 'http://h/v1', 'model': 'claude-x'}, 'openai-codex', ''), ('custom', 'claude-x'))
        self.assertEqual(r({'base_url': 'http://h/v1', 'provider': 'custom'}, 'anthropic', 'm'), ('custom', 'm'))
        self.assertEqual(r({'base_url': 'http://h/v1', 'provider': 'openrouter'}, '', 'm'), ('openrouter', 'm'))
        self.assertEqual(r({'base_url': 'http://h/v1', 'provider': 'openrouter', 'api_key': 'k'}, '', 'm'), ('custom', 'm'))
        self.assertEqual(r({'base_url': 'http://h', 'provider': 'bedrock', 'api_key': 'k'}, '', 'm'), ('bedrock', 'm'))

    def test_r2_model_map_route_with_base_url_only_is_accepted(self):
        options = self.config['delegation']['backends']['model_map']['options']
        options.append({'name': 'proxy', 'base_url': 'http://192.0.2.10/v1', 'model': 'claude-proxy-model'})
        self.snapshot(claude=99)
        self.assertEqual(self.call('proxy')['message'], 'quota-guard: Claude at 99% -- delegation refused.')
        options.append({'name': 'bad', 'provider': 7})
        self.assertIn('admission check failed', self.call('code')['message'])

    def test_r3_each_claude_account_checked_on_its_own(self):
        options = self.config['delegation']['backends']['model_map']['options']
        options.append({'name': 'sub', 'provider': 'claude-subscription-directsdk-experimental', 'model': 'claude-x'})
        self.write_entries(anthropic=self.entry(99), openai_codex=self.entry(1),
                           claude_subscription_directsdk_experimental=self.entry(10))
        self.assertEqual(self.call('deep')['message'], 'quota-guard: Claude at 99% -- delegation refused.')
        self.assertIsNone(self.call('sub'))  # the other account is at 10%

    def test_r3_custom_claude_route_uses_highest_claude_reading(self):
        options = self.config['delegation']['backends']['model_map']['options']
        options.append({'name': 'sub', 'provider': 'claude-subscription-directsdk-experimental', 'model': 'claude-x'})
        options.append({'name': 'proxy', 'provider': 'custom:claude-proxy', 'model': 'x'})
        self.write_entries(anthropic=self.entry(99), claude_subscription_directsdk_experimental=self.entry(10))
        self.assertIn('Claude at 99%', self.call('proxy')['message'])

    def test_r4_known_over_limit_refuses_even_when_another_reading_is_missing(self):
        self.values['providers'] = ['anthropic', 'claude-subscription-directsdk-experimental']
        self.values['limits'] = {'Claude': {'strict': False}}
        options = self.config['delegation']['backends']['model_map']['options']
        options.append({'name': 'proxy', 'provider': 'custom:claude-proxy', 'model': 'x'})
        self.write_entries(anthropic=self.entry(99), claude_subscription_directsdk_experimental=self.entry(checked=0))
        self.assertIn('Claude at 99%', self.call('proxy')['message'])
        self.write_entries(anthropic=self.entry(20), claude_subscription_directsdk_experimental=self.entry(checked=0))
        self.assertIsNone(self.call('proxy'))  # non-strict: the missing reading is logged, not refused
        self.assertIn('Claude quota reading missing/stale', (self.out / 'guard.log').read_text())

    def test_r5_runtime_provider_is_tracked_automatically(self):
        self.values['limits'] = {'Ollama': {'delegate': 50, 'stop': 60}}
        self.config = {'model': {'provider': 'custom:local'}, 'delegation': {}}
        self.write_entries(ollama_cloud=self.entry(95))
        post, hook, tool = self.hooks['post_api_request'], self.hooks['pre_llm_call'], self.hooks['pre_tool_call']
        post(session_id='p', platform='cli', provider='ollama-cloud', model='kimi', usage={})
        hook(session_id='p', platform='cli', model='kimi')
        self.assertIn('Ollama at 95%', self.call(None, session_id='p')['message'])
        # a running subagent whose provider is only known from its API requests is stopped too
        hook(session_id='kid', platform='subagent', model='kimi')
        post(session_id='kid', platform='subagent', provider='ollama-cloud', model='kimi', usage={})
        self.assertIn('Ollama at 95% -- write your checkpoint', tool(tool_name='read_file', session_id='kid')['message'])
        # an explicit providers list is used exactly as given
        self.values['providers'] = ['openai-codex']
        self.g._settings_cache.clear()
        self.assertIsNone(self.call(None, session_id='p'))

    def test_r7_strict_without_delegate_still_requires_a_reading(self):
        for limits in ({'Claude': {'delegate': 'off', 'strict': True}}, {'Ollama': {'strict': True}}):
            with self.subTest(limits=limits):
                self.values['limits'] = limits
                self.g._settings_cache.clear()
                self.ollama_setup(used=99, age=5000)
                self.snapshot(claude=99, age=5000)
                self.ollama_setup(used=99, age=5000)
                option = 'deep' if 'Claude' in limits else 'kimi'
                self.expire_reservation()
                self.assertIn('being refreshed', self.call(option)['message'])
                self.snapshot(claude=99)
                self.ollama_setup(used=99)
                self.expire_reservation()
                self.assertIsNone(self.call(option))  # fresh reading, no threshold: allowed

    def test_default_backend_uses_parent_provider(self):
        self.ollama_setup(used=60)
        self.config = {'model': {'provider': 'ollama-cloud', 'default': 'kimi-k3'}, 'delegation': {}}
        self.values['limits'] = {'Ollama': {'delegate': 50}}
        self.hooks['post_api_request'](session_id='p', platform='cli', provider='ollama-cloud', model='kimi-k3',
                                       usage={})
        self.hooks['pre_llm_call'](session_id='p', platform='cli', model='kimi-k3')
        self.assertEqual(self.call(None, session_id='p')['message'], 'quota-guard: Ollama at 60% -- delegation refused.')

    def test_one_worker_setting_can_disable_reservation_and_multitask_check(self):
        self.values['one_claude_worker'] = False
        self.insert_workers([('subagent', 'claude-test', 'anthropic', None, time.time())])
        self.assertIsNone(self.call())
        self.assertIsNone(self.hooks['pre_tool_call'](tool_name='delegate_task', args={
            'tasks': [{'option': 'deep'}, {'option': 'deep'}]}))

    def test_require_option_false_uses_model_map_default_or_parent(self):
        self.values['require_option'] = False
        self.config['delegation']['backends']['model_map']['default'] = 'code'
        self.snapshot(codex=70)
        self.assertEqual(self.call(None)['action'], 'block')
        self.config['delegation']['backends']['model_map'].pop('default')
        self.config['model'] = {'provider': 'anthropic'}
        self.hooks['pre_llm_call'](session_id='parent', model='claude-test', platform='cli')
        self.snapshot(claude=70)
        self.assertEqual(self.call(None, session_id='parent')['action'], 'block')
        self.assertIn('unknown option', self.call('removed')['message'])

    def test_failed_config_read_marker_refuses_fallback(self):
        class Failed(dict):
            read_error = OSError('unreadable')
        self.config = Failed(self.config)
        self.assertIn('admission check failed', self.call()['message'])

    def test_session_boundaries(self):
        hook, tool = self.hooks['pre_llm_call'], self.hooks['pre_tool_call']
        self.snapshot(claude=85, codex=70)
        for platform in ('desktop', 'telegram', 'discord', 'cli', 'slack', 'custom-ui'):
            self.assertIn('context', hook(session_id=platform, platform=platform, model='claude-test'))
            self.assertIsNone(hook(session_id=platform, platform=platform, model='claude-test'))
            self.assertIsNone(tool(tool_name='terminal', session_id=platform))
        for platform in ('oneshot', 'cron', 'scheduler'):
            self.assertIsNone(hook(session_id=platform, platform=platform, model='claude-test'))
            self.assertIsNone(tool(tool_name='delegate_task', args={'goal': 'review'}, session_id=platform))
        for model, kind, used in [('claude-test', 'Claude', 85), ('gpt-6.1-sol', 'Codex', 70)]:
            self.assertIsNone(hook(session_id='child', platform='subagent', model=model))
            result = tool(tool_name='read_file', session_id='child')
            self.assertEqual(result['message'], f'quota-guard: {kind} at {used}% -- '
                             'write your checkpoint/progress into your final answer now and stop.')
        self.snapshot(claude=84, codex=69)
        self.assertIsNone(tool(tool_name='read_file', session_id='child'))

    def test_stop_settings_and_freshness(self):
        self.values['limits'] = {'Claude': {'stop': 40}, 'Codex': {'stop': 45}}
        hook, tool = self.hooks['pre_llm_call'], self.hooks['pre_tool_call']
        self.snapshot(claude=40, codex=45)
        for model in ('claude-test', 'gpt-6.1-sol'):
            hook(session_id='child', platform='subagent', model=model)
            self.assertEqual(tool(tool_name='read_file', session_id='child')['action'], 'block')
            self.snapshot(claude=40, codex=45, age=1201)
            self.assertIsNone(tool(tool_name='read_file', session_id='child'))
            self.snapshot(claude=40, codex=45)

    def test_pre_llm_background_refresh(self):
        with patch.object(self.g.quota_status, 'get_snapshot', wraps=self.g.quota_status.get_snapshot) as snap:
            self.hooks['pre_llm_call'](session_id='s', platform='custom-ui', model='qwen')
        self.assertTrue(self.refresh.called is False)  # current checked cache needs no actual refresh
        self.assertEqual(snap.call_args.kwargs['mode'], 'background')
        self.assertEqual(snap.call_args.kwargs['max_age'], 600)
        snap.reset_mock()
        with patch.object(self.g.quota_status, 'get_snapshot') as snap:
            for platform in ('oneshot', 'cron', 'scheduler'):
                self.hooks['pre_llm_call'](session_id=platform, platform=platform, model='claude-test')
            snap.assert_not_called()

    def test_broken_snapshot_does_not_freeze_running_worker(self):
        self.hooks['pre_llm_call'](session_id='kid', platform='subagent', model='claude-test')
        self.cache.write_text('broken')
        self.assertIsNone(self.hooks['pre_tool_call'](tool_name='read_file', session_id='kid'))
        with patch.object(self.g.quota_status, 'get_snapshot', side_effect=OSError('private')):
            self.assertIsNone(self.hooks['pre_tool_call'](tool_name='read_file', session_id='kid'))
        self.assertIn('ERROR subagent quota stop', (self.out / 'guard.log').read_text())

    def test_non_delegate_timing_no_sqlite(self):
        self.hooks['pre_llm_call'](session_id='child', platform='subagent', model='claude-test')
        with patch.object(self.g.sqlite3, 'connect', side_effect=AssertionError('sqlite forbidden')) as connect:
            start = time.perf_counter()
            for _ in range(2000):
                self.assertIsNone(self.hooks['pre_tool_call'](tool_name='read_file', session_id='child'))
            elapsed = (time.perf_counter() - start) * 1000 / 2000
        connect.assert_not_called()
        print(f'TIMING non-delegate mean: {elapsed:.4f} ms (<5 ms required)')
        self.assertLess(elapsed, 5)

    def test_paths_and_session_state_follow_active_home(self):
        self.hooks['pre_llm_call'](session_id='same', platform='cron', model='claude-test')
        other = self.home / 'other-profile'
        other.mkdir()
        with patch.object(self.g.quota_status, 'hermes_home', return_value=other):
            result = self.call(session_id='same')
            self.assertIn('refreshed', result['message'])  # Must not inherit the first profile's exemption.
            self.hooks['post_api_request'](platform='cli', usage={'input_tokens': 1})
            self.assertTrue((other / 'data' / 'quota-guard' / 'ledger.jsonl').exists())
        self.assertFalse((self.out / 'ledger.jsonl').exists())

    def test_missing_db_refuses_without_creating_database(self):
        (self.home / 'state.db').unlink()
        self.assertIn('admission check failed', self.call()['message'])
        self.assertFalse((self.home / 'state.db').exists())

    def test_overflowing_minute_settings_fall_back(self):
        self.values.update(refresh_minutes=1e308, max_age_minutes=1e308)
        opts = self.g.settings()
        self.assertEqual(opts['max_age_minutes'], 20)
        self.assertEqual(opts['refresh_minutes'], 10)

    def test_known_high_reading_stops_worker_despite_another_missing_provider(self):
        self.values['providers'] = ['anthropic', 'claude-subscription-directsdk-experimental']
        self.snapshot(claude=90)
        self.hooks['pre_llm_call'](session_id='kid', platform='subagent', model='claude-test')
        self.assertIn('stop', self.hooks['pre_tool_call'](tool_name='read_file', session_id='kid')['message'])
        self.assertIn('context', self.hooks['pre_llm_call'](session_id='s', platform='cli', model='claude-test'))

    def test_settings_age_refresh_and_cache(self):
        self.values.update(max_age_minutes=1, refresh_minutes=2)
        self.snapshot(age=61)
        self.assertIn('refreshed', self.call()['message'])
        with patch.object(self.g.quota_status, 'get_snapshot', wraps=self.g.quota_status.get_snapshot) as snap:
            self.hooks['pre_llm_call'](session_id='s', platform='cli', model='qwen')
            self.assertEqual(snap.call_args.kwargs['max_age'], 120)
        with patch.object(self.g, '_get_config', wraps=self.g._get_config) as getter:
            self.g.settings()
            getter.assert_not_called()
            self.g._settings_cache.clear()
            self.g.settings()
            self.assertEqual(getter.call_count, len(self.g.DEFAULTS))

    def test_metadata_and_readme_cover_all_settings(self):
        import hermes_yaml as yaml
        manifest = yaml.safe_load((ROOT / 'quota-guard' / 'plugin.yaml').read_text())
        self.assertEqual(manifest['version'], '1.1.0')
        schema = manifest['config_schema']
        self.assertEqual(set(schema), set(self.g.DEFAULTS))
        for key, default in self.g.DEFAULTS.items():
            if key != 'limits':
                self.assertEqual(schema[key]['default'], default, key)
        # the documented default must be exactly what the code applies when nothing is set
        self.assertEqual(self.g.parse_limits(schema['limits']['default']), self.g.parse_limits(None))
        readme = (ROOT / 'quota-guard' / 'README.md').read_text()
        for key in self.g.DEFAULTS:
            self.assertIn(f'`{key}`', readme)
        self.assertIn('hermes config set plugins.entries.quota-guard.settings.limits.', readme)

    def test_ledger_and_rotation(self):
        payload = dict(session_id='s', platform='subagent', provider='openai-codex', model='gpt-test',
                       usage={'input_tokens': 1, 'output_tokens': 2, 'cache_read_tokens': 3, 'cache_write_tokens': 4})
        hook = self.hooks['post_api_request']
        self.assertIsNone(hook(**payload))
        ledger = self.out / 'ledger.jsonl'
        row = json.loads(ledger.read_text())
        self.assertEqual(set(row), {'ts', 'session_id', 'platform', 'provider', 'model', 'input', 'output',
                                    'cache_read', 'cache_write'})
        self.assertEqual([row[k] for k in ('input', 'output', 'cache_read', 'cache_write')], [1, 2, 3, 4])
        self.g.ROTATE_BYTES = 1
        hook(**payload)
        self.assertTrue((self.out / 'ledger.jsonl.1').exists())
        self.assertEqual(len(ledger.read_text().splitlines()), 1)
        hook(**payload)  # Replacing an existing rotated file must work too.
        self.assertEqual(len((self.out / 'ledger.jsonl.1').read_text().splitlines()), 1)

    def test_ledger_exemptions_and_disabled(self):
        hook = self.hooks['post_api_request']
        for platform in ('oneshot', 'cron', 'scheduler', 'CRON'):
            hook(platform=platform, usage={'input_tokens': 1})
        self.assertFalse((self.out / 'ledger.jsonl').exists())
        self.values['ledger'] = False
        hook(platform='cli', usage={'input_tokens': 1})
        self.assertFalse((self.out / 'ledger.jsonl').exists())

    def test_ledger_finite_numbers_only(self):
        self.hooks['post_api_request'](platform='cli', usage={'input_tokens': float('nan'),
            'output_tokens': float('inf'), 'cache_read_tokens': True, 'cache_write_tokens': 'private text'})
        row = json.loads((self.out / 'ledger.jsonl').read_text())
        self.assertEqual([row[k] for k in ('input', 'output', 'cache_read', 'cache_write')], [None] * 4)

    def test_actual_background_refresh_does_not_block_hook(self):
        import threading
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        def slow_refresh(*args, **kwargs):
            started.set()
            release.wait(5)
            finished.set()
        self.cache.unlink()
        self.refresh.side_effect = self.real_refresh_background
        with patch.object(self.g.quota_status, '_refresh', side_effect=slow_refresh):
            start = time.perf_counter()
            self.hooks['pre_llm_call'](session_id='s', platform='cli', model='qwen')
            elapsed = time.perf_counter() - start
            try:
                self.assertTrue(started.wait(1))
                self.assertFalse(finished.is_set())
                self.assertLess(elapsed, 0.5)
            finally:
                release.set()
                self.assertTrue(finished.wait(2))

    def test_no_top_level_fcntl_import(self):
        import ast
        for path in (ROOT / 'quota-guard').glob('*.py'):
            tree = ast.parse(path.read_text())
            for node in tree.body:
                if isinstance(node, ast.Import):
                    self.assertNotIn('fcntl', [a.name for a in node.names])
                elif isinstance(node, ast.ImportFrom):
                    self.assertNotEqual(node.module, 'fcntl')

    def test_codex_limit(self):
        self.assertEqual(set(self.hooks), {'pre_llm_call', 'pre_tool_call', 'post_api_request'})
        self.assertIsNone(self.call('code'))
        for used in (70, 75):
            self.snapshot(codex=used)
            self.assertEqual(self.call('code')['action'], 'block')


class LoaderTests(unittest.TestCase):
    def test_real_hermes_loader_and_context_settings(self):
        import shutil
        import subprocess
        import hermes_cli.config
        source = Path(hermes_cli.config.__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            shutil.copytree(ROOT / 'quota-guard', home / 'plugins' / 'quota-guard',
                            ignore=shutil.ignore_patterns('__pycache__'))
            (home / 'bundled').mkdir()
            (home / 'config.yaml').write_text(
                'plugins:\n  enabled: [quota-guard]\n  entries:\n    quota-guard:\n'
                '      settings:\n        limits:\n          Claude: {delegate: 42}\n          Ollama: {stop: 88}\n'
                '        ledger: false\n'
                'model:\n  provider: custom:local\n  model: qwen\n')
            script = '''
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import hermes_bootstrap
from hermes_cli.plugins import PluginManager
home = Path(sys.argv[2])
manager = PluginManager(owner_home=home)
manager.discover_and_load()
loaded = next(p for p in manager.ran() if p.manifest.name == 'quota-guard')
assert loaded.enabled and not loaded.error, loaded.error
module = loaded.module
assert module.__name__.startswith('hermes_plugins.')
assert module.quota_status.__name__.startswith(module.__name__ + '.')
assert module.quota_status.hermes_home().resolve() == home.resolve()
limits = module.settings()['limits']
assert limits['Claude'] == {'delegate': 42.0, 'stop': 85.0, 'strict': True}, limits
assert limits['Ollama'] == {'delegate': None, 'stop': 88.0, 'strict': False}, limits
assert limits['Codex']['delegate'] == 70.0, limits
assert module.settings()['ledger'] is False
for hook in ('pre_tool_call', 'pre_llm_call', 'post_api_request'):
    assert manager.has_hook(hook), hook
manager.invoke_hook('pre_llm_call', session_id='parent', platform='cli', model='qwen')
assert manager.invoke_hook('pre_tool_call', tool_name='delegate_task', args={'goal': 'test'}, session_id='parent') == []
manager.invoke_hook('post_api_request', platform='cli', usage={'input_tokens': 1})
assert not (home / 'data' / 'quota-guard' / 'ledger.jsonl').exists()
(home / 'config.yaml').write_text('delegation: [')
failures = manager.invoke_hook('pre_tool_call', tool_name='delegate_task', args={'goal': 'test'}, session_id='parent')
assert failures and 'admission check failed' in failures[0]['message'], failures
print(json.dumps({'loaded': loaded.manifest.name, 'hooks': 3, 'relative_import': True, 'threshold': 42,
                  'bad_config_refused': True}))
manager.unload()
'''
            env = os.environ.copy()
            env.update(HERMES_HOME=str(home), HERMES_BUNDLED_PLUGINS=str(home / 'bundled'),
                       PYTHONDONTWRITEBYTECODE='1')
            env.pop('HERMES_SAFE_MODE', None)
            result = subprocess.run([sys.executable, '-B', '-c', script, str(source), str(home)],
                                    capture_output=True, text=True, env=env, cwd=home, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('"relative_import": true', result.stdout)
            print('REAL LOADER ' + result.stdout.strip())


if __name__ == '__main__':
    unittest.main(verbosity=2)
