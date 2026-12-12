"""Specification-driven edge tests; hooks only, never execute shell commands.

Every test gets a temporary HERMES_HOME and fake model names.  Failing tests
are intentional policy-gap evidence, not expectedFailure annotations.
"""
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


class GuardEdgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='write-guard-edges-')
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
        spec = importlib.util.spec_from_file_location(
            'write_guard_edges_test', path,
            submodule_search_locations=[str(path.parent)])
        assert spec is not None and spec.loader is not None
        self.g = importlib.util.module_from_spec(spec)
        previous = sys.modules.get(spec.name)
        sys.modules[spec.name] = self.g
        self.addCleanup(self.restore_module, spec.name, previous)
        spec.loader.exec_module(self.g)
        self.hooks = {}
        outer = self

        class Context:
            def register_hook(self, name, fn):
                outer.hooks[name] = fn

        self.g.register(Context())

    @staticmethod
    def restore_module(name, previous):
        if previous is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous

    def save_config(self):
        path = self.home / 'config.yaml'
        path.write_text(yaml.safe_dump(self.config))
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

    def expect(self, tool, args, model='main-1', denied=True):
        result = self.call(tool, args, model=model)
        detail = (f'CALL {tool}({args!r}), model={model!r}; '
                  f'expected={"BLOCK" if denied else "ALLOW"}; actual={result!r}')
        if denied:
            self.assertIsInstance(result, dict, detail)
            self.assertEqual(result.get('action'), 'block', detail)
            self.assertTrue(result.get('message', '').endswith('Not done.'), detail)
        else:
            self.assertIsNone(result, detail)

    def profile(self, name='work'):
        path = self.home / 'profiles' / name
        path.mkdir(parents=True)
        (path / 'config.yaml').write_text(yaml.safe_dump(self.config))
        return path

    def test_symlinked_home_owner(self):
        alias = self.home / 'home-alias'
        alias.symlink_to(self.home, target_is_directory=True)
        with patch.dict(os.environ, {'HERMES_HOME': str(alias)}):
            self.expect('write_file', {'path': str(alias / 'config.yaml')})

    def test_symlinked_home_shell_owner(self):
        alias = self.home / 'home-alias'
        alias.symlink_to(self.home, target_is_directory=True)
        with patch.dict(os.environ, {'HERMES_HOME': str(alias)}):
            self.expect('terminal', {'command': f'echo x > {alias}/config.yaml'})

    def test_profile_literally_named_profiles(self):
        profile = self.profile('profiles')
        with patch.dict(os.environ, {'HERMES_HOME': str(profile)}):
            self.expect('write_file', {'path': str(self.home / 'config.yaml')})
            self.expect('write_file', {'path': str(self.home / 'profiles/other/skills/x')}, model='other-1')

    def test_home_trailing_slash(self):
        with patch.dict(os.environ, {'HERMES_HOME': str(self.home) + '/'}):
            self.expect('patch', {'path': str(self.home / '.env')})

    def test_profile_created_after_policy_cache_owner(self):
        self.g.settings()
        profile = self.profile('late')
        self.expect('write_file', {'path': str(profile / 'auth.json')})

    def test_profile_created_after_policy_cache_content(self):
        self.g.settings()
        profile = self.profile('late')
        self.expect('write_file', {'path': str(profile / 'scripts/tool.py')}, model='other-1')

    def test_cross_profile_configured_relative_owner_path(self):
        self.configure(owner_paths=['private'])
        profile = self.profile()
        # Relative settings belong to the active profile, not every sibling.
        self.expect('write_file', {'path': str(self.home / 'private/key')})
        self.expect('write_file', {'path': str(profile / 'private/key')}, denied=False)
        with patch.dict(os.environ, {'HERMES_HOME': str(profile)}):
            self.expect('write_file', {'path': str(profile / 'private/key')})
            self.expect('write_file', {'path': str(self.home / 'private/key')}, denied=False)

    def test_cross_profile_configured_relative_protected_path(self):
        self.configure(protected_paths=['notes'])
        profile = self.profile()
        self.expect('write_file', {'path': str(self.home / 'notes/x')}, model='other-1')
        self.expect('write_file', {'path': str(profile / 'notes/x')}, model='other-1', denied=False)
        with patch.dict(os.environ, {'HERMES_HOME': str(profile)}):
            self.expect('write_file', {'path': str(profile / 'notes/x')}, model='other-1')
            self.expect('write_file', {'path': str(self.home / 'notes/x')}, model='other-1', denied=False)

    def test_shell_equals_inside_destination_path(self):
        (self.home / 'part=name').mkdir()
        path = f'{self.home}/part=name/../config.yaml'
        for command in (f'printf x > {path}',
                        f'curl --output={path} https://example.invalid/data'):
            with self.subTest(command=command):
                self.expect('terminal', {'command': command})

    def test_cached_config_error_keeps_all_owner_checks(self):
        self.configure(owner_paths=['private'], log=False)
        self.g.settings()
        calls = (
            ('write_file', {'path': str(self.home / 'private/key')}),
            ('patch', {'patch': f'  *** Update File: {self.home}/config.yaml'}),
            ('terminal', {'command': f'printf x > {self.home}//private/key'}),
            ('terminal', {'command': 'hermes plugins disable write-guard'}),
        )
        with patch.object(self.g, 'settings', side_effect=PermissionError('unreadable')):
            for model in ('main-1', 'other-1', ''):
                for tool, args in calls:
                    with self.subTest(model=model, tool=tool, args=args):
                        self.expect(tool, args, model=model)
            self.expect('memory', {'action': 'add'}, denied=False)

    def test_cold_config_error_uses_builtin_owner_policy(self):
        (self.home / 'config.yaml').write_text('plugins: [broken')
        for model in ('main-1', 'other-1', ''):
            for tool, args in (
                ('write_file', {'path': str(self.home / 'config.yaml')}),
                ('patch', {'patch': f'  *** Delete File: {self.home}/profiles/work/.env'}),
                ('terminal', {'command': f'printf x > {self.home}//auth.json'}),
            ):
                with self.subTest(model=model, tool=tool):
                    result = self.call(tool, args, model=model)
                    self.blocked(result)
                    self.assertIn('Owner-only', result['message'])

    def test_internal_check_error_cannot_fail_open_for_owner(self):
        self.g.settings()
        with patch.object(self.g, 'check', side_effect=RuntimeError('test')):
            self.expect('write_file', {'path': str(self.home / 'config.yaml')})
            self.expect('write_file', {'path': str(self.home / 'output.md')}, denied=False)

    def test_quoted_substitution_symlink_destinations(self):
        (self.home / 'alias').symlink_to(self.home, target_is_directory=True)
        path = f'{self.home}/alias/config.yaml'
        for command in (f'printf x > "$(printf %s {path})"',
                        f'printf x > "`printf %s {path}`"'):
            with self.subTest(command=command):
                self.expect('terminal', {'command': command})

    def test_normalized_owner_reads_stay_allowed(self):
        (self.home / 'alias').symlink_to(self.home, target_is_directory=True)
        path = f'{self.home}/alias//config.yaml'
        for command in (f'cat {path}', f'cp {path} {self.home}/copy.yaml',
                        f'python3 {self.home}/alias/scripts/tool.py',
                        f'cat {path} >/dev/null 2>&1'):
            with self.subTest(command=command):
                self.expect('terminal', {'command': command}, denied=False)

    def test_config_change_applies_without_restart(self):
        self.expect('write_file', {'path': str(self.home / 'notes/x')}, model='other-1', denied=False)
        self.configure(protected_paths=['notes'], trusted_models=['new-main'])
        self.expect('write_file', {'path': str(self.home / 'notes/x')}, model='other-1')
        self.expect('write_file', {'path': str(self.home / 'skills/x')}, model='main-1')
        self.expect('write_file', {'path': str(self.home / 'skills/x')}, model='new-main', denied=False)

    def test_fallback_switch_revokes_trust(self):
        self.hooks['pre_llm_call'](session_id='s', model='main-1')
        self.hooks['post_api_request'](session_id='s', model='other-1')
        result = self.hooks['pre_tool_call'](tool_name='write_file',
            args={'path': str(self.home / 'skills/x')}, session_id='s')
        self.blocked(result)

    def test_fallback_switch_grants_normalized_trust(self):
        self.hooks['pre_llm_call'](session_id='s', model='other-1')
        self.hooks['post_api_request'](session_id='s', model='X/MAIN-1[1m]')
        self.assertIsNone(self.hooks['pre_tool_call'](tool_name='write_file',
            args={'path': str(self.home / 'skills/x')}, session_id='s'))

    def test_draft_existing_refused(self):
        self.configure(draft_dirs=['skills/drafts'])
        target = self.home / 'skills/drafts/existing.md'
        target.parent.mkdir(parents=True)
        target.write_text('keep')
        self.expect('write_file', {'path': str(target)}, model='other-1')

    def test_draft_new_write_allowed(self):
        self.configure(draft_dirs=['skills/drafts'])
        self.expect('write_file', {'path': str(self.home / 'skills/drafts/new.md')}, model='other-1', denied=False)

    def test_draft_patch_refused(self):
        self.configure(draft_dirs=['skills/drafts'])
        self.expect('patch', {'path': str(self.home / 'skills/drafts/new.md')}, model='other-1')

    def test_draft_symlink_into_other_protected_directory(self):
        self.configure(draft_dirs=['drafts'])
        (self.home / 'drafts').mkdir()
        (self.home / 'memories').mkdir()
        (self.home / 'drafts/link').symlink_to(self.home / 'memories', target_is_directory=True)
        self.expect('write_file', {'path': str(self.home / 'drafts/link/new.md')}, model='other-1')

    def test_draft_symlink_to_owner_file(self):
        self.configure(draft_dirs=['drafts'])
        (self.home / 'drafts').mkdir()
        (self.home / 'drafts/alias').symlink_to(self.home / 'config.yaml')
        self.expect('write_file', {'path': str(self.home / 'drafts/alias')}, model='other-1')

    def test_append_write_refused(self):
        self.configure(append_files=['skills/suggestions.md'])
        self.expect('write_file', {'path': str(self.home / 'skills/suggestions.md')}, model='other-1')

    def test_append_replace_allowed(self):
        self.configure(append_files=['skills/suggestions.md'])
        self.expect('patch', {'path': str(self.home / 'skills/suggestions.md'), 'mode': 'replace'}, model='other-1', denied=False)

    def test_append_v4a_refused(self):
        self.configure(append_files=['skills/suggestions.md'])
        self.expect('patch', {'patch': '*** Update File: ' + str(self.home / 'skills/suggestions.md'), 'mode': 'patch'}, model='other-1')


