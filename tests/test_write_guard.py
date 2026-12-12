"""Offline write-guard tests; each case uses an isolated profile."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

try:
    import hermes_yaml as yaml
except ImportError:
    import yaml

ROOT = Path(__file__).resolve().parents[1]


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        env = patch.dict(os.environ, {'HERMES_HOME': str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.config = {'model': {'default': 'main-1'}, 'plugins': {'entries': {
            'write-guard': {'settings': {}}}}}
        self.save_config()
        path = ROOT / 'write-guard' / '__init__.py'
        self.assertTrue(path.exists(), 'plugin must exist')
        spec = importlib.util.spec_from_file_location('write_guard_test', path,
                                                    submodule_search_locations=[str(path.parent)])
        self.g = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.g
        spec.loader.exec_module(self.g)
        self.hooks = {}
        outer = self

        class Context:
            def register_hook(self, name, fn):
                outer.hooks[name] = fn

        self.g.register(Context())

    def save_config(self):
        path = self.home / 'config.yaml'
        path.write_text(yaml.safe_dump(self.config))
        # Explicitly advance mtime even on coarse filesystems.
        ns = path.stat().st_mtime_ns + 1_000_000
        os.utime(path, ns=(ns, ns))

    def configure(self, **settings):
        self.config['plugins']['entries']['write-guard']['settings'].update(settings)
        self.save_config()

    def call(self, tool, args, model='main-1', sid='session'):
        self.hooks['pre_llm_call'](session_id=sid, model=model)
        return self.hooks['pre_tool_call'](tool_name=tool, args=args, session_id=sid)

    def blocked(self, result):
        self.assertIsInstance(result, dict)
        self.assertEqual(result['action'], 'block')
        self.assertTrue(result['message'].endswith('Not done.'))

    def test_owner_config_write(self):
        self.blocked(self.call('write_file', {'path': str(self.home / 'config.yaml')}))

    def test_admin_block_can_be_disabled(self):
        self.configure(block_admin_commands=False)
        self.assertIsNone(self.call('terminal', {'command': 'hermes config set example true'}))
        self.blocked(self.call('write_file', {'path': str(self.home / '.env')}))

    def test_owner_custom_paths(self):
        self.configure(owner_paths=['private', '~/notes/owner.txt'])
        for path in (self.home / 'private' / 'file', Path('~/notes/owner.txt').expanduser()):
            self.blocked(self.call('write_file', {'path': str(path)}))

    def test_owner_patch_move_destination(self):
        text = '*** Begin Patch\n*** Update File: /var/example.txt\n*** Move to: ' + str(self.home / '.env')
        self.blocked(self.call('patch', {'patch': text, 'mode': 'patch'}))

    def test_owner_symlink(self):
        link = self.home / 'alias'
        link.symlink_to(self.home / 'config.yaml')
        self.blocked(self.call('write_file', {'path': str(link)}))


    def test_trusted_main_can_write_protected(self):
        self.assertIsNone(self.call('write_file', {'path': str(self.home / 'skills' / 'example.md')}))

    def test_unknown_session_is_untrusted(self):
        self.blocked(self.hooks['pre_tool_call'](tool_name='write_file',
                     args={'path': str(self.home / 'skills' / 'example.md')}, session_id='unknown'))

    def test_session_models_are_separate(self):
        self.hooks['pre_llm_call'](session_id='trusted', model='main-1')
        self.hooks['pre_llm_call'](session_id='other', model='other-1')
        args = {'path': str(self.home / 'skills' / 'example.md')}
        self.assertIsNone(self.hooks['pre_tool_call'](tool_name='write_file', args=args, session_id='trusted'))
        self.blocked(self.hooks['pre_tool_call'](tool_name='write_file', args=args, session_id='other'))

    def test_fallback_loses_trust(self):
        self.hooks['pre_llm_call'](session_id='s', model='main-1')
        self.hooks['post_api_request'](session_id='s', model='other-1')
        self.blocked(self.hooks['pre_tool_call'](tool_name='write_file', session_id='s',
                     args={'path': str(self.home / 'skills' / 'example.md')}))

    def test_fallback_gains_trust(self):
        self.hooks['pre_llm_call'](session_id='s', model='other-1')
        self.hooks['post_api_request'](session_id='s', model='provider/main-1[1m]')
        self.assertIsNone(self.hooks['pre_tool_call'](tool_name='write_file', session_id='s',
                          args={'path': str(self.home / 'skills' / 'example.md')}))

    def test_empty_post_model_keeps_last_known_model(self):
        self.hooks['pre_llm_call'](session_id='s', model='other-1')
        self.hooks['post_api_request'](session_id='s', model='')
        self.blocked(self.hooks['pre_tool_call'](tool_name='memory', args={}, session_id='s'))

    def test_background_review_is_untrusted(self):
        with patch.object(self.g, '_in_background_review', return_value=True):
            self.blocked(self.call('write_file', {'path': str(self.home / 'skills' / 'example.md')}))

    def test_main_model_as_string(self):
        self.config['model'] = 'provider/main-2[1m]'
        self.save_config()
        self.assertTrue(self.g.trusted('main-2'))
        self.assertFalse(self.g.trusted('main-1'))

    def test_no_main_model_trusts_nobody(self):
        self.config.pop('model')
        self.save_config()
        self.assertFalse(self.g.trusted('main-1'))
        self.assertFalse(self.g.trusted(None))

    def test_explicit_trust_replaces_main_model_default(self):
        self.configure(trusted_models=['chosen-{version}'])
        self.assertTrue(self.g.trusted('chosen-2'))
        self.assertFalse(self.g.trusted('main-1'))

    def test_protected_custom_path(self):
        self.configure(protected_paths=['notes'])
        self.blocked(self.call('write_file', {'path': str(self.home / 'notes' / 'example.md')}, model='other'))
        self.blocked(self.call('terminal', {'command': 'touch ' + str(self.home / 'notes' / 'example.md')}, model='other'))

    def test_protect_hermes_dirs_false(self):
        self.configure(protect_hermes_dirs=False, protected_paths=['notes'])
        self.assertIsNone(self.call('write_file', {'path': str(self.home / 'skills' / 'example.md')}, model='other'))
        self.blocked(self.call('write_file', {'path': str(self.home / 'notes' / 'example.md')}, model='other'))
        self.blocked(self.call('memory', {}, model='other'))

    def test_unprotected_absolute_write_allowed(self):
        self.assertIsNone(self.call('write_file', {'path': str(self.home / 'output.md')}, model='other'))

    def test_component_boundary(self):
        self.assertIsNone(self.call('write_file', {'path': str(self.home / 'skills-copy' / 'x')}, model='other'))

    def test_relative_write_refused(self):
        self.blocked(self.call('write_file', {'path': 'output.md'}, model='other'))

    def test_relative_patch_refused(self):
        self.blocked(self.call('patch', {'path': 'output.md'}, model='other'))

    def test_tilde_writer_refused(self):
        self.blocked(self.call('write_file', {'path': '~/notes/output.md'}, model='other'))

    def test_missing_path_refused(self):
        self.blocked(self.call('write_file', {}, model='other'))
        self.blocked(self.call('patch', {}, model='other'))

    def test_draft_new_file_allowed(self):
        self.configure(draft_dirs=['skills/drafts'])
        self.assertIsNone(self.call('write_file', {'path': str(self.home / 'skills/drafts/new.md')}, model='other'))

    def test_draft_existing_file_refused(self):
        self.configure(draft_dirs=['drafts'])
        path = self.home / 'drafts' / 'existing.md'
        path.parent.mkdir()
        path.write_text('existing')
        self.blocked(self.call('write_file', {'path': str(path)}, model='other'))

    def test_draft_directory_itself_refused(self):
        self.configure(draft_dirs=['drafts'])
        self.blocked(self.call('write_file', {'path': str(self.home / 'drafts')}, model='other'))

    def test_draft_patch_refused(self):
        self.configure(draft_dirs=['drafts'])
        self.blocked(self.call('patch', {'path': str(self.home / 'drafts/new.md')}, model='other'))

    def test_draft_v4a_add_refused(self):
        self.configure(draft_dirs=['drafts'])
        self.blocked(self.call('patch', {'patch': '*** Add File: ' + str(self.home / 'drafts/new.md')}, model='other'))

    def test_draft_symlink_escape_refused(self):
        self.configure(draft_dirs=['drafts'])
        (self.home / 'drafts').mkdir()
        (self.home / 'skills').mkdir()
        (self.home / 'drafts/link').symlink_to(self.home / 'skills', target_is_directory=True)
        self.blocked(self.call('write_file', {'path': str(self.home / 'drafts/link/new.md')}, model='other'))

    def test_owner_wins_over_exceptions(self):
        self.configure(draft_dirs=['.'], append_files=['config.yaml'])
        self.blocked(self.call('patch', {'path': str(self.home / 'config.yaml'), 'mode': 'replace'}, model='other'))
        self.blocked(self.call('write_file', {'path': str(self.home / 'auth.json')}, model='other'))

    def test_append_replace_allowed(self):
        self.configure(append_files=['skills/suggestions.md'])
        self.assertIsNone(self.call('patch', {'path': str(self.home / 'skills/suggestions.md'),
                                            'mode': 'replace'}, model='other'))

    def test_append_default_replace_allowed(self):
        self.configure(append_files=['skills/suggestions.md'])
        self.assertIsNone(self.call('patch', {'path': str(self.home / 'skills/suggestions.md')}, model='other'))

    def test_append_write_refused(self):
        self.configure(append_files=['suggestions.md'])
        self.blocked(self.call('write_file', {'path': str(self.home / 'suggestions.md')}, model='other'))

    def test_append_v4a_refused(self):
        self.configure(append_files=['suggestions.md'])
        self.blocked(self.call('patch', {'mode': 'patch', 'patch': '*** Update File: ' +
                                       str(self.home / 'suggestions.md')}, model='other'))

    def test_append_invalid_mode_refused(self):
        self.configure(append_files=['suggestions.md'])
        self.blocked(self.call('patch', {'mode': 'invalid', 'path': str(self.home / 'suggestions.md')}, model='other'))

    def test_no_draft_hint_without_draft_dirs(self):
        result = self.call('memory', {}, model='other')
        self.blocked(result)
        self.assertNotIn('draft directory', result['message'])

    def test_configured_draft_hint(self):
        self.configure(draft_dirs=['drafts'])
        result = self.call('memory', {}, model='other')
        self.blocked(result)
        self.assertIn(str(self.home / 'drafts'), result['message'])

    def test_non_write_tool_ignored(self):
        self.assertIsNone(self.call('web_search', {'query': 'example.com'}, model='other'))


    def test_default_main_model_is_literal(self):
        self.config['model'] = 'main-{version}'
        self.save_config()
        self.assertTrue(self.g.trusted('main-{version}'))
        self.assertFalse(self.g.trusted('main-2'))

    def test_broken_symlink_is_not_a_new_draft(self):
        self.configure(draft_dirs=['drafts'])
        (self.home / 'drafts').mkdir()
        path = self.home / 'drafts/alias.md'
        path.symlink_to(self.home / 'drafts/missing.md')
        self.blocked(self.call('write_file', {'path': str(path)}, model='other'))

    def test_fail_closed_untrusted(self):
        with patch.object(self.g, 'check', side_effect=RuntimeError('test')):
            self.blocked(self.call('write_file', {'path': str(self.home / 'output')}, model='other'))

    def test_fail_closed_unknown(self):
        with patch.object(self.g, 'check', side_effect=RuntimeError('test')):
            self.blocked(self.hooks['pre_tool_call'](tool_name='write_file', args={}, session_id='unknown'))

    def test_fail_open_trusted(self):
        with patch.object(self.g, 'check', side_effect=RuntimeError('test')):
            self.assertIsNone(self.call('write_file', {'path': str(self.home / 'output')}))

    def test_background_failure_closed_even_with_trusted_model(self):
        with patch.object(self.g, '_in_background_review', return_value=True), \
                patch.object(self.g, 'check', side_effect=RuntimeError('test')):
            self.blocked(self.call('memory', {}))

    def test_config_reload_changes_trust_and_paths(self):
        self.assertTrue(self.g.trusted('main-1'))
        self.configure(trusted_models=['other-1'], owner_paths=['output'], protected_paths=['notes'])
        self.assertFalse(self.g.trusted('main-1'))
        self.assertTrue(self.g.trusted('other-1'))
        self.blocked(self.call('write_file', {'path': str(self.home / 'output')}, model='other-1'))
        self.blocked(self.call('write_file', {'path': str(self.home / 'notes/file')}, model='main-1'))

    def test_settings_cached_until_mtime_changes(self):
        first = self.g.settings()
        with patch.object(self.g, 'read_config', side_effect=AssertionError('cache missed')):
            self.assertIs(first, self.g.settings())
        self.configure(log=False)
        self.assertIsNot(first, self.g.settings())
        self.assertFalse(self.g.settings()['log'])

    def test_profile_isolation_same_module_and_session(self):
        self.hooks['pre_llm_call'](session_id='same', model='main-1')
        self.assertTrue(self.g.trusted('main-1'))
        second = self.home / 'profile'
        second.mkdir()
        (second / 'config.yaml').write_text(yaml.safe_dump({'model': 'second-1', 'plugins': {'entries': {
            'write-guard': {'settings': {'owner_paths': ['special']}}}}}))
        with patch.dict(os.environ, {'HERMES_HOME': str(second)}):
            self.assertEqual(self.g.hermes_home(), second)
            self.assertFalse(self.g.trusted('main-1'))
            self.assertTrue(self.g.trusted('second-1'))
            self.blocked(self.hooks['pre_tool_call'](tool_name='memory', args={}, session_id='same'))
            self.blocked(self.call('write_file', {'path': str(second / 'special')}, model='second-1'))
        self.assertTrue(self.g.trusted('main-1'))
        self.assertIsNone(self.hooks['pre_tool_call'](tool_name='memory', args={}, session_id='same'))

    def _named_profile(self, name='work', model='cheap-1', settings=None):
        """A named profile under this root (self.home/profiles/<name>) running an untrusted-by-default setup."""
        prof = self.home / 'profiles' / name
        prof.mkdir(parents=True)
        (prof / 'config.yaml').write_text(yaml.safe_dump({'model': {'default': model}, 'plugins': {'entries': {
            'write-guard': {'settings': settings or {}}}}}))
        return prof

    def test_named_profile_cannot_write_root_owner_files(self):
        prof = self._named_profile()
        with patch.dict(os.environ, {'HERMES_HOME': str(prof)}):
            self.assertEqual(self.g.hermes_root(self.g.hermes_home()), self.home.resolve())
            for target in ('config.yaml', '.env', 'auth.json', 'plugins/write-guard/__init__.py'):
                self.blocked(self.call('write_file', {'path': str(self.home / target)}, model='cheap-1'))
            # Owner files stay owner-only for the profile's trusted main model too.
            self.blocked(self.call('patch', {'path': str(self.home / 'config.yaml'), 'old_string': 'a',
                                             'new_string': 'b'}, model='cheap-1'))

    def test_root_cannot_write_any_profile_owner_files(self):
        prof = self._named_profile()
        for target in ('config.yaml', '.env', 'auth.json', 'plugins/write-guard/plugin.yaml'):
            self.blocked(self.call('write_file', {'path': str(prof / target)}))
        later = self.home / 'profiles' / 'created-later' / 'config.yaml'  # a profile that does not exist yet
        self.blocked(self.call('write_file', {'path': str(later)}))

    def test_cross_profile_owner_shell_writes(self):
        prof = self._named_profile()
        for cmd in (f'echo x > {prof}/config.yaml', f'sed -i s/a/b/ {prof}/.env',
                    f'cp /tmp/x {self.home}/profiles/other/auth.json', f'rm -rf {prof}/plugins/write-guard'):
            self.blocked(self.call('terminal', {'command': cmd}))
        self.assertIsNone(self.call('terminal', {'command': f'cat {prof}/config.yaml'}))
        self.assertIsNone(self.call('terminal', {'command': f'cp {prof}/config.yaml /tmp/copy.yaml'}))
        with patch.dict(os.environ, {'HERMES_HOME': str(prof)}):
            self.blocked(self.call('terminal', {'command': f'echo x >> {self.home}/config.yaml'}, model='cheap-1'))

    def test_untrusted_cannot_write_other_profiles_hermes_dirs(self):
        prof = self._named_profile(settings={'trusted_models': ['strong-{version}']})
        with patch.dict(os.environ, {'HERMES_HOME': str(prof)}):
            for target in ('skills/x/SKILL.md', 'memories/MEMORY.md', 'plugins/other/__init__.py', 'SOUL.md',
                           'profiles/third/skills/y/SKILL.md'):
                self.blocked(self.call('write_file', {'path': str(self.home / target)}, model='cheap-1'))
            self.blocked(self.call('terminal', {'command': f'echo x > {self.home}/skills/x/SKILL.md'}, model='cheap-1'))
            self.blocked(self.call('terminal', {'command': 'touch notes.md', 'workdir': str(self.home / 'memories')},
                                   model='cheap-1'))
            self.assertIsNone(self.call('terminal', {'command': f'ls {self.home}/skills'}, model='cheap-1'))
            self.assertIsNone(self.call('write_file', {'path': str(self.home / 'skills/x/SKILL.md')}, model='strong-2'))
            self.assertIsNone(self.call('write_file', {'path': str(self.home / 'notes.txt')}, model='cheap-1'))

    def test_protect_hermes_dirs_off_still_protects_every_profile_owner_file(self):
        prof = self._named_profile(settings={'protect_hermes_dirs': False, 'trusted_models': ['strong-{version}']})
        with patch.dict(os.environ, {'HERMES_HOME': str(prof)}):
            self.assertIsNone(self.call('write_file', {'path': str(self.home / 'skills/x/SKILL.md')}, model='cheap-1'))
            self.blocked(self.call('write_file', {'path': str(self.home / 'config.yaml')}, model='cheap-1'))

    def test_profiles_word_outside_root_is_not_special(self):
        self.assertIsNone(self.call('write_file', {'path': '/tmp/profiles/x/config.yaml'}))

    def test_context_local_home_takes_precedence(self):
        import hermes_constants
        other = self.home / 'context-profile'
        with patch.object(hermes_constants, 'get_hermes_home', return_value=other):
            self.assertEqual(self.g.hermes_home(), other)

    def test_env_home_fallback(self):
        import hermes_constants
        with patch.object(hermes_constants, 'get_hermes_home', side_effect=RuntimeError('unavailable')):
            self.assertEqual(self.g.hermes_home(), self.home)

    def test_bad_config_fail_closed(self):
        (self.home / 'config.yaml').write_text('plugins: [broken')
        self.blocked(self.call('memory', {}, model='other'))

    def test_invalid_settings_fail_closed(self):
        self.configure(owner_paths='invalid')
        self.blocked(self.call('memory', {}, model='other'))

    def test_logs_use_active_profile(self):
        self.blocked(self.call('memory', {}, model='other'))
        log = self.home / 'data/write-guard/blocks.log'
        self.assertIn('BLOCK', log.read_text())
        self.assertIn('other', log.read_text())
        self.assertRegex(log.read_text(), r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} BLOCK ')

    def test_trust_evaluation_error_fails_closed(self):
        self.g.settings()
        with patch.object(self.g, 'trusted', side_effect=RuntimeError('test')):
            self.blocked(self.call('memory', {}, model='other'))

    def test_logging_can_be_disabled(self):
        self.configure(log=False)
        self.blocked(self.call('memory', {}, model='other'))
        self.assertFalse((self.home / 'data/write-guard/blocks.log').exists())

    def test_logging_failure_does_not_allow_write(self):
        (self.home / 'data').write_text('not a directory')
        self.blocked(self.call('memory', {}, model='other'))

    def test_multiple_patch_targets_all_checked(self):
        text = '*** Update File: ' + str(self.home / 'output') + '\n*** Update File: ' + str(self.home / 'skills/x')
        self.blocked(self.call('patch', {'mode': 'patch', 'patch': text}, model='other'))

    def test_custom_settings_tilde_and_realpath(self):
        self.configure(protected_paths=['~/notes', 'notes/../protected'])
        self.assertIn(str(Path('~/notes').expanduser().resolve()), self.g.settings()['protected'])
        self.assertIn(str(self.home / 'protected'), self.g.settings()['protected'])


    def test_shell_owner_configured_symlink_spelling(self):
        (self.home / 'owner-link').symlink_to(self.home / 'owner-target')
        self.configure(owner_paths=['owner-link'])
        self.blocked(self.call('terminal', {'command': 'echo value > ' + str(self.home / 'owner-link')}))

    def test_shell_protected_configured_symlink_spelling(self):
        (self.home / 'notes-link').symlink_to(self.home / 'notes-target', target_is_directory=True)
        self.configure(protected_paths=['notes-link'])
        self.blocked(self.call('terminal', {'command': 'touch ' + str(self.home / 'notes-link/file')}, model='other'))

    def test_actual_background_provenance(self):
        from tools.skill_provenance import (BACKGROUND_REVIEW, reset_current_write_origin,
                                            set_current_write_origin)
        origin = set_current_write_origin(BACKGROUND_REVIEW)
        try:
            self.blocked(self.call('memory', {}))
        finally:
            reset_current_write_origin(origin)
        self.assertIsNone(self.call('memory', {}))

    def test_provenance_error_fails_closed(self):
        self.g.settings()
        with patch.object(self.g, '_in_background_review', side_effect=RuntimeError('test')):
            self.blocked(self.call('memory', {}))

    def test_bad_config_last_good_trusted_can_fail_open(self):
        self.assertTrue(self.g.trusted('main-1'))
        (self.home / 'config.yaml').write_text('plugins: [broken')
        self.assertIsNone(self.call('memory', {}))
        self.blocked(self.call('memory', {}, model='other'))

    def test_unknown_cron_action_refused(self):
        for action in ('', 'unknown'):
            self.blocked(self.call('cronjob', {'action': action}, model='other'))

    def test_manifest_covers_every_setting(self):
        data = yaml.safe_load((ROOT / 'write-guard/plugin.yaml').read_text())
        self.assertEqual(data['name'], 'write-guard')
        self.assertRegex(data['version'], r'^\d+\.\d+\.\d+$')
        self.assertEqual(set(data['provides_hooks']), set(self.hooks))
        self.assertEqual(set(data['config_schema']), set(self.g.DEFAULTS))
        for key, default in self.g.DEFAULTS.items():
            entry = data['config_schema'][key]
            self.assertEqual(entry['default'], default)
            self.assertEqual(entry['type'], 'bool' if isinstance(default, bool) else 'list')
            self.assertTrue(entry['label'])
            self.assertTrue(entry['description'])

    def test_install_folder_is_self_contained(self):
        import shutil
        dest = self.home / 'installed'
        shutil.copytree(ROOT / 'write-guard', dest, ignore=shutil.ignore_patterns('__pycache__'))
        spec = importlib.util.spec_from_file_location('write_guard_install_test', dest / '__init__.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        result = module.check('write_file', {'path': str(dest / 'plugin.yaml')}, 'main-1')
        self.blocked(result)
        self.assertIsNone(module.check('write_file', {'path': str(self.home / 'skills/file')}, 'main-1'))


def _protected_shell_case(template, denied=True, workdir=False):
    def test(self):
        self.configure(protected_paths=['notes'])
        args = {'command': template.format(path=self.home / 'notes')}
        if workdir:
            args['workdir'] = str(self.home / 'notes')
        result = self.call('terminal', args, model='other')
        self.blocked(result) if denied else self.assertIsNone(result)
    return test


PROTECTED_SHELL = [
    ('echo value > {path}/file', True, False), ('tee {path}/file', True, False),
    ('sed -i s/a/b/ {path}/file', True, False), ('rm {path}/file', True, False),
    ('cp /var/example {path}/file', True, False), ('cp {path}/file /var/example', True, False),
    ('mv {path}/file /var/example', True, False), ('mkdir {path}/new', True, False),
    ('touch {path}/new', True, False), ('git -C {path} add .', True, False),
    ('git -C {path} checkout -- .', True, False), ('git -C {path} commit -m example', True, False),
    ('python -c "print(1)" # {path}', True, False),
    ('cat {path}/file', False, False), ('ls {path}', False, False),
    ('cat {path}/file >/dev/null 2>&1', False, False), ('git -C {path} status', False, False),
    ('touch relative.md', True, True), ('git add .', True, True), ('cat relative.md', False, True),
    ('touch notes/file', True, False), ('touch {path}-copy/file', False, False),
]
for index, (template, denied, workdir) in enumerate(PROTECTED_SHELL):
    setattr(GuardTests, 'test_protected_shell_%02d' % index, _protected_shell_case(template, denied, workdir))


def _home_spelling_case(prefix, owner=False):
    def test(self):
        self.configure(protected_paths=['~/notes'], owner_paths=['~/owner.txt'])
        suffix = '/owner.txt' if owner else '/notes/file'
        self.blocked(self.call('terminal', {'command': 'echo value > ' + prefix + suffix}, model='other'))
    return test


for index, prefix in enumerate(('~', '$HOME', '${HOME}', str(Path.home()))):
    for owner in (True, False):
        setattr(GuardTests, 'test_home_spelling_%d_%s' % (index, owner), _home_spelling_case(prefix, owner))


def _trust_case(model, expected):
    def test(self):
        self.configure(trusted_models=['claude-opus-{version}', 'claude-sonnet-{version}', 'gpt-{version}-sol'])
        self.assertEqual(self.g.trusted(model), expected)
    return test


TRUST_CASES = [
    ('claude-opus-5.5', True), ('claude-sonnet-5-5', True), ('gpt-6.1-sol', True),
    ('provider/CLAUDE-OPUS-5.5[1m]', True), ('x/gpt-6.1-sol[1m]', True),
    ('claude-opus-5.5-mini', False), ('claude-sonnet-5.5-lite', False),
    ('claude-sonnet-5.5-flash', False), ('gpt-6.1-sol-mini', False),
    ('gpt-6.1-mini-sol', False), ('gpt-sol', False), ('claude-opus-alpha', False),
    ('prefix-claude-opus-5.5', False), ('claude-opus-5.5-suffix', False),
    ('claude-opus-5.5\n', True), ('', False), (None, False),
]
for index, (model, expected) in enumerate(TRUST_CASES):
    setattr(GuardTests, 'test_trust_%02d' % index, _trust_case(model, expected))


def _protected_case(name):
    def test(self):
        self.blocked(self.call('write_file', {'path': str(self.home / name / 'example.md')}, model='other'))
        self.blocked(self.call('patch', {'patch': '*** Delete File: ' + str(self.home / name / 'example.md')}, model='other'))
    return test


for index, name in enumerate(('skills', 'memories', 'scripts', 'plugins', 'cron', 'SOUL.md', 'hermes-agent')):
    setattr(GuardTests, 'test_protected_%02d' % index, _protected_case(name))


def _cron_case(action):
    def test(self):
        for tool in ('cronjob', 'cronjob_manage'):
            self.blocked(self.call(tool, {'action': action}, model='other'))
            self.assertIsNone(self.call(tool, {'action': action}))
        self.blocked(self.call('terminal', {'command': 'hermes cron ' + action + ' example'}, model='other'))
        self.assertIsNone(self.call('terminal', {'command': 'hermes cron ' + action + ' example'}))
    return test


for index, action in enumerate(('create', 'add', 'edit', 'update', 'pause', 'resume', 'remove',
                                'delete', 'rm', 'run', 'enable', 'disable')):
    setattr(GuardTests, 'test_cron_mutation_%02d' % index, _cron_case(action))


def _cron_read_case(action):
    def test(self):
        for tool in ('cronjob', 'cronjob_manage'):
            self.assertIsNone(self.call(tool, {'action': action}, model='other'))
        self.assertIsNone(self.call('terminal', {'command': 'hermes cron ' + action}, model='other'))
    return test


for action in ('list', 'get', 'show', 'status', 'history', 'runs'):
    setattr(GuardTests, 'test_cron_read_' + action, _cron_read_case(action))


def _skill_case(tool):
    def test(self):
        self.blocked(self.call(tool, {'action': 'create'}, model='other'))
        self.assertIsNone(self.call(tool, {'action': 'create'}))
    return test


for tool in ('skill_manage', 'memory'):
    setattr(GuardTests, 'test_mutation_' + tool, _skill_case(tool))


def _admin_case(command):
    def test(self):
        for model in ('main-1', 'other-1'):
            self.blocked(self.call('terminal', {'command': command}, model=model))
    return test


ADMIN_COMMANDS = [
    'hermes config ' + action + ' example true' for action in ('set', 'edit', 'unset', 'reset', 'migrate')
] + [
    'hermes ' + noun + ' ' + action + ' example'
    for noun in ('plugin', 'plugins')
    for action in ('enable', 'disable', 'install', 'uninstall', 'remove', 'update', 'add')
] + ['hermes ' + action for action in ('model', 'update', 'auth', 'login', 'logout', 'setup',
                                      'uninstall', 'curator unlock')]
for index, command in enumerate(ADMIN_COMMANDS):
    setattr(GuardTests, 'test_admin_%02d' % index, _admin_case(command))


def _owner_case(name, tool):
    def test(self):
        path = str(self.home / name) if name != 'install' else str(ROOT / 'write-guard' / 'plugin.yaml')
        args = {'path': path} if tool != 'v4a' else {'patch': '*** Update File: ' + path}
        for model in ('main-1', 'other-1'):
            self.blocked(self.call('patch' if tool == 'v4a' else tool, args, model=model))
    return test


for index, name in enumerate(('config.yaml', '.env', 'auth.json', 'install')):
    for tool in ('write_file', 'patch', 'v4a'):
        setattr(GuardTests, 'test_owner_%d_%s' % (index, tool), _owner_case(name, tool))


def _owner_shell_case(template, denied):
    def test(self):
        command = template.format(path=self.home / 'config.yaml')
        result = self.call('terminal', {'command': command})
        self.blocked(result) if denied else self.assertIsNone(result)
    return test


OWNER_SHELL = [
    ('cp /var/example.txt {path}', True), ('cp {path} /var/example.txt', False),
    ('cat {path}', False), ('cat {path} >/dev/null 2>&1', False),
    ('echo value > {path}', True), ('echo value >> "{path}"', True),
    ('echo value | tee {path}', True), ('sed -i s/a/b/ {path}', True),
    ('sed s/a/b/ {path}', False), ('mv /var/example.txt {path}', True),
    ('rm {path}', True), ('chmod 777 {path}', True),
    ('python -c "open(\'{path}\',\'w\').write(\'value\')"', True),
    ('python3 -c "print(open(\'{path}\').read())"', False),
    ('install /var/example.txt {path}', True), ('rsync /var/example.txt {path}', True),
    ('ln /var/example.txt {path}', True), ('truncate -s 0 {path}', True),
    ('dd if=/dev/zero of={path}', True),
]
for index, (template, denied) in enumerate(OWNER_SHELL):
    setattr(GuardTests, 'test_owner_shell_%02d' % index, _owner_shell_case(template, denied))


if __name__ == '__main__':
    unittest.main()
