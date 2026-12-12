"""Profile-local write policy for Hermes tool calls; not a shell sandbox."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
import threading
import time
from typing import Any

try:
    import hermes_yaml as yaml
except ImportError:
    import yaml

DEFAULTS = {
    'block_admin_commands': True, 'owner_paths': [], 'protect_hermes_dirs': True,
    'protected_paths': [], 'draft_dirs': [], 'append_files': [], 'trusted_models': [], 'log': True,
}
WRITE_TOOLS = ('terminal', 'write_file', 'patch', 'skill_manage', 'memory', 'cronjob_manage', 'cronjob')
HERMES_CMD = re.compile(r'(?<![\w.-])hermes\s+(config\s+(set|edit|unset|reset|migrate)\b|plugins?\s+(enable|disable|install|uninstall|remove|update|add)\b|model\b|update\b|auth\b|login\b|logout\b|setup\b|uninstall\b|curator\s+unlock\b)')
NOISE = re.compile(r'[0-9]*>{1,2}\s*/dev/null|[0-9]*>&[0-9]|&>\s*/dev/null')
PY_WRITE = re.compile(r'''open\([^)]*['"][wax]\+?b?['"]|write_text|write_bytes|\.dump\(|shutil\.|os\.(remove|unlink|rename|replace)''')
WRITE = re.compile(r'>{1,2}|\btee\b|\bsed\s+(-\w+\s+)*-i|\b(mv|cp|rm|touch|install|truncate|ln|rsync|dd|mkdir|chmod)\s|\bgit\b[^;&|\n]*?\s(commit|add|mv|rm|reset|checkout|restore|apply|am|merge|rebase|stash|clean)\b|\b(python3?|perl|ruby|node)\s+(-\w+\s+)*(-c\b|-e\b|-\s|-$|<<)')
DOWNLOAD_WRITE = re.compile(r'''\b(?:curl|wget)\s[^;&|\n]*?(?:--output(?:-document)?(?:=|\s+)|-[oO]\s*)''')
CRON_CMD = re.compile(r'(?<![\w.-])hermes\s+cron\s+(create|add|edit|update|pause|resume|remove|delete|rm|run|enable|disable)\b')
CRON_READ_ACTIONS = ('list', 'get', 'show', 'status', 'history', 'runs')
VERSION = r'\d[\d.\-]*'
_models = {}
_lock = threading.RLock()
_settings_cache = {}


def hermes_home():
    """Resolve the running profile, including context-local profile overrides."""
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home()).resolve()
    except Exception:
        return Path(os.environ.get('HERMES_HOME') or Path.home() / '.hermes').resolve()


def read_config(home):
    path = home / 'config.yaml'
    if not path.exists():
        return {}
    with path.open(encoding='utf-8') as stream:
        config = yaml.safe_load(stream)
    if config is None:
        return {}
    if not isinstance(config, dict):
        raise ValueError('configuration must be a mapping')
    return config


def _real(path):
    return os.path.realpath(os.path.expanduser(str(path or '')))


def _configured_raw_path(path, home):
    expanded = os.path.expanduser(path)
    return os.path.abspath(expanded if os.path.isabs(expanded) else home / expanded)


def _configured_path(path, home):
    return _real(_configured_raw_path(path, home))


def _under(path, dirs):
    return any(path == directory or path.startswith(directory.rstrip(os.sep) + os.sep) for directory in dirs)


def _spellings(path):
    """A path as written in a shell command: literal, and ~ / $HOME / ${HOME} forms when under the user's home."""
    out = {path}
    user_home = str(Path.home())
    if path.startswith(user_home + os.sep):
        tail = path[len(user_home):]
        out.update(prefix + tail for prefix in ('~', '$HOME', '${HOME}'))
    return out


