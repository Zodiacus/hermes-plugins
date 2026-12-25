"""Subscription quota admission and checkpoint guard for Hermes."""
from __future__ import annotations

import json
from contextlib import closing
import sqlite3
import threading
import time

from hermes_cli.config import load_config_readonly
from sqlite_support import read_only_db_uri
from . import quota_status

ACTIVE_AGE, RESERVE_AGE, ROTATE_BYTES = 600, 180, 5_000_000
MAX_SESSIONS = 2000  # remembered session identities per process (oldest dropped first)

EXEMPT = {'oneshot', 'cron', 'scheduler'}
FAMILIES = quota_status.FAMILIES  # subscriptions whose quota can be read: Claude, Codex, Ollama
# Per subscription: delegate = refuse new subagents at this % used; stop = stop running subagents and warn
# the chat once at this %; strict = refuse new subagents while no fresh reading exists. Not listed = no limits.
# Use the session window, or the week for Codex plans without a session window.
LIMIT_DEFAULTS = {
    'Claude': {'delegate': 70.0, 'stop': 85.0, 'strict': True},
    'Codex': {'delegate': 70.0, 'stop': 70.0, 'strict': False},
}
OFF_WORDS = {'off', 'none', 'null', 'false', 'no', 'disabled', ''}
DEFAULTS = {
    'limits': None, 'one_claude_worker': True, 'require_option': True,
    'max_age_minutes': 20, 'refresh_minutes': 10, 'ledger': True, 'providers': [],
}
_lock = threading.RLock()
_get_config = lambda key, default=None: default
_settings_cache = {}
_sessions, _warned, _logged = {}, set(), set()


def session_key(sid):
    return (str(quota_status.hermes_home()), sid)


def log_once(key, message):
    with _lock:
        if key in _logged:
            return
        _logged.add(key)
    log(message)


def _is_off(value):
    return value is None or value is False or (isinstance(value, str) and value.strip().lower() in OFF_WORDS)


def _percent(value):
    """A limit as a float in 0..100, or None when invalid. Numeric strings count (a setting may be stored as one)."""
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    number = quota_status.num(value)
    return number if number is not None and 0 <= number <= 100 else None


def parse_limits(raw, home=''):
    """The `limits` setting merged over LIMIT_DEFAULTS, per subscription and per field.

    {Codex: off} removes Codex; {Ollama: {delegate: 80}} adds Ollama with only an admission limit;
    {Claude: {stop: 90}} changes one field and keeps the other defaults. Subscription names are case-insensitive.
    Invalid parts are logged once and ignored, so the default for that part stays in force.
    """
    limits = {name: dict(entry) for name, entry in LIMIT_DEFAULTS.items()}
    if raw is None:
        return limits
    if not isinstance(raw, dict):
        log_once(('limits-shape', home), 'WARN invalid setting limits (expected a mapping); using defaults')
        return limits
    for key, value in raw.items():
        name = next((f for f in FAMILIES if isinstance(key, str) and key.strip().lower() == f.lower()), None)
        if name is None:
            log_once(('limits-key', home, str(key)), f'WARN limits: unknown subscription {str(key)[:40]!r} ignored '
                     f'(known: {", ".join(FAMILIES)})')
            continue
        if _is_off(value):
            limits.pop(name, None)
            continue
        if not isinstance(value, dict):
            log_once(('limits-entry', home, name), f'WARN limits.{name}: expected a mapping or off; using defaults')
            continue
        entry = dict(limits.get(name) or {'delegate': None, 'stop': None, 'strict': False})
        for field, item in value.items():
            if field in ('delegate', 'stop'):
                if _is_off(item):
                    entry[field] = None
                elif _percent(item) is not None:
                    entry[field] = _percent(item)
                else:
                    log_once(('limits-field', home, name, field),
                             f'WARN limits.{name}.{field}: expected 0-100 or off; using default')
            elif field == 'strict' and isinstance(item, bool):
                entry['strict'] = item
            else:
                log_once(('limits-field', home, name, str(field)),
                         f'WARN limits.{name}.{str(field)[:40]}: invalid or unknown field ignored')
        limits[name] = entry
    return limits


