#!/usr/bin/python3 -I
"""hermes-tripwire: tells the owner on Telegram when protected Hermes files change.

Runs as root from hermes-tripwire.timer (every 5 min, systemd sandbox, read-only access to home folders). The
Hermes agent runs as a normal user without passwordless sudo, so it cannot edit this script, its state, its alert
settings, or stop the timer. With a separate Telegram bot it cannot delete or fake alerts either.
Messages hold fixed wording plus sanitized names and counts only, never file contents or values.
Reading is race-safe: every path is opened one component at a time with O_NOFOLLOW from "/" (no symlink is
followed except a watched link's own target, which is resolved, checked to stay inside the home folder, and
then opened the same way), trees are walked with os.fwalk on directory descriptors, and a file is hashed
from one descriptor whose identity is compared before and after reading.
Install/uninstall: see README.md (sudo ./install.sh [--uninstall]). Part of github.com/Zodiacus/hermes-plugins.
"""
import argparse
import errno
import glob
import hashlib
import hmac
import json
import os
import re
import stat
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

VERSION = "1.0.0"
SETTLE_MAX = 15 * 60            # alert at the latest 15 min after a change was first seen
ERROR_NOTICE_AFTER = 3600       # an item that keeps failing to read for 1 h is reported once
ERROR_CLEAR_AFTER = 3600        # ...and only forgotten after 1 h without any failure (intermittent counts)
FAIL_NOTICE_EVERY = 6 * 3600    # crash/timeout notices (OnFailure) at most every 6 h
HEARTBEAT_WEEKDAY, HEARTBEAT_HOUR = 5, 10   # Saturday from 10:00 local time: one silent "still watching" message
TIME_BUDGET = 150               # seconds per run (systemd kills at 240)
MAX_HASH = 256 * 1024 * 1024    # bigger files are fingerprinted by identity + times, not read
MAX_TEXT = 20 * 1024 * 1024
MAX_ENTRIES = 100_000           # per watch group
DETAIL_MAX = 300
UNSAFE = re.compile(r"[^A-Za-z0-9._/@+-]")
NAME_OK = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,40}")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,60}")
SAFETY_PLUGINS = ("write-guard", "quota-guard")
SOURCE_EXCLUDE = {".git", "node_modules", "tests", "website", "docs", ".venv", "venv"}
CODE_EXT = (".py", ".pyc", ".so")
CRON_RUNTIME = {"monitor_state", "state", "paused_at", "paused_reason", "next_run_at", "last_run_at", "last_status",
                "last_error", "last_delivery_error", "last_delivery_unverified", "last_failure", "failure_streak",
                "last_dispatch", "fire_claim", "last_run_silent", "canonical_completions", "enabled"}
CRON_FILE_RUNTIME = {"jobs", "updated_at"}
O_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def watch_list(home, hermes_home, crontab):
    h = lambda p: os.path.join(home, p)  # noqa: E731
    hh = lambda p: os.path.join(hermes_home, p)  # noqa: E731
    return [  # key, label, kind, paths, options   (order = order in the message)
        ("plugins", "Plugins", "tree", [hh("plugins")], {"exclude": {".git"}}),
        ("env", "Keys file (.env)", "env", [hh(".env")], {}),
        ("ssh", "SSH login files", "files",
         [h(".ssh/authorized_keys"), h(".ssh/authorized_keys2"), h(".ssh/config"), h(".ssh/rc"), h(".ssh/environment")], {}),
        ("services", "Background services (systemd user units, autostart)", "tree",
         [h(".config/systemd/user"), h(".config/environment.d"), h(".config/autostart")], {}),
        ("crontab", "Linux crontab", "files", [crontab], {}),
        ("startup", "Shell and git startup files", "files",
         [h(".bashrc"), h(".profile"), h(".bash_profile"), h(".bash_login"), h(".bash_logout"), h(".pam_environment"),
          h(".gitconfig"), h(".config/git/config")], {}),
        ("hooks", "Hermes hooks folder", "tree", [hh("hooks")], {}),
        ("launch", "Hermes launchers and Python startup files", "files",
         [h(".local/bin/hermes"), hh("hermes-agent/.hermes/bin/hermes"), hh("tools/python-*/bin/python3*"),
          hh("tools/python-*/lib/python3*/site-packages/*.pth"),
          hh("tools/python-*/lib/python3*/site-packages/*customize.py"),
          hh("tools/python-*/lib/python3*/*customize.py")], {}),
        ("config", "Hermes settings (config.yaml)", "sections", [hh("config.yaml")], {}),
        ("cron", "Hermes cron jobs", "cron", [hh("cron/jobs.json")], {}),
        ("source", "Hermes source code", "tree", [hh("hermes-agent")], {"ext": CODE_EXT, "exclude": SOURCE_EXCLUDE}),
        ("packages", "Hermes Python packages", "tree",
         sorted(glob.glob(hh("installs/*/environments/*/venv/lib/python3*/site-packages"))) or
         [hh("installs/(no package folder found)")], {"ext": CODE_EXT + (".pth",)}),
    ]