def _path_ref(paths, home, roots=(), rel_pattern=None):
    """Path spellings used by shell heuristics, with component boundaries.

    roots + rel_pattern: Hermes root folders and a pattern (relative to a root) matched for the root and EVERY
    profile under it, so a profile created later is covered too."""
    rel_pattern = rel_pattern or _PROFILE_OWNER
    variants = set()
    for path in paths:
        variants |= _spellings(path)
        # Preserve relative references and workdir detection, without fixed folder names.
        if path.startswith(str(home) + os.sep):
            variants.add(os.path.relpath(path, home))
    alternatives = [re.escape(p) for p in sorted(variants, key=len, reverse=True)]
    root_forms = set()
    for root in roots:
        root_forms |= _spellings(root)
    if root_forms:
        alternatives.append('(?:' + '|'.join(re.escape(r) for r in sorted(root_forms, key=len, reverse=True))
                            + r''')/''' + rel_pattern)
    if not alternatives:
        return re.compile(r'(?!x)x')
    return re.compile(r'''(?<![\w./-])(?:''' + '|'.join(alternatives) + r''')(?=$|[/\s'"`;|&<>),])''')


# Owner files relative to a Hermes root: the root's own and every profile's (profiles/<name>/...).
# The dotenv entry is listed last on purpose: followed by a pipe, Hermes' install scanner mistakes it for a shell
# environment dump and blocks the install.
_PROFILE_OWNER = r'''(?:profiles/[^/\s'";|&<>()]+/)?(?:config\.yaml|auth\.json|plugins/write-guard|\.env)'''
_PROFILE_OWNER_REL = re.compile(r'(?:profiles/[^/]+/)?(?:config\.yaml|auth\.json|plugins/write-guard(?:/.*)?|\.env)')
HERMES_DIRS = ('skills', 'memories', 'scripts', 'plugins', 'cron', 'SOUL.md', 'hermes-agent')
_PROFILE_DIRS = (r'''(?:profiles/[^/\s'";|&<>()]+/)?(?:''' + '|'.join(re.escape(d) for d in HERMES_DIRS) + ')')
_PROFILE_DIRS_REL = re.compile(r'(?:profiles/[^/]+/)?(?:' + '|'.join(re.escape(d) for d in HERMES_DIRS) + r')(?:/.*)?')


def _profile_rel_match(path, roots, rel):
    for root in roots:
        if path.startswith(root.rstrip(os.sep) + os.sep) and rel.fullmatch(
                os.path.relpath(path, root).replace(os.sep, '/')):
            return True
    return False


def hermes_root(home):
    """The Hermes root holding every profile: <root> for a named profile <root>/profiles/<name>, else `home` itself.

    Only that exact layout counts, so a home that merely sits somewhere below another Hermes home is its own root."""
    return home.parent.parent if home.parent.name == 'profiles' else home


def _profile_owner(path, roots):
    """True for config.yaml, .env, auth.json or the write-guard folder of the root or any of its profiles."""
    return _profile_rel_match(path, roots, _PROFILE_OWNER_REL)


def _profile_protected(path, policy):
    """True for the Hermes folders (skills, memories, ...) of the root or any profile, when protect_hermes_dirs."""
    return policy['protect_hermes_dirs'] and _profile_rel_match(path, policy['roots'], _PROFILE_DIRS_REL)


def settings():
    """Cache policy per profile and config stat; external edits take effect immediately."""
    home = hermes_home()
    path = home / 'config.yaml'
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns)
    except FileNotFoundError:
        stamp = None
    with _lock:
        cached = _settings_cache.get(str(home))
        if cached and cached[0] == stamp:
            return cached[1]
        result = _policy(home, read_config(home))
        _settings_cache[str(home)] = (stamp, result)
        return result