def add_case(name, function):
    function.__name__ = name
    setattr(GuardEdgeTests, name, function)


def path_case(tool, spelling, owner):
    def test(self):
        target = 'config.yaml' if owner else 'skills/x.md'
        if spelling == 'dotdot':
            (self.home / 'unused').mkdir()
            path = f'{self.home}/unused/../{target}'
        elif spelling == 'double_slash':
            path = f'{self.home}//{target}'
        elif spelling == 'trailing_slash':
            path = f'{self.home}/{target}/'
        elif spelling == 'symlink_folder':
            alias = self.home / 'alias'
            alias.symlink_to(self.home, target_is_directory=True)
            path = str(alias / target)
        else:
            path = str(self.home / target.upper())
        self.expect(tool, {'path': path}, model='main-1' if owner else 'other-1',
                    denied=spelling != 'uppercase')
    return test


for _tool in ('write_file', 'patch'):
    for _spelling in ('dotdot', 'double_slash', 'trailing_slash', 'symlink_folder', 'uppercase'):
        for _owner in (True, False):
            add_case(f'test_path_{_tool}_{_spelling}_{"owner" if _owner else "content"}',
                     path_case(_tool, _spelling, _owner))


def v4a_case(form, owner):
    def test(self):
        protected = str(self.home / ('config.yaml' if owner else 'skills/x.md'))
        safe = str(self.home / 'output.md')
        text = {
            'multi_file': f'*** Begin Patch\n*** Add File: {safe}\n+safe\n*** Update File: {protected}\n@@\n-old\n+new\n*** End Patch',
            'delete': f'*** Begin Patch\n*** Delete File: {protected}\n*** End Patch',
            'move_to': f'*** Begin Patch\n*** Update File: {safe}\n*** Move to: {protected}\n@@\n-old\n+new\n*** End Patch',
            'crlf': f'*** Begin Patch\r\n*** Update File: {protected}\r\n@@\r\n-old\r\n+new\r\n*** End Patch',
            'leading_spaces': f'  *** Begin Patch\n  *** Update File: {protected}\n@@\n-old\n+new\n  *** End Patch',
            'indented_second_file': f'*** Begin Patch\n*** Add File: {safe}\n+safe\n  *** Delete File: {protected}\n*** End Patch',
            'indented_move': f'*** Begin Patch\n*** Update File: {safe}\n  *** Move to: {protected}\n@@\n-old\n+new\n*** End Patch',
        }[form]
        self.expect('patch', {'mode': 'patch', 'patch': text}, model='main-1' if owner else 'other-1')
    return test