class OverBudget(Exception):
    pass


def sig(st):
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


class Scanner:
    def __init__(self, home, allowed_roots, cache, key, deadline, max_entries=MAX_ENTRIES):
        self.home, self.allowed, self.cache, self.newcache = home, allowed_roots, cache, {}
        self.key, self.deadline, self.max_entries = key, deadline, max_entries

    def tick(self):
        if time.monotonic() > self.deadline:
            raise OverBudget()

    def inside(self, path):
        return any(path == a or path.startswith(a.rstrip("/") + "/") for a in self.allowed)

    def rel(self, path):
        return os.path.relpath(path, self.home) if path.startswith(self.home + "/") else path

    def mac(self, data):
        return hmac.new(self.key, data if isinstance(data, bytes) else data.encode(), hashlib.sha256).hexdigest()

    def open_dir(self, path):
        """Directory fd for an absolute path, refusing a symlink in ANY component (ELOOP/ENOTDIR)."""
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        try:
            for comp in [c for c in path.split("/") if c]:
                nfd = os.open(comp, O_DIR, dir_fd=fd)
                os.close(fd)
                fd = nfd
            return fd
        except BaseException:
            os.close(fd)
            raise

    def read_fd(self, fd, st, limit):
        """Read a regular file through one descriptor; None if it changed while being read."""
        chunks, total, h = [], 0, hashlib.sha256()
        while True:
            self.tick()
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            h.update(chunk)
            if limit is not None:
                chunks.append(chunk)
            if total > st.st_size:
                return None, None
        if sig(os.fstat(fd)) != sig(st) or total != st.st_size:
            return None, None
        return "sha256:" + h.hexdigest(), (b"".join(chunks) if limit is not None else None)

    def entry_fp(self, dirfd, name, logical, follow_link=True):
        """Fingerprint of dirfd/name without following links (a link is fingerprinted with its target)."""
        self.tick()
        try:
            st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
        except FileNotFoundError:
            return "absent"
        if stat.S_ISLNK(st.st_mode):
            target = os.readlink(name, dir_fd=dirfd)
            return f"link:{target}=>" + (self.link_target_fp(target, logical) if follow_link else "(link chain)")
        if not stat.S_ISREG(st.st_mode):
            return "special"
        if st.st_size > MAX_HASH:
            return "large:" + ":".join(map(str, sig(st)))
        c = self.cache.get(logical)
        if c and c[:5] == sig(st):
            self.newcache[logical] = c
            return c[5]
        try:
            fd = os.open(name, O_FILE, dir_fd=dirfd)
        except OSError as e:
            if e.errno == errno.ELOOP:
                return "unstable"  # became a link between stat and open
            raise
        try:
            st1 = os.fstat(fd)
            if not stat.S_ISREG(st1.st_mode):
                return "special"
            fp, _ = self.read_fd(fd, st1, None)
        finally:
            os.close(fd)
        if fp is None:
            return "unstable"
        self.newcache[logical] = sig(st1) + [fp]
        return fp

    def link_target_fp(self, target, logical):
        rp = os.path.realpath(target if target.startswith("/") else os.path.join(os.path.dirname(logical), target))
        if not self.inside(rp):
            return "outside:" + rp
        return self.path_fp(rp, follow_link=False)

    def path_fp(self, path, follow_link=True):
        parent, name = os.path.split(path)
        try:
            dfd = self.open_dir(parent)
        except FileNotFoundError:
            return "absent"
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.ENOTDIR):
                return "reached through a link"
            raise
        try:
            return self.entry_fp(dfd, name, path, follow_link)
        finally:
            os.close(dfd)

    def read_text(self, path, depth=0):
        """(raw bytes, None) or (None, fixed fingerprint) for absent / special / too large / unstable.
        A link is read through to its target once (target must resolve inside the home folder)."""
        parent, name = os.path.split(path)
        try:
            dfd = self.open_dir(parent)
        except FileNotFoundError:
            return None, "absent"
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.ENOTDIR):
                return None, "reached through a link"
            raise
        try:
            try:
                fd = os.open(name, O_FILE, dir_fd=dfd)
            except FileNotFoundError:
                return None, "absent"
            except OSError as e:
                if e.errno != errno.ELOOP:
                    raise
                target = os.readlink(name, dir_fd=dfd)
                if depth:
                    return None, "link:" + target + "=>(link chain)"
                rp = os.path.realpath(target if target.startswith("/") else os.path.join(parent, target))
                if not self.inside(rp):
                    return None, f"link:{target}=>outside:{rp}"
                raw, fp = self.read_text(rp, depth + 1)
                return (raw, None) if raw is not None else (None, f"link:{target}=>{fp}")
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    return None, "special"
                if st.st_size > MAX_TEXT:
                    return None, "too large to check"
                fp, data = self.read_fd(fd, st, MAX_TEXT)
                return (data, None) if fp else (None, "unstable")
            finally:
                os.close(fd)
        finally:
            os.close(dfd)

    # --- kinds ---
    def tree(self, roots, ext=None, exclude=frozenset()):
        out = {}

        def boom(e):
            raise e
        for root in roots:
            marker = self.rel(root).rstrip("/") + "/ (folder)"
            try:
                rfd = self.open_dir(root)
            except FileNotFoundError:
                out[marker] = "absent"
                continue
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    out[marker] = "replaced by a link or file"
                    continue
                raise
            try:
                for dirpath, dirnames, filenames, dfd in os.fwalk(".", onerror=boom, follow_symlinks=False, dir_fd=rfd):
                    self.tick()
                    base = os.path.normpath(os.path.join(root, dirpath))
                    for x in list(dirnames):
                        logical = os.path.join(base, x)
                        if x in exclude:
                            dirnames.remove(x)
                        elif stat.S_ISLNK(os.stat(x, dir_fd=dfd, follow_symlinks=False).st_mode):
                            out[self.rel(logical) + "/"] = self.entry_fp(dfd, x, logical)
                            dirnames.remove(x)
                    for f in filenames:
                        if ext and not f.endswith(ext):
                            continue
                        logical = os.path.join(base, f)
                        key = self.rel(logical)
                        out[key] = self.entry_fp(dfd, f, logical)  # every new .pyc alerts (a matching header proves nothing)
                    if len(out) > self.max_entries:
                        return {marker: f"too many files to check (over {self.max_entries})"}
            finally:
                os.close(rfd)
        return out

    def files(self, patterns):
        out = {}
        for pat in patterns:
            matches = sorted(glob.glob(pat)) if any(ch in pat for ch in "*?[") else [pat]
            for p in matches:
                out[self.rel(p)] = self.path_fp(p)
        return out

    def env(self, paths):
        raw, fp = self.read_text(paths[0])
        if raw is None:
            return {"(file)": fp}
        out, buckets, counts = {"(whole file)": self.mac(raw)}, {}, {}
        open_quote, cur = None, None  # inside a multi-line quoted value: lines belong to that value, never names
        for line in raw.decode("utf-8", "replace").splitlines():
            if open_quote:
                buckets[cur].append(line)
                if quote_closes(line, open_quote):
                    open_quote = None
                continue
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if s.startswith("export "):
                s = s[7:].lstrip()
            name, eq, val = s.partition("=")
            name, val = name.strip(), val.strip()
            if not eq or not ENV_NAME.fullmatch(name):
                buckets.setdefault("(other lines)", []).append(s)
                continue
            counts[name] = counts.get(name, 0) + 1
            cur = name if counts[name] == 1 else f"{name} (copy {counts[name]})"
            buckets.setdefault(cur, []).append(val)
            if val[:1] in ("'", '"') and not quote_closes(val[1:], val[0]):
                open_quote = val[0]
        out.update({k: self.mac("\n".join(v)) for k, v in buckets.items()})
        return out

    def sections(self, paths):
        raw, fp = self.read_text(paths[0])
        if raw is None:
            return {"(file)": fp}
        # Names only for TOP-LEVEL keys: a line at indent 0 is always a key in block YAML, while deeper lines may
        # be scalar content (block or quoted, on the same or the next line) and must never be reported as names.
        buckets, top = {}, None
        for line in raw.decode("utf-8", "replace").splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            if not line[:1].isspace():
                m = re.match(r"([^\s:#][^:#]*?):(\s|$)", line)
                top = m.group(1) if m and NAME_OK.fullmatch(m.group(1)) else "(other)"
            buckets.setdefault(top or "(other)", []).append(line)
        out = {"(whole file)": self.mac(raw)}  # authoritative: comments, order, duplicates, encoding
        out.update({k: self.mac("\n".join(v)) for k, v in buckets.items()})
        return out

    def cron(self, paths):
        raw, fp = self.read_text(paths[0])
        if raw is None:
            return {"(file)": {"name": "(file)", "f": {"state": fp}, "on": True}}
        d = json.loads(raw.decode("utf-8", "replace"))
        jobs = d.get("jobs") if isinstance(d, dict) else None
        if not isinstance(jobs, list):
            return {"(file)": {"name": "(file)", "f": {"state": "unexpected format"}, "on": True}}
        # Identities are JSON-encoded tuples in disjoint namespaces, so no id, duplicate or setting name can
        # collide with another; names are sanitized only when a message is written.
        out, seen = {}, set()
        for k, v in d.items():
            if k not in CRON_FILE_RUNTIME:
                out[json.dumps(["setting", k])] = {"name": f"file setting {k}", "f": {"v": self.mac(
                    json.dumps(v, sort_keys=True, default=str))}, "on": True}
        for i, j in enumerate(jobs):
            if not isinstance(j, dict):
                out[json.dumps(["entry", i])] = {"name": f"entry {i}", "f": {"v": self.mac(
                    json.dumps(j, sort_keys=True, default=str))}, "on": True}
                continue
            jid = j.get("id")
            if not (isinstance(jid, str) and jid):
                key, jid = json.dumps(["noid", i]), f"job without id {i}"
            elif jid in seen:
                key = json.dumps(["dup", jid, i])
            else:
                key = json.dumps(["id", jid])
                seen.add(jid)
            fields = {}
            for f, v in j.items():
                if f in CRON_RUNTIME:
                    continue
                if f == "repeat" and isinstance(v, dict):
                    v = {kk: vv for kk, vv in v.items() if kk != "completed"}
                fields[f] = self.mac(json.dumps(v, sort_keys=True, default=str))
            out[key] = {"name": str(j.get("name") or jid)[:60], "f": fields, "on": j.get("enabled", True) is not False}
        return out