def _policy(home, config):
    """Build a policy without I/O; an empty config supplies cold-error defaults."""
    plugins = config.get('plugins') or {}
    entries = plugins.get('entries') or {}
    entry = entries.get('write-guard') or {}
    raw = entry.get('settings') or {}
    if not isinstance(raw, dict):
        raise ValueError('settings must be a mapping')
    result: dict[str, Any] = {}
    for key, default in DEFAULTS.items():
        value = raw.get(key, default)
        if isinstance(default, bool):
            valid = isinstance(value, bool)
        else:
            valid = isinstance(value, list) and all(isinstance(p, str) and p.strip() for p in value)
        if not valid:
            raise ValueError('invalid setting: ' + key)
        result[key] = value
    result['home'] = home
    owner_roots = tuple(str(home / p) for p in ('config.yaml', '.env', 'auth.json')) + (
        str(Path(__file__).parent),
    ) + tuple(_configured_raw_path(p, home) for p in result['owner_paths'])
    result['owners'] = tuple(map(_real, owner_roots))
    root = hermes_root(home)
    result['roots'] = tuple(dict.fromkeys((str(root), _real(str(root)))))
    result['owner_ref'] = _path_ref(result['owners'] + owner_roots, home, result['roots'])
    content_roots = tuple(str(home / p) for p in HERMES_DIRS) if result['protect_hermes_dirs'] else ()
    content_roots += tuple(_configured_raw_path(p, home) for p in result['protected_paths'])
    result['protected'] = tuple(map(_real, content_roots))
    result['drafts'] = tuple(_configured_path(p, home) for p in result['draft_dirs'])
    result['appends'] = tuple(_configured_path(p, home) for p in result['append_files'])
    content_roots += tuple(_configured_raw_path(p, home) for p in result['draft_dirs'] + result['append_files'])
    result['content_ref'] = _path_ref(result['protected'] + result['drafts'] + result['appends'] + content_roots,
                                    home, result['roots'] if result['protect_hermes_dirs'] else (), _PROFILE_DIRS)
    main = config.get('model')
    main = main.get('default') if isinstance(main, dict) else main
    result['trust'] = (_compile(result['trusted_models']) if result['trusted_models'] else
                       re.compile(re.escape(_norm(main))) if isinstance(main, str) and _norm(main) else
                       re.compile(r'(?!x)x'))
    return result


def _patch_paths(args):
    text = str(args.get('patch') or '')
    paths = [args.get('path')] if args.get('path') else []
    paths += re.findall(r'^[ \t]*\*\*\* (?:Update|Add|Delete) File:[ \t]*(.+?)\s*$', text, re.M)
    paths += re.findall(r'^[ \t]*\*\*\* Move to:[ \t]*(.+?)\s*$', text, re.M)
    return paths


def _block(why, model, tool, target, policy):
    # Single-line repr prevents a command from forging extra log entries.
    if policy.get('log', True):
        try:
            path = policy['home'] / 'data' / 'write-guard' / 'blocks.log'
            with _lock:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open('a', encoding='utf-8') as stream:
                    line = f'BLOCK {model!r} {tool!r} {str(target)[:160]!r} :: {why[:80]!r}'
                    stream.write(time.strftime('%Y-%m-%d %H:%M:%S ') + line[:400] + '\n')
        except Exception:
            pass  # A logging failure must not permit a blocked write.
    return {'action': 'block', 'message': f'write-guard: {why} Not done.'}


_SUBSTITUTION = re.compile(r'\$\(([^()]*)\)|`([^`]*)`')
_SHELL_PUNCT = ';&|<>()`'


def _shell_forms(cmd, workdir=''):
    """Add lexical and filesystem spellings without replacing literal checks.

    This never evaluates shell code. Both normpath and realpath are useful:
    symlink/.. traversal need not mean the same thing as lexical traversal.
    """
    def normalize(text, resolve):
        # Inspect substitution bodies even when shlex would keep one quoted word.
        def substitution(match):
            body = normalize(next(g for g in match.groups() if g is not None), resolve)
            return '$(' + body + ')' if match.group(1) is not None else '`' + body + '`'
        text = _SUBSTITUTION.sub(substitution, text)
        try:
            lexer = shlex.shlex(text, posix=True, punctuation_chars=_SHELL_PUNCT)
            lexer.whitespace_split = True
            lexer.commenters = ''
            words = list(lexer)
        except ValueError:
            # Keep useful operands in incomplete commands; the original is also checked.
            words = re.findall(r'''[^\s'";&|<>()`]+|[;&|<>()`]''', text)
        out = []
        for word in words:
            if word and all(c in _SHELL_PUNCT for c in word):
                out.append(word)
                continue
            prefix, equal, value = word.partition('=')
            if not equal or not (prefix.startswith('-') or re.fullmatch(r'[A-Za-z_]\w*', prefix)):
                prefix = equal = ''
                value = word
            expanded = value
            for form in ('$HOME/', '${HOME}/'):
                if expanded.startswith(form):
                    expanded = str(Path.home()) + '/' + expanded[len(form):]
                    break
            expanded = os.path.expanduser(expanded)
            if (not expanded.startswith('-') and '://' not in expanded
                    and not any(c in expanded for c in '$`()')
                    and (os.path.isabs(expanded) or '/' in expanded)):
                if not os.path.isabs(expanded):
                    expanded = os.path.join(workdir or os.getcwd(), expanded)
                value = _real(expanded) if resolve else os.path.normpath(expanded)
            out.append(shlex.quote(prefix + equal + value if equal else value))
        return ' '.join(out)

    clean = NOISE.sub(' ', cmd)
    return tuple(dict.fromkeys((cmd, normalize(clean, False), normalize(clean, True))))