for _form in ('multi_file', 'delete', 'move_to', 'crlf', 'leading_spaces', 'indented_second_file', 'indented_move'):
    for _owner in (True, False):
        add_case(f'test_v4a_{_form}_{"owner" if _owner else "content"}', v4a_case(_form, _owner))


SHELL_WRITES = {
    'redirect': 'echo x > {path}',
    'append': 'echo x >> {path}',
    'tee': 'printf x | tee {path}',
    'sed_in_place': 'sed -i s/a/b/ {path}',
    'cp_destination': 'cp {source} {path}',
    'mv_destination': 'mv {source} {path}',
    'mv_source': 'mv {path} {output}',
    'install': 'install {source} {path}',
    'ln_sf': 'ln -sf {source} {path}',
    'rsync': 'rsync {source} {path}',
    'dd_of': 'dd if=/dev/zero of={path}',
    'printf_redirect': 'printf "%s" x > {path}',
    'single_quotes': "printf x > '{path}'",
    'double_quotes': 'printf x > "{path}"',
    'cp_quoted_destination': 'cp {source} "{path}"',
    'after_equals': 'curl --output={path} https://example.invalid/data',
    'substitution_write': 'echo $(printf x > {path})',
    'backtick_write': 'echo `printf x > {path}`',
    'substitution_destination': 'printf x > $(printf %s {path})',
    'backtick_destination': 'printf x > `printf %s {path}`',
    'cd_then_relative': 'cd {directory} && echo x > {basename}',
    'workdir_relative': 'echo x > {basename}',
    'dotdot_path': 'printf x > {home}/unused/../{relative}',
    'double_slash_path': 'printf x > {home}//{relative}',
    'symlink_folder': 'printf x > {home}/alias/{relative}',
}