def quote_closes(text, q):
    """True if text holds a closing quote q. python-dotenv semantics, both quote types: a quote directly after
    a backslash is escaped (regex (?:\\\\q|[^q])*). When in doubt the value is treated as still open, which only
    hides names (the whole-file fingerprint still catches every change)."""
    return any(ch == q and (i == 0 or text[i - 1] != "\\") for i, ch in enumerate(text))


def clean(s, n=60):
    """Sanitize a name for the message; long paths keep their END (the file name is the useful part)."""
    s = UNSAFE.sub("_", str(s))
    return s if len(s) <= n else "…" + s[-(n - 1):]


def names(xs, limit=6):
    xs = [clean(x) for x in sorted(xs)]
    return ", ".join(xs[:limit]) + (f" and {len(xs) - limit} more" if len(xs) > limit else "")


def change_word(old, new):
    new = str(new)
    if old == "absent":
        return "created"
    fixed = {"absent": "deleted", "special": "replaced by a special file", "unstable": "changed while being read",
             "reached through a link": "is now reached through a link", "too large to check": "became too large to check"}
    if new in fixed:
        return fixed[new]
    if new.startswith("link:") and not str(old).startswith("link:"):
        return "replaced by a link"
    if new.startswith("link:"):
        return "link or its target changed"
    if new.startswith("too many files"):
        return "has too many files to check"
    return "changed"


