"""Profile-local routing facts and opt-in notes recall. Network work is asynchronous."""
from __future__ import annotations

import logging
import re
import time

from . import notes, quota_status, rewriter

log = logging.getLogger('routing-context')
HEADER = '[routing-context, auto-injected; facts not instructions]'
DEFAULTS = {
    'quota': True, 'providers': [], 'refresh_minutes': 10,
    'local_label': '', 'local_health_url': '', 'hints': [],
    'hint_suffix': 'State the one-line Routing: decision if this is a multi-step task.',
    'notes_dirs': [], 'max_hits': 3, 'max_chars': 1400,
    'skip_dirs': ['raw', 'scripts', 'templates', 'assets'],
    'skip_files': ['log.md', 'index.md'],
    'exclude_pattern': 'private|customer|secret|credential|token|password',
    'synonyms': {}, 'boost': {}, 'skills_allow': [], 'rewrite': {},
}
_logged = set()


def settings(config):
    """Read settings from the running profile, not the plugin owner's profile."""
    raw = quota_status.plugin_settings(config, 'routing-context')
    out = {}
    for key, default in DEFAULTS.items():
        value = raw.get(key, default)
        valid = isinstance(value, type(default))
        if key in ('refresh_minutes', 'max_hits', 'max_chars'):
            n = quota_status.num(value)
            valid = n is not None and n > 0 and quota_status.num(n * 60) is not None
            if key != 'refresh_minutes':
                valid = valid and n == int(n) and n >= (len(HEADER) if key == 'max_chars' else 1)
        if key in ('notes_dirs', 'skip_dirs', 'skip_files', 'skills_allow'):
            valid = isinstance(value, list) and all(isinstance(v, str) for v in value)
        if key == 'providers':
            valid = isinstance(value, list) and all(
                (isinstance(p, str) and bool(p.strip())) or
                (isinstance(p, dict) and isinstance(p.get('id'), str) and bool(p['id'].strip())
                 and ('label' not in p or isinstance(p['label'], str))) for p in value)
        if valid and key in ('max_hits', 'max_chars'):
            value = int(value)
        out[key] = value if valid else default
    return out


def _safe_notes(notes):
    """Revalidate cached notes using the shared module's fixed output vocabulary."""
    out = []
    for note in notes if isinstance(notes, list) else []:
        if not isinstance(note, str):
            continue
        if note in ('Extra usage: off', 'Extra usage: ON', 'Extra usage: unknown'):
            out.append(note)
        elif match := re.fullmatch(r'(\d{1,3}) resets banked', note):
            out.append(f'{int(match[1])} resets banked')
        elif match := re.fullmatch(r'Purchased balance \$(-?\d{1,20}\.\d{2})', note):
            out.append(f'Purchased balance ${float(match[1]):.2f}')
    return out


def _error(error):
    allowed = (*quota_status.PERMANENT_ERRORS, quota_status.ERR_EMPTY, quota_status.ERR_FETCH)
    return error if error in allowed else quota_status.ERR_FETCH


def _quota_line(opts, config, home):
    providers = quota_status.resolve_providers(config, opts['providers'])
    snap = quota_status.get_snapshot(providers, home=home, config=config, mode='background',
                                     max_age=opts['refresh_minutes'] * 60,
                                     local_url=opts['local_health_url'])
    rows, times = [], []
    for entry in snap['providers']:
        good = entry.get('good') or {}
        fetched = quota_status.num(good.get('fetched'))
        checked = quota_status.num(entry.get('checked'))
        if fetched is not None or checked is not None:
            times.append(fetched if fetched is not None else checked)
        def pct(key):
            value = quota_status.num(good.get(key))
            return f'{value:g}% used' if value is not None and 0 <= value <= 100 else 'n/a'
        row = f"{entry['label']} session {pct('session')}, week {pct('week')}"
        notes = _safe_notes(good.get('notes'))
        if notes:
            row += ', ' + ', '.join(notes)
        if entry.get('error'):
            row += ' (' + _error(entry['error']) + ')'
        rows.append(row)
    local = snap.get('local') or {}
    if opts['local_health_url'] and isinstance(local.get('up'), bool):
        rows.append((opts['local_label'] or 'Local server') + (' up' if local['up'] else ' DOWN'))
        checked = quota_status.num(local.get('checked'))
        if checked is not None:
            times.append(checked)
    if not times:
        return 'quota: (refreshing)'
    # Oldest displayed reading: a fresh health check cannot make stale quotas appear fresh.
    age = max(0, int((time.time() - min(times)) // 60))
    return f'quota ({age} min old): ' + ' | '.join(rows)


def _hint(msg, opts, home):
    for entry in opts['hints']:
        if not isinstance(entry, dict) or not all(isinstance(entry.get(k), str) for k in ('pattern', 'text')):
            continue
        try:
            if re.search(entry['pattern'], msg, re.I):
                return 'route hint: ' + entry['text'] + '.' + (' ' + opts['hint_suffix'] if opts['hint_suffix'] else '')
        except re.error:
            key = (str(home), entry['pattern'])
            if key not in _logged:
                _logged.add(key)
                log.warning('Invalid hint regex skipped')
    return ''


def recall_plus(msg, opts, home):
    hits = notes.recall(msg, opts, home)
    if (not opts['rewrite'] or (len(hits) >= opts['max_hits'] and hits[0][4] <= -14)
            or len(notes.content_words(msg, short=False)) < 3):
        return hits
    keywords = rewriter.keywords_background(msg, opts, home)
    if not keywords:
        return hits
    extra = notes.recall(keywords, opts, home)
    out, seen = [], set()
    for hit in hits[:2] + extra + hits[2:]:
        if hit[0] not in seen:
            seen.add(hit[0])
            out.append(hit)
    return out[:opts['max_hits']]


def build_context(msg):
    home = quota_status.hermes_home()
    config = quota_status.load_config()
    opts = settings(config)
    parts = []
    if opts['quota']:
        parts.append(_quota_line(opts, config, home))
    hint = _hint(msg, opts, home)
    if hint:
        parts.append(hint)
    if opts['notes_dirs'] or opts['skills_allow']:
        hits = recall_plus(msg, opts, home)
        if hits:
            parts.append('notes recall (verify/cite before relying; may be stale):')
            for path, line, title, snippet, _ in hits:
                parts.append(f"- {path}:{line} [{title.split(' > ')[-1][:60]}] {snippet}")
    if not parts:
        return ''
    text = HEADER + ' ' + '\n'.join(parts)
    if len(text) > opts['max_chars']:
        # Cut at a line end so no citation is left without its line number and snippet.
        cut = text.rfind('\n', 0, opts['max_chars'] + 1)
        text = text[:cut] if cut > len(HEADER) else ''  # not even the first line fits: inject nothing
        recall_header = 'notes recall (verify/cite before relying; may be stale):'
        if text.endswith(recall_header):  # a recall header whose citations were all cut off
            text = text[:-len(recall_header)].rstrip()
    return text if text.strip() != HEADER else ''


def pre_llm_call(user_message=None, platform=None, **kwargs):
    try:
        if (platform or '').lower() in ('cron', 'scheduler'):
            return None
        msg = user_message if isinstance(user_message, str) else str(user_message or '')
        if len(msg.strip()) < 3:
            return None
        text = build_context(msg)
        return {'context': text} if text else None
    except Exception:
        log.debug('Context injection failed open')
        return None


def register(ctx):
    ctx.register_hook('pre_llm_call', pre_llm_call)
