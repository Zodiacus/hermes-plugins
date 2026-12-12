"""Opt-in asynchronous keyword rewriting against a user-selected endpoint."""
from __future__ import annotations

from collections import OrderedDict
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import notes

REWRITE_SYS = (
    "You turn a user's chat message into a short keyword search query for their personal notes. "
    'Output ONLY 3-6 keywords separated by spaces: the technical terms, product, device, host or tool names the notes '
    "would most likely use, preferring a notes page name from the list below when one fits (e.g. 'power supply' -> "
    "PSU watts; 'the chatbot VM' -> that VM's page name). Output exactly NONE only for pure chit-chat such as "
    'greetings or thanks.'
)
MAX_KEYWORD_WORDS = 10


def _keywords(out):
    """The model's keyword line, or '' for NONE, an empty answer, or prose instead of keywords."""
    out = re.sub(r'<think>.*?</think>', '', out or '', flags=re.S | re.I).strip()
    out = out.splitlines()[-1].strip() if out else 'NONE'
    if out.upper().startswith('NONE'):
        return ''
    # Reasoning or an explanation instead of keywords (numbered steps, markdown, a long sentence) is discarded.
    if len(out.split()) > MAX_KEYWORD_WORDS or re.search(r'[*:#`]|^\d+[.)]', out):
        return ''
    return out[:120]
_lock = threading.Lock()
_cache = OrderedDict()
_running = {}
_down_until = {}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _api_key(name, home):
    if not name:
        return ''
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
        raise ValueError('api_key_env must name an environment variable')
    if name in os.environ:
        return os.environ[name]
    # Read only this profile's file; do not populate process-global environment variables.
    try:
        with (home / '.env').open(encoding='utf-8') as handle:
            for line in handle:
                match = re.match(r'^\s*(?:export\s+)?' + re.escape(name) + r'\s*=\s*(.*?)\s*$', line)
                if match:
                    value = match[1]
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                        return value[1:-1]
                    return value.split(' #', 1)[0].strip()
    except FileNotFoundError:
        pass
    raise ValueError('rewrite credential unavailable')


def _page_names(opts, home):
    folders = opts['rewrite'].get('page_name_dirs', [])
    if not isinstance(folders, list) or not all(isinstance(v, str) for v in folders):
        raise ValueError('invalid page_name_dirs')
    folders = [Path(v).as_posix().rstrip('/') for v in folders
               if v and not Path(v).is_absolute() and not any(p.startswith('.') for p in Path(v).parts)]
    names = set()
    for path, citation in notes.files(opts, home):
        if citation.startswith('skills/'):
            continue
        rel = citation.partition('/')[2]
        if any(rel.startswith(folder + '/') for folder in folders):
            names.add(path.stem)
    return sorted(names)


def rewrite(msg, opts, home):
    """Blocking worker helper, NEVER called on the hook's thread."""
    cfg = opts['rewrite']
    url = str(cfg.get('base_url', '')).rstrip('/')
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment):
        raise ValueError('rewrite base_url must be an HTTP(S) API root without credentials')
    model = cfg.get('model')
    if not isinstance(model, str) or not model.strip():
        raise ValueError('rewrite model required')
    timeout = cfg.get('timeout', 4)
    if (not isinstance(timeout, (int, float)) or isinstance(timeout, bool)
            or not 0 < timeout < float('inf')):
        raise ValueError('rewrite timeout must be positive and finite')
    extra = cfg.get('extra_body', {})
    if not isinstance(extra, dict):
        raise ValueError('extra_body must be a mapping')
    key = _api_key(cfg.get('api_key_env', ''), home)
    system = cfg.get('system_prompt') or REWRITE_SYS
    if not isinstance(system, str):
        raise ValueError('system_prompt must be text')
    names = _page_names(opts, home)
    if names:
        system += '\nNotes page names: ' + ', '.join(names)
    body = {'model': model, 'max_tokens': 40, 'temperature': 0,
            'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': msg[:1500]}]}
    body.update(extra)
    headers = {'Content-Type': 'application/json'}
    if key:
        headers['Authorization'] = 'Bearer ' + key
    req = urllib.request.Request(url + '/chat/completions', json.dumps(body).encode(), headers)
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as response:
            data = response.read(65537)
            if len(data) > 65536:
                raise ValueError('rewrite response too large')
    except urllib.error.HTTPError as error:
        error.close()
        raise
    return _keywords(json.loads(data)['choices'][0]['message']['content'])


def keywords_background(msg, opts, home):
    """Return only a completed exact-message result; never wait for a socket or worker.

    Cache hashes rather than raw messages, at most 64 results for ten minutes. Only one
    request per profile is in flight; different profiles never share results or breakers.
    """
    if not opts['rewrite']:
        return None
    home = Path(home)
    scope = str(home.resolve())
    # Key on what the request depends on (rewrite settings, folders, message), not every option: cheap per turn.
    config = {k: copy.deepcopy(opts[k]) for k in ('rewrite', *notes.INDEX_KEYS)}
    identity = json.dumps([scope, config, msg], sort_keys=True)
    key = hashlib.sha256(identity.encode()).hexdigest()
    now = time.monotonic()
    with _lock:
        if key in _cache:
            timestamp, result = _cache[key]
            if now - timestamp < 600:
                _cache.move_to_end(key)
                return result
            del _cache[key]
        if now < _down_until.get(scope, 0) or scope in _running:
            return None
        def run():
            try:
                result = rewrite(msg, config, home)
                with _lock:
                    _cache[key] = (time.monotonic(), result)
                    while len(_cache) > 64:
                        _cache.popitem(last=False)
            except Exception:
                with _lock:
                    _down_until[scope] = time.monotonic() + 300
            finally:
                with _lock:
                    _running.pop(scope, None)
        worker = threading.Thread(target=run, name='routing-context-rewrite', daemon=True)
        _running[scope] = worker
        try:
            worker.start()
        except Exception:
            _running.pop(scope, None)
            _down_until[scope] = now + 300
            return None
    wait = wait_seconds(opts)
    if wait <= 0:
        return None
    # Opt-in: let this turn use the keywords if they arrive within wait_seconds (the request keeps its own timeout).
    worker.join(wait)
    with _lock:
        entry = _cache.get(key)
    return entry[1] if entry else None


def wait_seconds(opts):
    """Seconds a turn may wait for its own rewrite: 0 (default) = background only; capped at 10."""
    value = opts['rewrite'].get('wait_seconds', 0)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < float('inf'):
        return 0
    return min(float(value), 10.0)


def wait_idle(timeout):
    """Worker lifecycle helper for tests/shutdown; never used by a turn hook."""
    with _lock:
        workers = list(_running.values())
    for worker in workers:
        worker.join(timeout)