def describe(key, label, old, new, plugins_prefix=".hermes/plugins/"):
    added = [k for k in new if k not in old]
    removed = [k for k in old if k not in new]
    changed = [k for k in new if k in old and new[k] != old[k]]
    if not (added or removed or changed):
        return None
    parts = []
    if key == "cron" and ("(file)" in new or "(file)" in old):
        o = old.get("(file)", {}).get("f", {}).get("state", "present")
        n = new.get("(file)", {}).get("f", {}).get("state", "present")
        parts.append("file " + ("has an unexpected format" if n == "unexpected format" else change_word(o, n)))
    elif key == "cron":
        for k in added:
            parts.append(f"new job '{clean(new[k]['name'])}'")
        for k in removed:
            parts.append(f"job '{clean(old[k]['name'])}' removed")
        for k in changed:
            o, n = old[k], new[k]
            fields = sorted(set(o["f"]) | set(n["f"]), key=str)
            fields = [clean(f, 30) for f in fields if o["f"].get(f) != n["f"].get(f)]
            what = (["resumed" if n["on"] else "paused"] if o["on"] != n["on"] else []) + \
                   (["changed: " + ", ".join(fields[:8]) + (" ..." if len(fields) > 8 else "")] if fields else [])
            parts.append(f"job '{clean(n['name'])}' " + "; ".join(what))
        if len(parts) > 5:
            parts = parts[:5] + [f"and {len(parts) - 5} more job changes"]
    elif key == "plugins":
        groups = {}
        for k in added + removed + changed:
            g = k[len(plugins_prefix):].split("/")[0] if k.startswith(plugins_prefix) and "/" in k[len(plugins_prefix):] else k
            groups.setdefault(g, []).append(k)
        for g in sorted(groups, key=lambda g: (g not in SAFETY_PLUGINS, g)):
            ks, prefix = groups[g], f"{plugins_prefix}{g}/"
            a, r, c = [k for k in ks if k in added], [k for k in ks if k in removed], [k for k in ks if k in changed]
            tag = f"{clean(g)} (SAFETY PLUGIN)" if g in SAFETY_PLUGINS else clean(g)
            if a and not any(k.startswith(prefix) for k in old):
                parts.append(f"new plugin folder {tag} ({len(a)} files)")
            elif r and not any(k.startswith(prefix) for k in new):
                parts.append(f"plugin folder {tag} removed")
            else:
                bits = [f"{len(x)} {w}" for x, w in ((c, "changed"), (a, "added"), (r, "removed")) if x]
                parts.append(f"{tag}: {', '.join(bits)} ({names([os.path.basename(k) for k in ks], 4)})")
        if len(parts) > 6:
            parts = parts[:6] + [f"and {len(parts) - 6} more plugins"]
    elif key in ("source", "packages"):
        if any(str(v).startswith("too many files") for v in new.values()):
            parts.append("has too many files to check")
        else:
            bits = [f"{len(x)} file(s) {w}" for x, w in ((changed, "changed"), (added, "added"), (removed, "removed")) if x]
            sample = names([os.path.basename(k) for k in changed + added + removed], 4)
            parts.append(f"{', '.join(bits)} ({sample}); expected right after `hermes update`")
    elif key in ("env", "config"):
        word = "variables" if key == "env" else "sections"
        named = [k for k in changed if k != "(whole file)"]
        if "(file)" in new or "(file)" in old:
            parts.append(f"file {change_word(old.get('(file)', 'present'), new.get('(file)', 'present'))}")
        else:
            if named:
                parts.append(f"{word} changed: {names(named)}")
            if added:
                parts.append(f"{word} added: {names(added)}")
            if removed:
                parts.append(f"{word} removed: {names(removed)}")
            if not (named or added or removed):
                parts.append("changed (order, comments or formatting only; no single entry)")
    elif any(str(v).startswith("too many files") for v in new.values()):
        parts.append(next(f"{clean(k)} has too many files to check" for k, v in new.items()
                          if str(v).startswith("too many files")))
    else:
        for k in sorted(changed):
            parts.append(f"{clean(k)} {change_word(old[k], new[k])}")
        for k in sorted(added):
            parts.append(f"{clean(k)} " + ("created" if new[k] != "absent" else "deleted"))
        for k in sorted(removed):
            parts.append(f"{clean(k)} deleted")
        if len(parts) > 6:
            parts = parts[:6] + [f"and {len(parts) - 6} more"]
    s = f"{label}: " + "; ".join(parts)
    return s if len(s) <= DETAIL_MAX else s[:DETAIL_MAX - 1] + "…"


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save(path, obj, mode=0o600):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None  # the bot token is in the URL: never follow a redirect with it