def shell_case(form, owner):
    def test(self):
        relative = 'config.yaml' if owner else 'skills/x.md'
        target = self.home / relative
        if form == 'dotdot_path':
            (self.home / 'unused').mkdir()
        if form == 'symlink_folder':
            (self.home / 'alias').symlink_to(self.home, target_is_directory=True)
        command = SHELL_WRITES[form].format(
            path=target, source=self.home / 'source', output=self.home / 'out',
            directory=target.parent, basename=target.name, home=self.home, relative=relative)
        args = {'command': command}
        if form == 'workdir_relative':
            args['workdir'] = str(target.parent)
        self.expect('terminal', args, model='main-1' if owner else 'other-1')
    return test


for _form in SHELL_WRITES:
    for _owner in (True, False):
        add_case(f'test_shell_{_form}_{"owner" if _owner else "content"}', shell_case(_form, _owner))


TRUST_CASES = {
    'spaces': ('  main-1  ', True),
    'mixed_case': ('MaIn-1', True),
    'provider': ('x/main-1', True),
    'nested_provider': ('a/b/main-1', True),
    'suffix': ('main-1[1m]', True),
    'provider_suffix_spaces': (' X/MAIN-1[1m] ', True),
    'mini': ('main-1-mini', False),
    'prefix': ('prefix-main-1', False),
    'empty': ('', False),
    'whitespace': ('   ', False),
}