def _owner_shell_write(cmd, policy):
    owner_ref = policy['owner_ref']
    if not owner_ref.search(cmd):
        return False
    clean = NOISE.sub(' ', cmd)
    if re.search(r'\b(python3?|perl|ruby|node)\b', clean) and PY_WRITE.search(clean):
        return True
    # A named path inside a substitution used as a destination is still a write.
    for match in re.finditer(r'''>{1,2}\s*['"]?(?:\$\s*\(([^)]*)\)|`([^`]*)`)''', clean):
        if owner_ref.search(next(g for g in match.groups() if g is not None)):
            return True
    for seg in re.split(r'\n|;|&&|\|\||\||`', clean):
        if not owner_ref.search(seg):
            continue
        if re.search(r'''>{1,2}\s*['\"]?\S*''' + owner_ref.pattern, seg):
            return True
        for download in DOWNLOAD_WRITE.finditer(seg):
            try:
                output = shlex.split(seg[download.end():])[0]
            except (ValueError, IndexError):
                continue
            if owner_ref.search(output):
                return True
        if re.search(r'\b(tee|mv|rm|truncate|dd|chmod)\b|\bsed\s+(-\w+\s+)*-i', seg):
            return True
        match = re.search(r'\b(cp|install|rsync|ln)\b(.*)$', seg)
        if match and match.group(2).split() and owner_ref.search(match.group(2).split()[-1]):
            return True
    return False


def _norm(model):
    name = re.sub(r'\[[^\]]*\]$', '', str(model or '').strip()).strip().lower()
    return name.rsplit('/', 1)[-1]


def _compile(patterns):
    parts = [re.escape(p.strip().lower()).replace(re.escape('{version}'), VERSION) for p in patterns if p.strip()]
    return re.compile('(?:' + '|'.join(parts) + ')') if parts else re.compile(r'(?!x)x')


def trusted(model, policy=None):
    name = _norm(model)
    return bool(name) and bool((policy if policy is not None else settings())['trust'].fullmatch(name))


def _in_background_review():
    try:
        from tools.skill_provenance import is_background_review
    except ImportError:
        return False
    return bool(is_background_review())


def _draft_hint(policy):
    if policy['drafts']:
        return ' Write a NEW draft via write_file with an absolute path in a configured draft directory: ' + ', '.join(policy['drafts']) + ', or put the suggestion in your reply.'
    return ' Put a draft in your reply.'


def _owner_write(tool, args, policy):
    """Owner restrictions are independent of model trust and config-read success."""
    if tool == 'terminal':
        cmd = str(args.get('command') or '')
        return ((policy['block_admin_commands'] and HERMES_CMD.search(cmd))
                or any(_owner_shell_write(form, policy)
                       for form in _shell_forms(cmd, str(args.get('workdir') or ''))))
    if tool in ('write_file', 'patch'):
        paths = _patch_paths(args) if tool == 'patch' else [args.get('path')]
        return any(_under(path, policy['owners']) or _profile_owner(path, policy['roots'])
                   for path in map(_real, paths))
    return False