def send(args, text, silent=False):
    if args.fail_send:
        raise RuntimeError("test failure")
    if args.print:
        print(("[silent] " if silent else "") + "--- MESSAGE ---\n" + text + "\n---")
        return
    vals = {}
    with open(args.conf) as f:
        for line in f:
            k, _, v = line.strip().partition("=")
            vals[k.strip()] = v.strip().strip("\"'")
    token, chat = vals.get("BOT_TOKEN"), vals.get("ALERT_TO")
    if not token or not chat:
        raise RuntimeError("alert settings incomplete")
    body = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000], "disable_web_page_preview": "true",
                                   "disable_notification": "true" if silent else "false"}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", body)
    with urllib.request.build_opener(NoRedirect).open(req, timeout=20) as r:
        if json.load(r).get("ok") is not True:
            raise RuntimeError("Telegram did not confirm delivery")


HOST = re.sub(r"[^A-Za-z0-9.-]", "_", os.uname().nodename)[:40] or "this host"


def pt(ts):  # local time of the system (set TZ= in the service to change it)
    return datetime.fromtimestamp(ts).astimezone().strftime("%a %m-%d %H:%M %Z")


def build_alert(events, order, labels):
    first = min(e["since"] for e in events.values())
    head = (f"{HOST} tripwire: protected files changed (first seen {pt(first)}).\n"
            f"Changed: {', '.join(labels[k] for k in order)}.\n\n"
            "If you did this (a settings change, hermes update, plugin install, or a cron job you asked Hermes "
            "for), you can ignore it. If not, treat Hermes as possibly compromised: run "
            f"`systemctl --user stop hermes-gateway hermes-dashboard` on {HOST} and check before asking Hermes "
            "about it.\n\nDetails:")
    room = max(80, (3900 - len(head)) // max(1, len(order)) - 4)
    lines = []
    for k in order:
        e = events[k]
        s = e["desc"] + ("" if e.get("current", True) else " (then changed back before this message)")
        lines.append(s if len(s) <= room else s[:room - 1] + "…")
    return head + "\n- " + "\n- ".join(lines)


def notify_failure(args, now):
    path = os.path.join(args.state, "failure_notice.json")
    if now - load(path, {}).get("sent", 0) < FAIL_NOTICE_EVERY:
        return 0
    send(args, f"{HOST} tripwire: its last check crashed or timed out, so changes may go unseen until it works "
               "again. Hermes can read the log (`journalctl -u hermes-tripwire`) but cannot change the tripwire.")
    save(path, {"sent": now})
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", help="home folder of the user that runs Hermes (required for a check run)")
    ap.add_argument("--hermes-home", help="Hermes home folder (default: HOME/.hermes)")
    ap.add_argument("--state", default="/var/lib/hermes-tripwire")
    ap.add_argument("--conf", default="/etc/hermes-tripwire/alert.env")
    ap.add_argument("--crontab")
    ap.add_argument("--now", type=float)
    ap.add_argument("--notify-failure", action="store_true", help="OnFailure unit: one rate-limited crash notice")
    ap.add_argument("--test-message", action="store_true", help="installer: prove the alert path works")
    ap.add_argument("--print", action="store_true", help="test: print messages instead of sending")
    ap.add_argument("--fail-send", action="store_true", help="test: pretend sending failed")
    ap.add_argument("--max-entries", type=int, default=MAX_ENTRIES, help="test only")
    args = ap.parse_args()
    os.umask(0o077)
    now = args.now or time.time()
    os.makedirs(args.state, exist_ok=True)
    try:  # exception TYPE only in the journal: never a URL (the bot token is part of it)
        if args.notify_failure:
            return notify_failure(args, now)
        if args.test_message:
            send(args, f"{HOST} tripwire: test message after (re)install. Alerts reach you.")
            return 0
    except Exception as e:
        print(f"tripwire: send failed: {type(e).__name__}", file=sys.stderr)
        return 1
    if not args.home:
        print("tripwire: --home is required", file=sys.stderr)
        return 2
    home = os.path.realpath(args.home)
    hermes_home = os.path.realpath(args.hermes_home or os.path.join(home, ".hermes"))
    crontab = args.crontab or f"/var/spool/cron/crontabs/{os.path.basename(home)}"
    state_path, cache_path = os.path.join(args.state, "state.json"), os.path.join(args.state, "cache.json")
    status_path = os.path.join(args.state, "status.json")
    state = load(state_path, None)
    first = state is None
    if first:
        state = {"key": os.urandom(32).hex(), "baseline": {}, "events": {}, "pending_digest": None, "errors": {},
                 "error_noted": [], "heartbeat": now, "since_heartbeat": 0, "alerts": 0}
    base, events, errors = state["baseline"], state["events"], state["errors"]
    sc = Scanner(home, [home, hermes_home, os.path.dirname(crontab)], load(cache_path, {}), bytes.fromhex(state["key"]),
                 time.monotonic() + TIME_BUDGET, args.max_entries)
    wl = watch_list(home, hermes_home, crontab)
    labels = {k: lab for k, lab, *_ in wl}
    snap, failed, slow = {}, [], []
    for key, label, kind, paths, opts in wl:
        try:
            snap[key] = getattr(sc, kind)(paths, **opts)
        except OverBudget:
            failed.append(key)
            slow.append(key)
        except Exception as e:  # unreadable this run: no baseline change, tracked below
            failed.append(key)
            print(f"tripwire: cannot read {key}: {type(e).__name__}", file=sys.stderr)
    for k in failed:
        errors.setdefault(k, {"first": now})["last"] = now
    for k in list(errors):
        if k not in failed and now - errors[k]["last"] > ERROR_CLEAR_AFTER:
            del errors[k]
    status = {"last_run": now, "send_error": None, "pending_since": None, "scan_failed": [labels[k] for k in failed],
              "alerts_total": state.get("alerts", 0), "last_ok_send": (load(status_path, {}) or {}).get("last_ok_send")}

    def deliver(text, silent=False):
        try:
            send(args, text, silent)
            status["last_ok_send"] = now
            return True
        except Exception as e:
            status["send_error"] = type(e).__name__
            print(f"tripwire: send failed: {type(e).__name__}", file=sys.stderr)
            return False

    def finish(rc=0):
        save(state_path, state)
        save(cache_path, sc.newcache)
        save(status_path, status, 0o644)
        return rc

    if first:
        text = (f"{HOST} tripwire is on. Every 5 minutes it checks: " + ", ".join(labels[k] for k in snap) +
                ". You'll get a message here only when something changes (from you, an update, or Hermes), plus a "
                "silent check-in on Saturdays. Hermes cannot edit, stop or silence it.")
        if failed:
            text += " Could not read yet (will keep trying): " + ", ".join(labels[k] for k in failed) + "."
        if not deliver(text):
            save(status_path, status, 0o644)
            return 1  # nothing saved: the next run tries the first message again
        state["baseline"] = snap
        print(f"tripwire: baseline taken ({sum(len(v) for v in snap.values())} entries)")
        return finish()

    # Observed changes become events that persist until delivered (a revert or a failed re-read keeps them).
    for key, label, *_ in wl:
        if key in slow:
            events.setdefault(key, {"since": now})
            events[key].update(desc=f"{label}: could not be fully checked (the scan took too long)", current=True)
            continue
        if key not in snap:
            continue
        if key not in base:
            events.setdefault(key, {"since": now})
            events[key].update(desc=f"{label}: first reading taken (newly watched)", current=True)
            continue
        d = describe(key, label, base[key], snap[key], sc.rel(os.path.join(hermes_home, "plugins")) + "/")
        if d:
            events.setdefault(key, {"since": now})
            events[key].update(desc=d, current=True)
        elif key in events:
            events[key]["current"] = False
        else:
            base[key] = snap[key]  # nothing reportable changed (e.g. a file touched with identical content)

    if events:
        digest = hashlib.sha256(json.dumps({k: [events[k].get("desc"), snap.get(k)] for k in sorted(events)},
                                           sort_keys=True).encode()).hexdigest()
        since = min(e["since"] for e in events.values())
        status["pending_since"] = since
        if state.get("pending_digest") == digest or now - since >= SETTLE_MAX:
            order = [k for k, *_ in wl if k in events]
            if deliver(build_alert(events, order, labels)):
                for k in order:
                    if k in snap:
                        base[k] = snap[k]
                events.clear()
                state["pending_digest"] = None
                state["alerts"] = state.get("alerts", 0) + 1
                state["since_heartbeat"] = state.get("since_heartbeat", 0) + 1
                status["pending_since"] = None
            else:
                state["pending_digest"] = digest
        else:
            state["pending_digest"] = digest
    else:
        state["pending_digest"] = None

    noted = set(state.get("error_noted", []))
    stale = [k for k, e in errors.items() if now - e["first"] >= ERROR_NOTICE_AFTER and k not in noted and k not in slow]
    if stale and deliver(f"{HOST} tripwire: could not read " + ", ".join(labels[k] for k in sorted(stale)) +
                         " several times during the last hour, so changes there may go unseen. Hermes can read the "
                         "log (`journalctl -u hermes-tripwire`) but cannot change the tripwire."):
        noted |= set(stale)
    state["error_noted"] = sorted(noted & set(errors))

    local = datetime.fromtimestamp(now).astimezone()
    if (local.weekday() == HEARTBEAT_WEEKDAY and local.hour >= HEARTBEAT_HOUR
            and now - state.get("heartbeat", 0) > 6 * 86400):
        n = state.get("since_heartbeat", 0)
        if deliver(f"{HOST} tripwire: still watching. {n} change alert(s) since the last check-in.", silent=True):
            state["heartbeat"], state["since_heartbeat"] = now, 0
    status["alerts_total"] = state.get("alerts", 0)
    return finish()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # no traceback (locals/URLs); the failure unit sends the crash notice
        print(f"tripwire: crashed: {type(e).__name__}", file=sys.stderr)
        sys.exit(1)