def settings():
    """ctx settings are profile-keyed and cached for 30 seconds; tool hot paths stay cheap."""
    home, now = str(quota_status.hermes_home()), time.monotonic()
    cached = _settings_cache.get(home)
    if cached and 0 <= now - cached[0] < 30:
        return cached[1]
    with _lock:
        cached = _settings_cache.get(home)
        if cached and 0 <= now - cached[0] < 30:
            return cached[1]
        result = {}
        for key, default in DEFAULTS.items():
            try:
                value = _get_config(key, default)
                if key == 'limits':
                    value = parse_limits(value, home)
                    valid = True
                elif isinstance(default, bool):
                    valid = isinstance(value, bool)
                elif key == 'providers':
                    valid = isinstance(value, list) and all(
                        (isinstance(p, str) and bool(p.strip())) or
                        (isinstance(p, dict) and isinstance(p.get('id'), str) and bool(p['id'].strip())
                         and ('label' not in p or isinstance(p['label'], str))) for p in value)
                else:
                    number = quota_status.num(value)
                    valid = number is not None and number > 0 and quota_status.num(number * 60) is not None
                if not valid:
                    raise ValueError('invalid setting')
            except Exception:
                value = parse_limits(None) if key == 'limits' else default
                log_once(('invalid-setting', home, key), 'WARN invalid setting ' + key + '; using default')
            result[key] = value
        _settings_cache[home] = (now, result)
        return result


def read_config():
    config = load_config_readonly()
    # Hermes deliberately returns a dict with read_error on a failed parse, including LKG fallbacks.
    if not isinstance(config, dict) or getattr(config, 'read_error', None) is not None:
        raise ValueError('configuration unavailable')
    return config


def tracked(providers, kind):
    if any(p['family'] == kind for p in providers):
        return True
    log_once(('untracked', str(quota_status.hermes_home()), kind),
             'WARN no tracked ' + kind + ' provider; its limits are not applied')
    return False


def out_dir():
    return quota_status.hermes_home() / 'data' / 'quota-guard'


def log(message):
    try:
        path = out_dir()
        path.mkdir(parents=True, exist_ok=True)
        with (path / 'guard.log').open('a', encoding='utf-8') as handle:
            handle.write(f'{time.time():.3f} {message}\n')
    except Exception:
        pass


def block(message, sid):
    message = 'quota-guard: ' + message
    log(f'BLOCK session={str(sid)[:80]} {message}')
    return {'action': 'block', 'message': message}


def never_readable(entry):
    return not entry.get('good') and entry.get('error') in quota_status.PERMANENT_ERRORS


def scoped(snapshot, kind, provider=''):
    """The snapshot entries that decide for a route: the route's own provider when it is tracked (two Claude logins
    can have different usage), else every tracked provider of the family (e.g. a custom endpoint serving claude-*)."""
    entries = [e for e in snapshot['providers'] if e['family'] == kind]
    own = [e for e in entries if e['id'] == quota_status.canonical_id(provider)]
    return own or entries


def quota_value(entry):
    """(percent used, message suffix); only Codex without a session window can use the week."""
    good = entry.get('good') if isinstance(entry.get('good'), dict) else {}
    week = quota_status.num(good.get('week'))
    if (entry.get('family') == 'Codex' and good.get('session') is None and not good.get('session_resets')
            and week is not None and 0 <= week <= 100):
        return week, ' weekly quota'
    return quota_status.num(good.get('session')), ''


def reading(entries, max_age):
    """(highest fresh % used, whether every readable entry had a fresh reading, message suffix).
    Entries that can never be read (a login without quota windows) are skipped, see unavailable()."""
    values, complete = [], True
    for entry in entries:
        if never_readable(entry):
            continue
        good = entry.get('good')
        fetched = quota_status.num(good.get('fetched')) if isinstance(good, dict) else None
        used, window = quota_value(entry)
        if (fetched is None or not 0 <= time.time() - fetched <= max_age
                or used is None or not 0 <= used <= 100):
            complete = False
            continue
        values.append((used, window))
    used, window = max(values) if values else (None, '')
    return used, complete, window


def unavailable(entries):
    """True when every entry has never returned quota data and its last check said it never will (an Anthropic
    API-key login has no session windows; no login or no Ollama API key). Such a route cannot be guarded, and
    refusing it would be permanent. A failed or not-yet-run check is NOT this case: strict limits still refuse."""
    return bool(entries) and all(never_readable(e) for e in entries)


