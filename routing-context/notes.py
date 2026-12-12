"""Local, heading-aware FTS5 notes index; no network or credentials."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import hashlib
import re
import sqlite3
import stat
import threading
import time

STOP = set('''a an the and or but if then so to of in on at by for with from as is are was were be been
it its this that these those i you we he she they me my your our his her their what which who how why
when where can could would should will do does did done have has had not no yes please just also about
into over under more most some any all there here than too very get got make made let lets ok okay
sure want need think know like one two use using now still again thanks thank great good nice cool awesome what's whats'''.split())
SHORT_OK = {'ip', 'vm', 'os', 'ai', 'pc'}
INDEX_KEYS = ('notes_dirs', 'skills_allow', 'skip_dirs', 'skip_files', 'exclude_pattern')


def _regular(path):
    """A regular file, not a symlink, FIFO, socket or device (opening a FIFO would hang the turn)."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _walk(base, label, opts, exclude, allowed=None):
    if not base.is_dir() or base.is_symlink():
        return
    # Walk the real folder; every file must stay inside it (no escape through a symlinked parent or entry).
    real_base = Path(os.path.realpath(base))
    for root, dirs, names in os.walk(real_base, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d not in opts['skip_dirs']
                         and not (Path(root) / d).is_symlink())
        for name in sorted(names):
            path = Path(root) / name
            rel = path.relative_to(real_base).as_posix()
            if (not name.endswith('.md') or name.startswith('.') or name in opts['skip_files']
                    or rel in opts['skip_files'] or not _regular(path) or exclude.search(rel)
                    or not Path(os.path.realpath(path)).is_relative_to(real_base)):
                continue
            if allowed is not None and not any(rel == a + '/SKILL.md' or rel.startswith(a + '/references/')
                                               for a in allowed):
                continue
            yield path, label + '/' + rel


def files(opts, home):
    exclude = re.compile(opts['exclude_pattern'], re.I)
    seen = set()
    for value in opts['notes_dirs']:
        if not value.strip():
            continue
        base = Path(value).expanduser()
        for path, rel in _walk(base, base.name, opts, exclude):
            if path.resolve() not in seen:
                seen.add(path.resolve())
                yield path, rel
    allowed = []
    for value in opts['skills_allow']:
        path = Path(value)
        if (not value or path.is_absolute() or any(p.startswith('.') for p in path.parts)
                or '\\' in value):
            continue
        # A symlink in an allowlisted skill's parent must not escape the profile.
        base = home / 'skills'
        target = base / path
        if target.resolve().is_relative_to(base.resolve()):
            allowed.append(path.as_posix().rstrip('/'))
    if allowed:
        yield from _walk(home / 'skills', 'skills', opts, exclude, allowed)


SCAN_SECONDS = 30  # a folder scan is reused this long, so a big notes folder is not walked on every turn
_scans = {}
_scan_lock = threading.Lock()


def _signature(paths, opts):
    """Every eligible file's name, size and mtime: any rename, edit or exclusion change rebuilds the index."""
    digest = hashlib.sha256()
    for path, rel in paths:
        try:
            info = path.stat()
        except OSError:
            continue
        digest.update(f'{rel}\0{info.st_size}\0{info.st_mtime_ns}\n'.encode())
    return json.dumps([len(paths), digest.hexdigest(), {k: opts[k] for k in INDEX_KEYS}], sort_keys=True)


def _scan(opts, home):
    """(paths, signature), cached per profile and index settings for SCAN_SECONDS."""
    key = json.dumps([str(home), {k: opts[k] for k in INDEX_KEYS}], sort_keys=True)
    now = time.monotonic()
    with _scan_lock:
        hit = _scans.get(key)
        if hit and now - hit[0] < SCAN_SECONDS:
            return hit[1], hit[2]
    paths = list(files(opts, home))
    sig = _signature(paths, opts)
    with _scan_lock:
        _scans[key] = (now, paths, sig)
        while len(_scans) > 16:
            _scans.pop(next(iter(_scans)))
    return paths, sig