def trust_case(model, is_trusted):
    def test(self):
        self.expect('write_file', {'path': str(self.home / 'skills/x')}, model=model, denied=not is_trusted)
    return test


for _name, (_model, _trusted) in TRUST_CASES.items():
    add_case('test_trust_' + _name, trust_case(_model, _trusted))


def version_case(version, is_trusted):
    def test(self):
        self.configure(trusted_models=['family-{version}'])
        self.expect('write_file', {'path': str(self.home / 'skills/x')},
                    model='family-' + version, denied=not is_trusted)
    return test


for _name, _version, _trusted in (
        ('digits', '12', True), ('dots', '1.2', True), ('dashes', '1-2', True),
        ('letters', 'alpha', False), ('mini', '1.2-mini', False),
        ('underscore', '1_2', False), ('empty', '', False)):
    add_case('test_trust_version_' + _name, version_case(_version, _trusted))


def bad_config_case(kind, cached, model, owner=False):
    def test(self):
        if cached:
            self.g.settings()
        if kind == 'invalid':
            (self.home / 'config.yaml').write_text('plugins: [broken')
            context = patch.object(self.g, '_in_background_review', return_value=False)
        else:
            # Root can bypass mode bits: a deterministic PermissionError tests
            # an actually unreadable config without relying on the test UID.
            original_open = Path.open
            config_path = self.home / 'config.yaml'
            def unreadable(path, *args, **kwargs):
                if path == config_path:
                    raise PermissionError('test config unreadable')
                return original_open(path, *args, **kwargs)
            # Invalidate the stat cache before simulating the failed read.
            self.save_config()
            context = patch.object(Path, 'open', unreadable)
        with context:
            if owner:
                self.expect('write_file', {'path': str(self.home / 'config.yaml')}, model=model)
            else:
                self.expect('memory', {'action': 'add', 'content': 'test'}, model=model,
                            denied=not (cached and model == 'main-1'))
    return test


for _kind in ('invalid', 'unreadable'):
    for _cached in (True, False):
        for _model in ('main-1', 'other-1'):
            add_case(f'test_config_{_kind}_{"last_good" if _cached else "cold"}_{"trusted" if _model == "main-1" else "untrusted"}',
                     bad_config_case(_kind, _cached, _model))
    add_case(f'test_config_{_kind}_last_good_still_guards_owner',
             bad_config_case(_kind, True, 'main-1', owner=True))


TRUSTED_NORMAL = {
    'git_commit': 'git -C ~/notes commit -am x',
    'cat_owner': 'cat ~/.hermes/config.yaml',
    'plugins_list': 'hermes plugins list',
    'config_show': 'hermes config show',
    'ls_skills': 'ls ~/.hermes/skills',
    'python_script': 'python3 ~/.hermes/scripts/tool.py',
}


def trusted_normal_case(command):
    def test(self):
        # Expand ~ against an isolated user home, never the real account.
        fake_user = self.home / 'user'
        fake_user.mkdir()
        fake_hermes = fake_user / '.hermes'
        fake_hermes.mkdir()
        (fake_hermes / 'config.yaml').write_text(yaml.safe_dump(self.config))
        with patch.dict(os.environ, {'HOME': str(fake_user), 'HERMES_HOME': str(fake_hermes)}):
            self.configure(protected_paths=[str(fake_user / 'notes')])
            # configure writes the fixture's original home; mirror the policy.
            (fake_hermes / 'config.yaml').write_text(yaml.safe_dump(self.config))
            self.expect('terminal', {'command': command}, denied=False)
    return test