def failed_recently(entries, seconds):
    """True when an entry was checked within `seconds` and that check gave no usable reading (it failed, or returned
    no valid quota percentage). A successful check sets good.fetched to its own time."""
    now = time.time()
    for e in entries:
        checked = quota_status.num(e.get('checked'))
        if never_readable(e) or checked is None or not 0 <= now - checked <= seconds:
            continue
        good = e.get('good') if isinstance(e.get('good'), dict) else {}
        used, _ = quota_value(e)
        fetched = quota_status.num(good.get('fetched'))
        if e.get('error') or used is None or not 0 <= used <= 100 or fetched is None or fetched < checked - 1:
            return True
    return False


def unreadable_hint(kind, entries):
    if kind == 'Ollama':
        return 'check OLLAMA_API_KEY'
    return 'check `hermes usage --provider ' + ', '.join(e['id'] for e in entries) + '`'


def parent_route(sid):
    state = _sessions.get(session_key(sid), {})
    return state.get('provider', ''), state.get('model', '')


NATIVE_SDK = {'bedrock', 'vertex', 'google', 'google-genai'}


def resolve_route(route, parent_provider, parent_model):
    """(provider, model) a child uses for a route block (the `delegation` section or a model_map option), following
    Hermes' delegation rules: base_url without a named provider (or with its own api_key) is a direct custom endpoint;
    a named provider is used as given; neither means the child keeps the parent's provider. A missing model keeps
    the parent's model."""
    text = lambda key: str(route.get(key) or '').strip()
    provider, base_url, model = text('provider'), text('base_url'), text('model')
    has_own_key = bool(text('api_key'))
    model = model or parent_model
    name = provider.lower()
    if base_url and name not in NATIVE_SDK and (name in ('', 'custom', 'auto') or has_own_key):
        return 'custom', model
    return (provider or parent_provider), model


def child_routes(config, args, sid, opts):
    """[(family, provider)] for each task, or a refusal."""
    delegation = config.get('delegation') or {}
    if not isinstance(delegation, dict):
        raise ValueError('invalid delegation configuration')
    backend = delegation.get('backend') or 'default'
    tasks = args.get('tasks') or [args]
    if not isinstance(tasks, list) or any(not isinstance(t, dict) for t in tasks):
        raise ValueError('invalid tasks')
    parent_provider, parent_model = parent_route(sid)

    def classify(route):
        provider, model = resolve_route(route, parent_provider, parent_model)
        return quota_status.family(provider, model), provider

    if backend == 'default':
        return [classify(delegation)] * len(tasks), None
    if backend != 'model_map':
        log_once('unknown-backend', 'WARN cannot classify delegation backend; allowing delegation')
        return [], None
    model_map = delegation.get('backends', {}).get('model_map', {})
    options = model_map.get('options')
    if not isinstance(options, list) or not options:
        raise ValueError('invalid route table')
    routes = {}
    for route in options:
        if (not isinstance(route, dict) or not isinstance(route.get('name'), str) or not route['name']
                or route['name'] in routes
                or any(route.get(k) is not None and not isinstance(route[k], str) for k in ('provider', 'base_url', 'model'))):
            raise ValueError('invalid route')
        routes[route['name']] = route
    found = []
    for task in tasks:
        option = task.get('option')
        if not option:
            if opts['require_option']:
                return [], block('pick an explicit option for every task.', sid)
            option = model_map.get('default')
            if not option:
                found.append(classify({}))
                continue
        route = routes.get(option)
        if route is None:
            return [], block('unknown option; pick a configured route.', sid)
        found.append(classify(route))
    return found, None


def observed_providers(opts, *providers):
    """Providers seen at runtime join automatic tracking (a /model switch need not be in the saved config).
    An explicit `providers` setting is used exactly as given."""
    return () if opts['providers'] else tuple(p for p in providers if p)


