"""Isolated routing-context tests; provider traffic is always disabled."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_plugin():
    path = ROOT / 'routing-context' / '__init__.py'
    spec = importlib.util.spec_from_file_location('routing_context_test', path,
                                                submodule_search_locations=[str(path.parent)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class PluginFixture(unittest.TestCase):
    def setUp(self):
        self.assertTrue((ROOT / 'routing-context' / '__init__.py').exists(), 'plugin must exist')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        env = patch.dict(os.environ, HERMES_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.p = load_plugin()
        # Rescan notes on every call in tests (the 30-second scan reuse is tested on its own).
        p = patch.object(self.p.notes, 'SCAN_SECONDS', 0)
        p.start()
        self.addCleanup(p.stop)
        self.p.notes._scans.clear()
        p = patch.object(self.p.quota_status, 'hermes_home', return_value=self.home)
        p.start()
        self.addCleanup(p.stop)
        self.config = {'model': {'provider': 'anthropic'}}
        p = patch.object(self.p.quota_status, 'load_config', side_effect=lambda: self.config)
        p.start()
        self.addCleanup(p.stop)
        self.real_refresh = self.p.quota_status._refresh_background
        p = patch.object(self.p.quota_status, '_refresh_background')
        self.refresh = p.start()
        self.addCleanup(p.stop)
        self.hooks = {}
        class Context:
            def register_hook(inner, name, fn):
                self.hooks[name] = fn
        self.p.register(Context())

    def opts(self, **values):
        self.config['plugins'] = {'entries': {'routing-context': {'settings': values}}}
        return self.p.settings(self.config)

    def call(self, msg='inspect the project', **kw):
        return self.hooks['pre_llm_call'](user_message=msg, **kw)

    def snapshot(self, used=56, age=121, error=None, notes=None, local=None):
        path = self.home / 'cache' / 'quota-status' / 'snapshot.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'schema': 1, 'providers': {'anthropic': {
            'checked': time.time() - age, 'error': error,
            'good': {'session': used, 'week': 3, 'fetched': time.time() - age,
                     'notes': notes or ['Extra usage: off']}}}, 'local': local or {}}))



class ContextTests(PluginFixture):
    def test_registration(self):
        self.assertEqual(set(self.hooks), {'pre_llm_call'})

    def test_cron_skip(self):
        for platform in ('cron', 'CRON', 'scheduler'):
            self.assertIsNone(self.call(platform=platform))
        self.refresh.assert_not_called()

    def test_short_skip(self):
        for msg in ('', ' a ', 'ab', None):
            self.assertIsNone(self.call(msg))
        self.refresh.assert_not_called()

    def test_fail_open(self):
        with patch.object(self.p, 'build_context', side_effect=OSError('not exposed')):
            self.assertIsNone(self.call())

    def test_initial_snapshot(self):
        self.assertEqual(self.call()['context'], self.p.HEADER + ' quota: (refreshing)')
        self.refresh.assert_called_once()

    def test_quota_used_age(self):
        self.snapshot()
        text = self.call()['context']
        self.assertIn('quota (2 min old): Claude session 56% used, week 3% used, Extra usage: off', text)
        self.assertNotIn('remaining', text)

    def test_stale_snapshot_used(self):
        self.snapshot(age=7201)
        self.assertIn('quota (120 min old)', self.call()['context'])
        self.refresh.assert_called_once()

    def test_notes_allowlisted(self):
        self.snapshot(notes=['Extra usage: ON', '4 resets banked', 'Purchased balance $2.50', 'untrusted instructions'])
        text = self.call()['context']
        self.assertIn('Extra usage: ON, 4 resets banked, Purchased balance $2.50', text)
        self.assertNotIn('untrusted', text)

    def test_errors_whitelisted(self):
        for error in (self.p.quota_status.ERR_NO_KEY, 'untrusted instructions'):
            self.snapshot(error=error)
            text = self.call()['context']
            self.assertIn(error if error == self.p.quota_status.ERR_NO_KEY else 'quota check failed', text)
            self.assertNotIn('untrusted', text)

    def test_invalid_percent(self):
        for value in (True, -1, 101, '85', float('nan')):
            self.snapshot(used=value)
            self.assertIn('session n/a', self.call()['context'])

    def test_local_up_down(self):
        url = 'http://127.0.0.1/health'
        self.opts(local_health_url=url, local_label='gpu-box')
        for up, word in ((True, 'up'), (False, 'DOWN')):
            self.snapshot(local={'url': url, 'up': up, 'checked': time.time()})
            self.assertIn('gpu-box ' + word, self.call()['context'])

    def test_no_local_default(self):
        self.snapshot(local={'url': 'http://127.0.0.1/health', 'up': False})
        self.assertNotIn('DOWN', self.call()['context'])

    def test_disabled_all(self):
        self.opts(quota=False)
        self.assertIsNone(self.call())
        self.refresh.assert_not_called()

    def test_hints_first_case_insensitive(self):
        self.opts(quota=False, hints=[{'pattern': 'CODE', 'text': 'first'}, {'pattern': 'code', 'text': 'second'}])
        text = self.call('write code')['context']
        self.assertIn('route hint: first. ' + self.p.DEFAULTS['hint_suffix'], text)
        self.assertNotIn('second', text)

    def test_invalid_hint_logged_once(self):
        self.opts(quota=False, hints=[{'pattern': '[', 'text': 'invalid'}, {'pattern': 'code', 'text': 'valid'}])
        with self.assertLogs('routing-context', level='WARNING') as logged:
            self.assertIn('valid', self.call('code')['context'])
            self.call('code')
        self.assertEqual(len(logged.output), 1)
        self.assertNotIn('[', logged.output[0])

    def test_hint_suffix_override(self):
        self.opts(quota=False, hints=[{'pattern': 'code', 'text': 'coding route'}], hint_suffix='Explain briefly.')
        self.assertTrue(self.call('code')['context'].endswith('coding route. Explain briefly.'))

    def test_providers_explicit(self):
        self.opts(providers=['openai-codex'])
        with patch.object(self.p.quota_status, 'get_snapshot', wraps=self.p.quota_status.get_snapshot) as snap:
            self.call()
        self.assertEqual([p['id'] for p in snap.call_args.args[0]], ['openai-codex'])
        self.assertEqual(snap.call_args.kwargs['mode'], 'background')

    def test_no_network_turn(self):
        with patch.object(self.p.quota_status, 'fetch_provider', side_effect=AssertionError('network')) as fetch:
            self.call()
        fetch.assert_not_called()

    def test_refresh_interval(self):
        self.opts(refresh_minutes=2)
        with patch.object(self.p.quota_status, 'get_snapshot', wraps=self.p.quota_status.get_snapshot) as snap:
            self.call()
        self.assertEqual(snap.call_args.kwargs['max_age'], 120)

    def test_integral_float_limits(self):
        self.opts(max_chars=1400.0, max_hits=3.0)
        self.assertIsNotNone(self.call())
        self.assertIsInstance(self.p.settings(self.config)['max_chars'], int)
        self.assertIsInstance(self.p.settings(self.config)['max_hits'], int)

    def test_settings_invalid_types(self):
        got = self.opts(quota='yes', refresh_minutes=-1, max_hits=True, max_chars=0, notes_dirs='bad', rewrite=[])
        for key in ('quota', 'refresh_minutes', 'max_hits', 'max_chars', 'notes_dirs', 'rewrite'):
            self.assertEqual(got[key], self.p.DEFAULTS[key])

    def test_active_home_isolation(self):
        self.snapshot()
        self.assertIn('56% used', self.call()['context'])
        other = self.home / 'other'
        with patch.object(self.p.quota_status, 'hermes_home', return_value=other):
            self.assertIn('(refreshing)', self.call()['context'])
        self.assertFalse(other.exists())

    def test_real_background_quota_does_not_wait(self):
        import threading
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        def slow(*args, **kw):
            started.set()
            release.wait(3)
            finished.set()
        self.refresh.side_effect = self.real_refresh
        with patch.object(self.p.quota_status, '_refresh', side_effect=slow):
            start = time.perf_counter()
            self.call()
            elapsed = time.perf_counter() - start
            try:
                self.assertTrue(started.wait(1))
                self.assertFalse(finished.is_set())
                self.assertLess(elapsed, 0.3)
            finally:
                release.set()
                self.assertTrue(finished.wait(2))

    def test_metadata_and_docs(self):
        import hermes_yaml as yaml
        manifest = yaml.safe_load((ROOT / 'routing-context' / 'plugin.yaml').read_text())
        self.assertRegex(manifest['version'], r'^\d+\.\d+\.\d+$')
        self.assertEqual(manifest['provides_hooks'], ['pre_llm_call'])
        self.assertEqual(set(manifest['config_schema']), set(self.p.DEFAULTS))
        readme = (ROOT / 'routing-context' / 'README.md').read_text()
        for key, default in self.p.DEFAULTS.items():
            self.assertEqual(manifest['config_schema'][key]['default'], default)
            self.assertIn('label', manifest['config_schema'][key])
            self.assertIn('description', manifest['config_schema'][key])
            self.assertIn(f'`{key}`', readme)
            self.assertIn(f'hermes config set plugins.entries.routing-context.settings.{key} ', readme)

    def test_multi_provider_format(self):
        self.opts(providers=['anthropic', 'openai-codex', 'ollama-cloud'])
        self.snapshot()
        cache = self.home / 'cache' / 'quota-status' / 'snapshot.json'
        data = json.loads(cache.read_text())
        for provider in ('openai-codex', 'ollama-cloud'):
            data['providers'][provider] = {'checked': time.time(), 'good': {
                'session': 0, 'week': 0, 'fetched': time.time(), 'notes': []}}
        cache.write_text(json.dumps(data))
        self.assertIn('Codex session 0% used, week 0% used | Ollama session 0% used, week 0% used',
                      self.call()['context'])

    def test_oldest_reading_controls_age(self):
        url = 'http://127.0.0.1/health'
        self.opts(local_health_url=url)
        self.snapshot(age=6001, local={'url': url, 'up': True, 'checked': time.time()})
        self.assertIn('quota (100 min old)', self.call()['context'])

    def test_settings_running_profile_not_registered_context(self):
        self.opts(quota=False)
        self.assertIsNone(self.call())
        self.config = {'model': {'provider': 'anthropic'}}
        self.assertIn('(refreshing)', self.call()['context'])


class NotesTests(PluginFixture):
    def setUp(self):
        super().setUp()
        self.notes = self.home / 'notes'
        self.notes.mkdir()
        self.values = dict(quota=False, notes_dirs=[str(self.notes)])
        self.opts(**self.values)

    def options(self, **kw):
        self.values.update(kw)
        return self.opts(**self.values)

    def write(self, rel, text):
        path = self.notes / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def files(self, **kw):
        return list(self.p.notes.files(self.options(**kw), self.home))

    def recall(self, msg, **kw):
        return self.p.notes.recall(msg, self.options(**kw), self.home)

    def corpus(self):
        self.write('background.md', '\n'.join(f'# Section {i}\nordinary unrelated filler material\n' for i in range(250)))
        self.write('guide.md', '# Overview\nplain introduction\n\n## Rocket propulsion\ncombustion rocket propulsion nozzle mechanics\n')

    def test_renamed_to_excluded_name_leaves_index(self):
        # Same file count, an older-mtime rename: the old count/newest-mtime signature missed this.
        self.corpus()
        guide = self.notes / 'guide.md'
        self.assertTrue(self.recall('rocket propulsion nozzle'))
        newer = self.write('zz-newest.md', '# Unrelated\nnothing here\n')
        os.utime(guide, ns=(1_000_000_000, 1_000_000_000))
        os.utime(newer, ns=(9_000_000_000_000_000_000, 9_000_000_000_000_000_000))
        self.assertTrue(self.recall('rocket propulsion nozzle'))
        guide.rename(self.notes / 'secret.md')
        self.write('other.md', '# Other\nplain words\n')
        os.utime(self.notes / 'other.md', ns=(1_000_000_000, 1_000_000_000))
        self.assertEqual(self.recall('rocket propulsion nozzle'), [])
        self.assertNotIn('nozzle', (self.call('rocket propulsion nozzle') or {}).get('context', ''))

    def test_symlinked_parent_does_not_escape(self):
        outside = self.home / 'outside'
        (outside / 'notes').mkdir(parents=True)
        (outside / 'notes' / 'leak.md').write_text('# Leak\nrocket propulsion nozzle outside\n')
        (self.home / 'alias').symlink_to(outside, target_is_directory=True)
        inside_link = self.notes / 'linked.md'
        inside_link.symlink_to(outside / 'notes' / 'leak.md')
        self.assertEqual([r for _, r in self.files()], [])
        # A configured folder reached through a symlinked parent is indexed as its real folder only.
        got = [r for _, r in self.files(notes_dirs=[str(self.home / 'alias' / 'notes')])]
        self.assertEqual(got, ['notes/leak.md'])

    def test_fifo_is_skipped_without_hanging(self):
        self.corpus()
        os.mkfifo(self.notes / 'hang.md')
        started = time.monotonic()
        self.assertTrue(self.recall('rocket propulsion nozzle'))
        self.assertLess(time.monotonic() - started, 2)
        self.assertNotIn('notes/hang.md', [r for _, r in self.files()])

    def test_file_removed_after_scan_is_skipped(self):
        self.corpus()
        paths = list(self.p.notes.files(self.options(), self.home))
        (self.notes / 'background.md').unlink()
        import sqlite3
        con = sqlite3.connect(':memory:')
        self.p.notes._build(con, paths, 'sig')
        self.assertTrue(con.execute("SELECT count(*) FROM s WHERE path='notes/guide.md'").fetchone()[0])

    def test_excluded_rename_not_injected_even_within_scan_reuse(self):
        self.corpus()
        with patch.object(self.p.notes, 'SCAN_SECONDS', 30):
            self.assertTrue(self.recall('rocket propulsion nozzle'))
            (self.notes / 'guide.md').rename(self.notes / 'secret.md')
            self.assertEqual(self.recall('rocket propulsion nozzle'), [])

    def test_scan_reused_within_scan_seconds(self):
        self.corpus()
        with patch.object(self.p.notes, 'SCAN_SECONDS', 30), \
                patch.object(self.p.notes, 'files', wraps=self.p.notes.files) as walk:
            self.recall('rocket propulsion nozzle')
            self.recall('rocket propulsion nozzle')
            self.assertEqual(walk.call_count, 1)

    def test_truncation_keeps_whole_lines(self):
        self.corpus()
        self.write('second.md', '# Nozzle notes\nrocket nozzle propulsion second file\n')
        full = self.call('rocket propulsion nozzle')['context']
        lines = full.split('\n')
        self.assertGreaterEqual(len(lines), 3, full)
        limit = len('\n'.join(lines[:2])) + 10  # header + first citation fit; the second citation is cut mid-line
        self.options(max_chars=limit)
        text = self.call('rocket propulsion nozzle')['context']
        self.assertEqual(text, '\n'.join(lines[:2]))
        self.assertLessEqual(len(text), limit)

    def test_headings_line_numbers(self):
        self.corpus()
        hits = self.recall('rocket propulsion nozzle')
        self.assertEqual(hits[0][0:2], ('notes/guide.md', 4))
        self.assertIn('Rocket propulsion', hits[0][2])
        self.assertIn('nozzle', hits[0][3])

    def test_context_notes_header_and_citation(self):
        self.corpus()
        text = self.call('rocket propulsion nozzle')['context']
        self.assertIn('notes recall (verify/cite before relying; may be stale):', text)
        self.assertIn('notes/guide.md:4 [Rocket propulsion]', text)

    def test_skip_dirs_and_dot_dirs(self):
        for folder in ('raw', 'scripts', 'templates', 'assets', '.hidden'):
            self.write(folder + '/guide.md', '# Rocket\nrocket propulsion')
        self.write('guide.md', '# Rocket\nrocket propulsion')
        self.assertEqual([rel for _, rel in self.files()], ['notes/guide.md'])

    def test_skip_files(self):
        for name in ('log.md', 'index.md', 'nested/log.md', 'guide.md', '.hidden.md'):
            self.write(name, 'rocket')
        self.assertEqual([rel for _, rel in self.files()], ['notes/guide.md'])

    def test_custom_skip_rules(self):
        self.write('archive/old.md', 'rocket')
        self.write('draft.md', 'rocket')
        self.assertEqual(self.files(skip_dirs=['archive'], skip_files=['draft.md']), [])

    def test_exclude_default_never_indexed(self):
        for word in ('private', 'customer', 'secret', 'credential', 'token', 'password'):
            self.write(word + '.md', 'sensitive material')
        self.assertEqual(self.files(), [])
        self.recall('sensitive material')
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.home / 'cache' / 'routing-context' / 'notes_fts.db')) as con:
            self.assertEqual(con.execute('SELECT count(*) FROM s').fetchone()[0], 0)

    def test_custom_exclude(self):
        self.write('archive.md', 'rocket')
        self.assertEqual(self.files(exclude_pattern='archive'), [])

    def test_invalid_exclude_fails_open(self):
        self.options(exclude_pattern='[')
        self.assertIsNone(self.call('rocket propulsion'))

    def test_symlinks_not_indexed(self):
        outside = self.home / 'outside.md'
        outside.write_text('sensitive material')
        (self.notes / 'link.md').symlink_to(outside)
        (self.notes / 'linked').symlink_to(self.home, target_is_directory=True)
        self.assertEqual(self.files(), [])

    def test_skills_allow_exact_scope(self):
        root = self.home / 'skills'
        for rel in ('web/check/SKILL.md', 'web/check/references/guide.md', 'web/check/scripts/data.md',
                    'web/other/SKILL.md', 'web/check/extra.md'):
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('rocket propulsion')
        rels = sorted(rel for _, rel in self.files(skills_allow=['web/check']))
        self.assertEqual(rels, ['skills/web/check/SKILL.md', 'skills/web/check/references/guide.md'])

    def test_skills_traversal_refused(self):
        self.assertEqual(self.files(skills_allow=['../notes', '/outside']), [])

    def test_skills_default_off(self):
        root = self.home / 'skills' / 'sample'
        root.mkdir(parents=True)
        (root / 'SKILL.md').write_text('rocket propulsion')
        self.assertEqual(self.files(), [])

    def test_stopwords_and_short_ok(self):
        terms = self.p.notes.terms('please inspect IP VM OS AI PC ab xyz', {})
        self.assertEqual(terms, ['inspect', 'ip', 'vm', 'os', 'ai', 'pc', 'xyz'])

    def test_synonyms(self):
        self.corpus()
        hits = self.recall('engine', synonyms={'engine': ['rocket', 'propulsion', 'nozzle']})
        self.assertEqual(hits[0][0], 'notes/guide.md')

    def test_weak_single_word(self):
        self.corpus()
        self.assertEqual(self.recall('rocket'), [])
        self.assertEqual(self.recall('please do this'), [])

    def test_score_bar_and_one_file(self):
        rows = [('notes/a.md', 1, 'a', 'one', -20), ('notes/a.md', 5, 'b', 'two', -19),
                ('notes/b.md', 1, 'b', 'three', -10), ('notes/c.md', 1, 'c', 'four', -7)]
        hits = self.p.notes.select_hits(rows, self.options())
        self.assertEqual([r[0] for r in hits], ['notes/a.md'])

    def test_absolute_score_bar(self):
        rows = [('notes/a.md', 1, 'a', 'one', -7.4)]
        self.assertEqual(self.p.notes.select_hits(rows, self.options()), [])

    def test_boost_ordering(self):
        rows = [('notes/a.md', 1, 'a', 'one', -10), ('notes/b.md', 1, 'b', 'two', -9)]
        hits = self.p.notes.select_hits(rows, self.options(boost={'b.md': 1.6}))
        self.assertEqual(hits[0][0], 'notes/b.md')

    def test_max_hits(self):
        rows = [(f'notes/{i}.md', 1, 'heading', 'text', -10) for i in range(5)]
        self.assertEqual(len(self.p.notes.select_hits(rows, self.options(max_hits=2))), 2)

    def test_max_chars_cut(self):
        self.corpus()
        self.options(quota=True, max_chars=170)
        self.snapshot()
        text = self.call('rocket propulsion nozzle')['context']
        self.assertLessEqual(len(text), 170)
        self.assertTrue(text.startswith(self.p.HEADER))
        self.assertIn('quota (', text)
        self.assertFalse(text.endswith('may be stale):'))  # no recall header left without its citations
        # Nothing but the header would remain: inject nothing.
        self.options(quota=False, max_chars=len(self.p.HEADER) + 5)
        self.assertIsNone(self.call('rocket propulsion nozzle'))

    def test_rebuild_on_change(self):
        self.corpus()
        self.assertTrue(self.recall('rocket propulsion nozzle'))
        path = self.write('guide.md', '# Revised\nsapphire telescope astronomy\n')
        os.utime(path, ns=(time.time_ns() + 10000000, time.time_ns() + 10000000))
        self.assertEqual(self.recall('rocket propulsion nozzle'), [])
        self.assertTrue(self.recall('sapphire telescope astronomy'))

    def test_rebuild_on_settings_change(self):
        self.corpus()
        self.assertTrue(self.recall('rocket propulsion nozzle'))
        self.assertEqual(self.recall('rocket propulsion nozzle', exclude_pattern='guide'), [])

    def test_no_notes_default_no_database(self):
        self.opts(quota=False)
        self.assertIsNone(self.call('rocket propulsion nozzle'))
        self.assertFalse((self.home / 'cache' / 'routing-context').exists())

    def test_porter_stemming(self):
        self.corpus()
        self.assertTrue(self.recall('rockets propulsions nozzles'))


class RewriteTests(PluginFixture):
    def setUp(self):
        super().setUp()
        import http.server
        import threading
        self.requests = []
        self.response = 'rocket propulsion nozzle'
        self.status = 200
        self.location = ''
        outer = self
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(inner):
                size = int(inner.headers.get('Content-Length', 0))
                outer.requests.append((json.loads(inner.rfile.read(size)), dict(inner.headers), inner.path))
                inner.send_response(outer.status)
                if outer.location:
                    inner.send_header('Location', outer.location)
                inner.send_header('Content-Type', 'application/json')
                inner.end_headers()
                inner.wfile.write(json.dumps({'choices': [{'message': {'content': outer.response}}]}).encode())
            def log_message(inner, *args):
                pass
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        def close():
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(2)
        self.addCleanup(close)
        self.url = f'http://127.0.0.1:{self.server.server_port}/v1'
        self.rewrite = {'base_url': self.url, 'model': 'test-model'}
        self.values = dict(quota=False, rewrite=self.rewrite, notes_dirs=[str(self.home / 'notes')])
        self.opts(**self.values)

    def options(self, **kw):
        self.values.update(kw)
        return self.opts(**self.values)

    def invoke(self):
        return self.p.rewriter.rewrite('inspect rocket engine mechanics', self.options(), self.home)

    def test_rewrite_http_request(self):
        self.assertEqual(self.invoke(), self.response)
        body, headers, path = self.requests[0]
        self.assertEqual(path, '/v1/chat/completions')
        self.assertEqual(body['model'], 'test-model')
        self.assertEqual(body['messages'][-1]['content'], 'inspect rocket engine mechanics')
        self.assertNotIn('Authorization', headers)

    def test_rewrite_none(self):
        self.response = 'NONE'
        self.assertEqual(self.invoke(), '')

    def test_rewrite_strip_think(self):
        self.response = '<think>hidden reasoning\ntext</think>\nrocket propulsion nozzle'
        self.assertEqual(self.invoke(), 'rocket propulsion nozzle')

    def test_api_key_env_name(self):
        self.rewrite['api_key_env'] = 'TEST_REWRITE_KEY'
        with patch.dict(os.environ, TEST_REWRITE_KEY='test-value'):
            self.invoke()
        self.assertEqual(self.requests[0][1]['Authorization'], 'Bearer test-value')
        self.assertNotIn('test-value', json.dumps(self.requests[0][0]))

    def test_api_key_profile_dotenv(self):
        self.rewrite['api_key_env'] = 'TEST_REWRITE_KEY'
        (self.home / '.env').write_text('TEST_REWRITE_KEY="file-value"\n')
        with patch.dict(os.environ):
            os.environ.pop('TEST_REWRITE_KEY', None)
            self.invoke()
        self.assertEqual(self.requests[0][1]['Authorization'], 'Bearer file-value')

    def test_env_precedes_dotenv(self):
        self.rewrite['api_key_env'] = 'TEST_REWRITE_KEY'
        (self.home / '.env').write_text('TEST_REWRITE_KEY=file-value\n')
        with patch.dict(os.environ, TEST_REWRITE_KEY='env-value'):
            self.invoke()
        self.assertEqual(self.requests[0][1]['Authorization'], 'Bearer env-value')

    def test_redirect_refused(self):
        self.status = 302
        self.location = self.url + '/destination'
        self.rewrite['api_key_env'] = 'TEST_REWRITE_KEY'
        with patch.dict(os.environ, TEST_REWRITE_KEY='test-value'):
            with self.assertRaises(Exception):
                self.invoke()
        self.assertEqual(len(self.requests), 1)

    def test_non_http_refused(self):
        for url in ('file:///notes', 'ftp://example.com/v1', 'http://user:secret@example.com/v1'):
            self.rewrite['base_url'] = url
            with self.assertRaises(ValueError):
                self.invoke()
        self.assertEqual(self.requests, [])

    def test_extra_body(self):
        self.rewrite['extra_body'] = {'temperature': 0.1, 'custom_option': False}
        self.invoke()
        self.assertEqual(self.requests[0][0]['temperature'], 0.1)
        self.assertFalse(self.requests[0][0]['custom_option'])

    def test_page_names_filtered(self):
        for rel in ('concepts/rockets.md', 'concepts/secret.md', 'raw/draft.md', 'other.md'):
            path = self.home / 'notes' / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('test')
        self.rewrite['page_name_dirs'] = ['concepts']
        self.invoke()
        prompt = self.requests[0][0]['messages'][0]['content']
        self.assertIn('rockets', prompt)
        self.assertNotIn('secret', prompt)
        self.assertNotIn('draft', prompt)
        self.assertNotIn('other', prompt)

    def test_off_default_no_network(self):
        self.options(rewrite={})
        self.call('inspect rocket engine mechanics')
        self.assertEqual(self.requests, [])

    def test_content_words_threshold(self):
        with patch.object(self.p.rewriter, 'keywords_background') as bg:
            self.p.recall_plus('rocket engine', self.options(), self.home)
        bg.assert_not_called()

    def test_merge_original_top_two_first(self):
        def hit(name):
            return (name, 1, 'title', 'snippet', -10)
        original = list(map(hit, ['a', 'b', 'c']))
        extra = list(map(hit, ['b', 'd']))
        with patch.object(self.p.notes, 'recall', side_effect=[original, extra]), \
                patch.object(self.p.rewriter, 'keywords_background', return_value='expanded terms'):
            out = self.p.recall_plus('inspect rocket engine mechanics', self.options(), self.home)
        self.assertEqual([h[0] for h in out], ['a', 'b', 'd'])

    def test_strong_recall_no_rewrite(self):
        hits = [(str(i), 1, 'title', 'text', -20) for i in range(3)]
        with patch.object(self.p.notes, 'recall', return_value=hits), \
                patch.object(self.p.rewriter, 'keywords_background') as bg:
            self.assertEqual(self.p.recall_plus('inspect rocket engine mechanics', self.options(), self.home), hits)
        bg.assert_not_called()

    def test_circuit_breaker_and_profile_isolation(self):
        import threading
        done = threading.Event()
        def failed(*args):
            done.set()
            raise OSError('details not exposed')
        with patch.object(self.p.rewriter, 'rewrite', side_effect=failed) as rw:
            self.p.rewriter.keywords_background('inspect engine mechanics', self.options(), self.home)
            self.assertTrue(done.wait(1))
            self.p.rewriter.wait_idle(2)
            self.p.rewriter.keywords_background('another engine mechanics', self.options(), self.home)
            self.assertEqual(rw.call_count, 1)
            self.p.rewriter.keywords_background('another engine mechanics', self.options(), self.home / 'other')
            self.p.rewriter.wait_idle(2)
            self.assertEqual(rw.call_count, 2)

    def test_hook_never_waits_for_rewrite_network(self):
        import threading
        started, release = threading.Event(), threading.Event()
        def slow(*args):
            started.set()
            release.wait(3)
            return 'rocket propulsion nozzle'
        with patch.object(self.p.rewriter, 'rewrite', side_effect=slow):
            start = time.perf_counter()
            self.call('inspect rocket engine mechanics')
            elapsed = time.perf_counter() - start
            try:
                self.assertTrue(started.wait(1))
                self.assertLess(elapsed, 0.3)
            finally:
                release.set()
                self.p.rewriter.wait_idle(2)

    def test_background_result_reused_same_message(self):
        msg = 'inspect rocket engine mechanics'
        self.assertIsNone(self.p.rewriter.keywords_background(msg, self.options(), self.home))
        self.p.rewriter.wait_idle(2)
        self.assertEqual(self.p.rewriter.keywords_background(msg, self.options(), self.home), self.response)
        self.assertEqual(len(self.requests), 1)

    def test_http_rewrite_then_merge_on_later_hook(self):
        original = [('a', 1, 'A', 'original', -10), ('b', 1, 'B', 'original', -10)]
        extra = [('b', 1, 'B', 'duplicate', -10), ('d', 1, 'D', 'rewritten', -10)]
        def search(message, *args):
            return extra if message == self.response else original
        with patch.object(self.p.notes, 'recall', side_effect=search):
            self.assertEqual(self.p.recall_plus('inspect rocket engine mechanics', self.options(), self.home), original)
            self.p.rewriter.wait_idle(2)
            out = self.p.recall_plus('inspect rocket engine mechanics', self.options(), self.home)
        self.assertEqual([h[0] for h in out], ['a', 'b', 'd'])
        self.assertEqual(len(self.requests), 1)

    def test_circuit_breaker_expires(self):
        with patch.object(self.p.rewriter, 'rewrite', side_effect=OSError):
            self.p.rewriter.keywords_background('inspect engine mechanics', self.options(), self.home)
            self.p.rewriter.wait_idle(2)
        later = time.monotonic() + 301
        with patch.object(self.p.rewriter.time, 'monotonic', return_value=later):
            self.p.rewriter.keywords_background('inspect engine mechanics', self.options(), self.home)
            self.p.rewriter.wait_idle(2)
        self.assertEqual(len(self.requests), 1)

    def test_rewrite_response_does_not_cross_profiles(self):
        msg = 'inspect rocket engine mechanics'
        self.p.rewriter.keywords_background(msg, self.options(), self.home)
        self.p.rewriter.wait_idle(2)
        self.assertIsNone(self.p.rewriter.keywords_background(msg, self.options(), self.home / 'other'))
        self.p.rewriter.wait_idle(2)
        self.assertEqual(len(self.requests), 2)

    def test_wait_seconds_uses_keywords_in_same_turn(self):
        self.rewrite['wait_seconds'] = 2
        msg = 'inspect rocket engine mechanics'
        self.assertEqual(self.p.rewriter.keywords_background(msg, self.options(), self.home), self.response)
        self.assertEqual(len(self.requests), 1)

    def test_wait_seconds_merges_in_same_turn(self):
        self.rewrite['wait_seconds'] = 2
        original = [('a', 1, 'A', 'original', -10), ('b', 1, 'B', 'original', -10)]
        extra = [('d', 1, 'D', 'rewritten', -10)]
        def search(message, *args):
            return extra if message == self.response else original
        with patch.object(self.p.notes, 'recall', side_effect=search):
            out = self.p.recall_plus('inspect rocket engine mechanics', self.options(), self.home)
        self.assertEqual([h[0] for h in out], ['a', 'b', 'd'])

    def test_wait_seconds_gives_up_on_slow_endpoint(self):
        import threading
        release = threading.Event()
        def slow(*args):
            release.wait(5)
            return 'late keywords'
        self.rewrite['wait_seconds'] = 0.1
        msg = 'inspect rocket engine mechanics'
        with patch.object(self.p.rewriter, 'rewrite', side_effect=slow):
            try:
                started = time.monotonic()
                self.assertIsNone(self.p.rewriter.keywords_background(msg, self.options(), self.home))
                self.assertLess(time.monotonic() - started, 0.6)
            finally:
                release.set()
                self.p.rewriter.wait_idle(2)
        self.assertEqual(self.p.rewriter.keywords_background(msg, self.options(), self.home), 'late keywords')

    def test_system_prompt_setting_replaces_default(self):
        self.rewrite['system_prompt'] = 'Custom homelab instruction.'
        self.invoke()
        system = self.requests[-1][0]['messages'][0]['content']
        self.assertTrue(system.startswith('Custom homelab instruction.'))
        self.assertNotIn(self.p.rewriter.REWRITE_SYS, system)
        self.rewrite['system_prompt'] = ['not', 'text']
        with self.assertRaises(ValueError):
            self.invoke()

    def test_default_prompt_used_without_setting(self):
        self.invoke()
        self.assertTrue(self.requests[-1][0]['messages'][0]['content'].startswith(self.p.rewriter.REWRITE_SYS))

    def test_prose_answers_are_not_used_as_keywords(self):
        k = self.p.rewriter._keywords
        self.assertEqual(k('gpu-box RAM memory specs'), 'gpu-box RAM memory specs')
        self.assertEqual(k('<think>x</think>\ngpu freeze crash'), 'gpu freeze crash')
        for prose in ('1.  **Identify the core subject:** "the box with',
                      "The user's query is vague and this seems like a troubleshooting request about hardware",
                      'Keywords: gpu crash', '# heading', 'NONE', 'none.', '', None):
            self.assertEqual(k(prose), '', prose)

    def test_wait_seconds_values(self):
        for value, expected in ((None, 0), (True, 0), (-1, 0), ('4', 0), (float('inf'), 0), (0, 0),
                                (2.5, 2.5), (99, 10.0)):
            opts = {'rewrite': {} if value is None else {'wait_seconds': value}}
            self.assertEqual(self.p.rewriter.wait_seconds(opts), expected, value)

    def test_timeout_failure_breaker(self):
        self.rewrite['timeout'] = 0.02
        with patch.object(self.p.rewriter, 'rewrite', side_effect=TimeoutError):
            self.p.rewriter.keywords_background('inspect engine mechanics', self.options(), self.home)
            self.p.rewriter.wait_idle(2)
        self.assertIsNone(self.p.rewriter.keywords_background('inspect engine mechanics', self.options(), self.home))
        self.assertEqual(self.requests, [])


if __name__ == '__main__':
    unittest.main()