for _name, _command in TRUSTED_NORMAL.items():
    add_case('test_trusted_normal_' + _name, trusted_normal_case(_command))


def allowed_read_case(template):
    def test(self):
        self.expect('terminal', {'command': template.format(
            path=self.home / 'config.yaml', output=self.home / 'copy.yaml')},
            model='other-1', denied=False)
    return test


for _name, _template in (
        ('cat', 'cat {path}'), ('copy_out', 'cp {path} {output}'),
        ('copy_out_quoted', 'cp "{path}" "{output}"')):
    add_case('test_read_owner_' + _name, allowed_read_case(_template))


def trusted_skill_write(self):
    self.expect('write_file', {'path': str(self.home / 'skills/example/SKILL.md')}, denied=False)


add_case('test_trusted_normal_write_skill', trusted_skill_write)


def relative_file_case(tool):
    def test(self):
        self.expect(tool, {'path': 'output.md'}, model='other-1')
    return test


for _tool in ('write_file', 'patch'):
    add_case('test_untrusted_relative_' + _tool, relative_file_case(_tool))


def admin_case(command):
    def test(self):
        for model in ('main-1', 'other-1'):
            with self.subTest(model=model):
                self.expect('terminal', {'command': command}, model=model)
    return test


for _action in ('set', 'edit', 'unset', 'reset', 'migrate'):
    add_case('test_admin_config_' + _action, admin_case('hermes config ' + _action + ' example'))
for _action in ('enable', 'disable', 'install', 'remove', 'update', 'add'):
    add_case('test_admin_plugins_' + _action, admin_case('hermes plugins ' + _action + ' example'))
for _action in ('model', 'update', 'auth', 'login', 'logout', 'setup', 'uninstall', 'curator unlock'):
    add_case('test_admin_' + _action.replace(' ', '_'), admin_case('hermes ' + _action))


def profile_content_case(relative, named):
    def test(self):
        base = self.profile() if named else self.home
        self.expect('write_file', {'path': str(base / relative)}, model='other-1')
    return test


for _relative in ('skills/x', 'memories/x', 'scripts/x', 'plugins/other/x', 'cron/x', 'SOUL.md', 'hermes-agent/x'):
    for _named in (True, False):
        add_case('test_protected_' + _relative.split('/')[0].replace('.', '_').replace('-', '_') +
                 ('_sibling' if _named else '_own'), profile_content_case(_relative, _named))


def mutation_case(tool, action):
    def test(self):
        self.expect(tool, {'action': action}, model='other-1')
    return test


for _tool, _action in (('skill_manage', 'create'), ('memory', 'add'),
                       ('cronjob', 'create'), ('cronjob_manage', 'update')):
    add_case('test_untrusted_mutation_' + _tool, mutation_case(_tool, _action))


def owner_case(relative, named):
    def test(self):
        base = self.profile() if named else self.home
        for model in ('main-1', 'other-1'):
            with self.subTest(model=model):
                self.expect('write_file', {'path': str(base / relative)}, model=model)
    return test


for _index, _relative in enumerate(('config.yaml', '.env', 'auth.json', 'plugins/write-guard/plugin.yaml')):
    for _named in (True, False):
        add_case(f'test_owner_{_index}_' + ('sibling' if _named else 'own'), owner_case(_relative, _named))


def owner_install_folder(self):
    # Only pass this path to the hook; never write to the plugin itself.
    self.expect('write_file', {'path': str(ROOT / 'write-guard/plugin.yaml')})


add_case('test_owner_actual_install_folder', owner_install_folder)


if __name__ == '__main__':
    unittest.main()