def delegate(args, sid):
    config = read_config()  # Always fresh: a removed option must never approve a spawn.
    opts = settings()
    routes, refusal = child_routes(config, args, sid, opts)
    if refusal:
        return refusal
    kinds = [kind for kind, _ in routes]
    parent_provider, _ = parent_route(sid)
    providers = quota_status.resolve_providers(config, opts['providers'],
                                               observed_providers(opts, parent_provider, *(p for _, p in routes)))
    limits = opts['limits']
    if opts['one_claude_worker'] and kinds.count('Claude') > 1:
        return block('at most ONE Claude task per call.', sid)
    checks = []
    for kind, provider in dict.fromkeys(routes):
        rule = limits.get(kind) or {}
        if kind and (rule.get('delegate') is not None or rule.get('strict')) and tracked(providers, kind):
            checks.append((kind, provider, rule))
    if checks:
        snap = quota_status.get_snapshot(providers, config=config, mode='cache')
        for kind, provider, rule in checks:
            entries = scoped(snap, kind, provider)
            if unavailable(entries):
                log_once(('unavailable', str(quota_status.hermes_home()), kind, provider),
                         f'WARN {kind} returned no quota data; its limits are not applied')
                continue
            used, complete, window = reading(entries, opts['max_age_minutes'] * 60)
            # A known reading at or over the limit refuses, even if another reading of the family is missing.
            if used is not None and rule.get('delegate') is not None and used >= rule['delegate']:
                return block(f'{kind}{window} at {used:g}% -- delegation refused.', sid)
            if complete:
                continue
            failed = failed_recently(entries, 120)
            if not failed:  # after a failed check, re-check at most every 2 minutes however often agents retry
                quota_status.get_snapshot(providers, config=config, mode='background', max_age=0, force=True)
            if rule.get('strict'):
                if failed:
                    return block(f'{kind} quota could not be read ({unreadable_hint(kind, entries)}); '
                                 f'use a non-{kind} route or ask the user.', sid)
                return block(f'{kind} quota reading is being refreshed; try again in a minute, '
                             f'use a non-{kind} route, or ask the user.', sid)
            log(f'WARN {kind} quota reading missing/stale; allowing delegation')
    if 'Claude' in kinds and opts['one_claude_worker']:
        return admit_claude(sid)
    return None


def admit_claude(sid):
    """Profile-wide, cross-process check-and-reserve; never opens a writable DB.

    The lifecycle API only knows its process' handles. SessionRepository listings do not expose an
    unbounded read-only active-worker query. Retain the narrow SQL fallback until such an API exists.
    """
    out = out_dir()
    with _lock, quota_status._file_lock(out / 'admission.lock', blocking=True) as held:
        if not held:
            raise TimeoutError('admission lock unavailable')
        reservation = out / 'claude-admission.json'
        try:
            last = quota_status.num(json.loads(reservation.read_text(encoding='utf-8')).get('ts'))
            if last is None:
                raise ValueError('invalid reservation timestamp')
        except FileNotFoundError:
            last = 0
        if 0 <= time.time() - last < RESERVE_AGE:
            return block('another Claude worker was admitted in the last few minutes.', sid)
        with closing(sqlite3.connect(read_only_db_uri(quota_status.hermes_home() / 'state.db'),
                                     uri=True, timeout=0.02)) as con:
            rows = con.execute("SELECT billing_provider, model FROM sessions WHERE source='subagent' "
                               'AND ended_at IS NULL AND last_activity_at >= ?', (time.time() - ACTIVE_AGE,))
            if any(quota_status.family(p or '', m or '') == 'Claude' for p, m in rows):
                return block('a Claude subagent is already running.', sid)
        reservation.write_text(json.dumps({'ts': time.time()}), encoding='utf-8')
    return None


def subagent_stop(state, sid):
    if state.get('platform') != 'subagent':
        return None
    kind = quota_status.family(state.get('provider', ''), state.get('model', ''))
    if not kind:
        return None
    opts = settings()
    stop = (opts['limits'].get(kind) or {}).get('stop')
    if stop is None:
        return None
    config = state.get('config', {})
    providers = quota_status.resolve_providers(config, opts['providers'],
                                               observed_providers(opts, state.get('provider', '')))
    if not tracked(providers, kind):
        return None
    snap = quota_status.get_snapshot(providers, config=config, mode='cache')
    # Running work stops only on a known reading at the limit; missing readings never stop it.
    used, _, window = reading(scoped(snap, kind, state.get('provider', '')), opts['max_age_minutes'] * 60)
    if used is not None and used >= stop:
        return block(f'{kind}{window} at {used:g}% -- write your checkpoint/progress into your final answer now '
                     'and stop.', sid)
    return None