def _build(con, paths, sig):
    con.execute('DROP TABLE IF EXISTS s')
    con.execute("CREATE VIRTUAL TABLE s USING fts5(path UNINDEXED, line UNINDEXED, title, body, tokenize='porter unicode61')")
    rows = []
    for path, rel in paths:
        label = re.sub(r'[-_/.]', ' ', rel)
        title, start, buf = label, 1, []
        if not _regular(path):
            continue
        try:
            with path.open(encoding='utf-8', errors='ignore') as handle:
                lines = list(handle)
        except OSError:  # removed or unreadable since the scan: skip it, keep the rest of the index
            continue
        for i, line in enumerate(lines, 1):
            if line.startswith('#') and buf:
                rows.append((rel, start, title, ''.join(buf)))
                buf, start = [], i
            if line.startswith('#'):
                title = label + ' > ' + line.strip('# \n\r')
            buf.append(line)
        if buf:
            rows.append((rel, start, title, ''.join(buf)))
    con.executemany('INSERT INTO s VALUES (?,?,?,?)', rows)
    con.execute('CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)')
    con.execute("INSERT OR REPLACE INTO meta VALUES ('sig', ?)", (sig,))


def _rows(query, opts, home):
    paths, sig = _scan(opts, home)
    cache = home / 'cache' / 'routing-context'
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(cache / 'notes_fts.db', timeout=0.05)) as con:
        # Serialize a rebuild and its search; a competing process fails open quickly.
        with con:
            con.execute('BEGIN IMMEDIATE')
            try:
                old = con.execute("SELECT v FROM meta WHERE k='sig'").fetchone()
            except sqlite3.OperationalError:
                old = None
            if not old or old[0] != sig:
                _build(con, paths, sig)
            if not query:
                return []
            return con.execute(
                "SELECT path, line, title, snippet(s, 3, '', '', ' ... ', 40), bm25(s, 0, 0, 3.0, 1.0) AS r "
                'FROM s WHERE s MATCH ? ORDER BY r LIMIT 15', (query,)).fetchall()


def content_words(msg, short=True):
    return [w.strip('.-') for w in re.findall(r'[a-z0-9][a-z0-9.\-]*', msg.lower())
            if (len(w.strip('.-')) > 2 or short and w.strip('.-') in SHORT_OK) and w.strip('.-') not in STOP]


def terms(msg, synonyms):
    out = []
    for word in content_words(msg):
        expanded = synonyms.get(word, [word])
        if not isinstance(expanded, list) or not all(isinstance(v, str) for v in expanded):
            expanded = [word]
        for value in expanded:
            if value.strip() and value not in out:
                out.append(value)
    return out[:16]


def select_hits(rows, opts):
    def score(row):
        rel = row[0].partition('/')[2]
        factor = next((value for prefix, value in opts['boost'].items()
                       if isinstance(prefix, str) and rel.startswith(prefix)
                       and isinstance(value, (int, float)) and not isinstance(value, bool)
                       and 0 < value < float('inf')), 1.0)
        return row[4] * factor
    rows = sorted(rows, key=score)
    best = score(rows[0]) if rows else 0
    out, seen = [], set()
    for path, line, title, snippet, raw in rows:
        value = score((path, line, title, snippet, raw))
        if value > -7.5 or value > 0.55 * best or path in seen:
            continue
        seen.add(path)
        out.append((path, line, title, re.sub(r'\s+', ' ', snippet).strip(), value))
        if len(out) >= opts['max_hits']:
            break
    return out


def recall(msg, opts, home):
    base = content_words(msg)
    if len(base) < 2 and not any(w in opts['synonyms'] or re.search(r'\d', w) for w in base):
        return []
    query = ' OR '.join('"' + t.replace('"', '""') + '"' for t in terms(msg, opts['synonyms']))
    paths, _ = _scan(opts, home)
    current = {rel: path for path, rel in paths}
    exclude = re.compile(opts['exclude_pattern'], re.I)
    # Re-check each hit now (cheap: at most max_hits files): a file renamed, excluded or removed since the last scan
    # or index build is never injected.
    rows = [row for row in _rows(query, opts, home)
            if row[0] in current and _regular(current[row[0]]) and not exclude.search(row[0].partition('/')[2])]
    return select_hits(rows, opts)