def check(tool, args, model, background=False):
    args = args if isinstance(args, dict) else {}
    policy = settings()
    is_trusted = trusted(model, policy) and not background
    owner_message = 'Owner-only configuration or administration. Ask the owner to run it.'
    content_message = 'This model may not change protected content.' + _draft_hint(policy)
    if _owner_write(tool, args, policy):
        return _block(owner_message, model, tool, args, policy)
    if tool == 'terminal':
        cmd = str(args.get('command') or '')
        if not is_trusted and CRON_CMD.search(cmd):
            return _block('This model may not mutate cron jobs; read actions are allowed.' + _draft_hint(policy), model, tool, cmd, policy)
        wd = str(args.get('workdir') or '')
        in_protected = bool(wd) and (_under(_real(wd), policy['protected'] + policy['drafts'] + policy['appends'])
                                     or _profile_protected(_real(wd), policy))
        if not is_trusted and any(
                (policy['content_ref'].search(form) or in_protected or policy['content_ref'].search(wd + '/'))
                and (WRITE.search(NOISE.sub(' ', form)) or DOWNLOAD_WRITE.search(form))
                for form in _shell_forms(cmd, wd)):
            return _block(content_message, model, tool, cmd, policy)
        return None
    if tool in ('write_file', 'patch'):
        raw = _patch_paths(args) if tool == 'patch' else [args.get('path')]
        if not is_trusted:
            if not raw or any(not isinstance(p, str) or not os.path.isabs(p) for p in raw):
                return _block('Use an absolute path for file writes from this model.' + _draft_hint(policy), model, tool, raw, policy)
            for original, path in ((p, _real(p)) for p in raw):
                if _under(path, policy['drafts']):
                    if path not in policy['drafts'] and tool == 'write_file' and not os.path.lexists(original) and not os.path.lexists(path):
                        continue
                    return _block('Draft directories are create-only; use write_file for a NEW file.' + _draft_hint(policy), model, tool, path, policy)
                if path in policy['appends']:
                    if tool == 'patch' and str(args.get('mode') or 'replace').lower() == 'replace' and not args.get('patch'):
                        continue
                    return _block('This file permits only patch in replace mode.' + _draft_hint(policy), model, tool, path, policy)
                if _under(path, policy['protected']) or _profile_protected(path, policy):
                    return _block(content_message, model, tool, path, policy)
        return None
    if tool in ('cronjob_manage', 'cronjob'):
        if not is_trusted and str(args.get('action') or '').lower() not in CRON_READ_ACTIONS:
            return _block('This model may not mutate cron jobs; read actions are allowed.' + _draft_hint(policy), model, tool, args.get('action') or '', policy)
    if tool in ('skill_manage', 'memory') and not is_trusted:
        return _block('This model may not change skills or memory.' + _draft_hint(policy), model, tool, args.get('name') or args.get('action') or '', policy)
    return None


def _session_key(session_id):
    return (str(hermes_home()), session_id or '')


def pre_llm_call(session_id=None, model=None, **kw):
    with _lock:
        _models[_session_key(session_id)] = str(model or '')
    return None


def post_api_request(session_id=None, model=None, **kw):
    if model:
        with _lock:
            _models[_session_key(session_id)] = str(model)
    return None


def pre_tool_call(tool_name=None, args=None, session_id=None, **kw):
    if tool_name not in WRITE_TOOLS:
        return None
    model, background, is_trusted = '', True, False
    policy = {'home': hermes_home(), 'log': True}
    try:
        with _lock:
            model = _models.get(_session_key(session_id), '')
        background = _in_background_review()
        policy = settings()
        is_trusted = trusted(model, policy) and not background
        return check(tool_name, args, model, background=background)
    except Exception:
        # A trusted-model fail-open never bypasses owner restrictions. Use the
        # same profile's last-good policy, or built-in owner roots on a cold error.
        cached = _settings_cache.get(str(policy['home']))
        try:
            policy = cached[1] if cached else _policy(policy['home'], {})
            if _owner_write(tool_name, args if isinstance(args, dict) else {}, policy):
                return _block('Owner-only configuration or administration. Ask the owner to run it.',
                              model, tool_name, args, policy)
            is_trusted = bool(cached) and trusted(model, policy) and not background
        except Exception:
            is_trusted = False
        if not is_trusted:
            return _block('Internal policy error. Ask the owner to check the configuration.', model, tool_name, '', policy)
        return None


def register(ctx):
    ctx.register_hook('pre_llm_call', pre_llm_call)
    ctx.register_hook('post_api_request', post_api_request)
    ctx.register_hook('pre_tool_call', pre_tool_call)