def pre_tool_call(tool_name=None, args=None, session_id='', **kw):
    state = _sessions.get(session_key(session_id), {})
    if state.get('platform') in EXEMPT:
        return None
    args = args or {}
    if tool_name == 'delegate_task':
        if (args.get('action') or 'spawn') != 'spawn':
            return None  # Control actions remain available even to a stopped worker.
        try:
            return subagent_stop(state, session_id) or delegate(args, session_id)
        except Exception:
            log('ERROR delegate admission check failed')
            return block('admission check failed, delegation refused (see '
                         f'{out_dir() / "guard.log"}).', session_id)
    try:
        return subagent_stop(state, session_id)
    except Exception:
        log('ERROR subagent quota stop failed; allowing running work')
    return None


def remember(key, platform, model, provider=None):
    """Record a session's platform and route; returns the stored state dict.

    pre_llm_call carries no provider, so the provider reported by the last post_api_request is kept while the model
    is unchanged (a model switch may mean a provider switch, so then it is dropped until the next API request)."""
    with _lock:
        old = _sessions.pop(key, None) or {}
        state = {'platform': platform, 'model': model or ''}
        if provider:
            state['provider'] = provider
        elif old.get('provider') and old.get('model') == state['model']:
            state['provider'] = old['provider']
        if 'config' in old:
            state['config'] = old['config']
        _sessions[key] = state
        while len(_sessions) > MAX_SESSIONS:
            gone = next(iter(_sessions))
            _sessions.pop(gone, None)
            _warned.discard(gone)
        return state


def pre_llm_call(session_id='', platform='', model='', **kw):
    key = session_key(session_id)
    platform = (platform or '').lower()
    state = remember(key, platform, model)  # Capture identity even if config/snapshot reads fail.
    if platform in EXEMPT:
        return None
    try:
        opts, config = settings(), read_config()
        provider = state.get('provider', '')
        providers = quota_status.resolve_providers(config, opts['providers'], observed_providers(opts, provider))
        state['config'] = config
        snap = quota_status.get_snapshot(providers, config=config, mode='background',
                                          max_age=opts['refresh_minutes'] * 60)
        if platform == 'subagent':
            return None
        kind = quota_status.family(provider, model)
        stop = (opts['limits'].get(kind) or {}).get('stop') if kind else None
        if stop is None or not tracked(providers, kind):
            return None
        used, _, window = reading(scoped(snap, kind, provider), opts['max_age_minutes'] * 60)
        with _lock:
            if session_id and used is not None and used >= stop and key not in _warned:
                _warned.add(key)
                return {'context': f'quota-guard: {kind}{window} at {used:g}% -- quota is high; '
                        f'checkpoint progress and avoid further {kind} delegation.'}
    except Exception:
        log('ERROR pre_llm_call quota check failed')
    return None


def post_api_request(session_id='', platform='', provider='', model='', usage=None, **kw):
    try:
        platform = (platform or '').lower()
        if isinstance(provider, str) and provider:
            key = session_key(session_id)
            state = _sessions.get(key) or {}
            remember(key, platform or state.get('platform', ''), model or state.get('model', ''), provider)
    except Exception:
        log('ERROR post_api_request route capture failed')
    try:
        if platform in EXEMPT or not settings()['ledger']:
            return None
        usage = usage if isinstance(usage, dict) else {}
        # Only hook metadata and finite token counters, never prompts, responses or error text.
        text = lambda value: value[:512] if isinstance(value, str) else ''
        row = dict(ts=time.time(), session_id=text(session_id), platform=text(platform),
                   provider=text(provider), model=text(model))
        for target, source in [('input', 'input_tokens'), ('output', 'output_tokens'),
                               ('cache_read', 'cache_read_tokens'), ('cache_write', 'cache_write_tokens')]:
            value = quota_status.num(usage.get(source))
            row[target] = value if value is not None and value >= 0 else None
        line = json.dumps(row, allow_nan=False) + '\n'
        out = out_dir()
        with _lock, quota_status._file_lock(out / 'ledger.lock', blocking=True) as held:
            if not held:
                raise TimeoutError('ledger lock unavailable')
            ledger = out / 'ledger.jsonl'
            if ledger.exists() and ledger.stat().st_size + len(line.encode('utf-8')) >= ROTATE_BYTES:
                ledger.replace(out / 'ledger.jsonl.1')
            with ledger.open('a', encoding='utf-8') as handle:
                handle.write(line)
    except Exception:
        log('ERROR post_api_request ledger write failed')
    return None


def register(ctx):
    global _get_config
    _get_config = ctx.get_config
    _settings_cache.clear()
    for fn in (pre_tool_call, pre_llm_call, post_api_request):
        ctx.register_hook(fn.__name__, fn)
