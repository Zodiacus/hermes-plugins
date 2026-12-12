"""quota_status: read-only subscription quota snapshot shared by the quota-guard and usage-chip plugins.

For each subscription provider it records the session and weekly windows as percent USED, their reset times and
a few allowlisted status notes:
  - Claude subscription (claude-subscription-directsdk-experimental, or anthropic OAuth) and Codex (openai-codex)
    through `hermes usage --provider <id> --json`;
  - Ollama Cloud through https://ollama.com/api/balance (OLLAMA_API_KEY).
Optionally it also checks a local model server's health URL.

Results live in one shared cache file, <HERMES_HOME>/cache/quota-status/snapshot.json, so every plugin (and every
process) reuses the same readings instead of asking the providers again. No LLM calls. Nothing provider-supplied is
passed through as free text, and credentials are never written anywhere.

This file is vendored into each plugin directory (a plugin installed from a repo subfolder only gets its own folder).
Edit shared/quota_status.py in the repository and run tools/sync_shared.py; the tests fail if the copies differ.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = 1

# Providers this module knows how to read, in display order. family: what quota-guard guards ("" = not guarded).
KNOWN = {
    "claude-subscription-directsdk-experimental": {"label": "Claude", "family": "Claude"},
    "anthropic": {"label": "Claude", "family": "Claude"},
    "openai-codex": {"label": "Codex", "family": "Codex"},
    "ollama-cloud": {"label": "Ollama", "family": "Ollama"},
}
FAMILIES = tuple(dict.fromkeys(meta["family"] for meta in KNOWN.values() if meta["family"]))
DIRECTSDK = "claude-subscription-directsdk-experimental"
OLLAMA_BALANCE_URL = "https://ollama.com/api/balance"

USAGE_TIMEOUT = 90      # seconds for one `hermes usage` call
HTTP_TIMEOUT = 20       # Ollama balance request
LOCAL_TIMEOUT = 4       # local server health check
LOCK_TIMEOUT = 150      # longest a synchronous refresh waits for another process's refresh

# Fixed status strings: callers never receive provider-supplied or exception text.
ERR_FETCH = "quota check failed"
ERR_EMPTY = "no quota data returned"
ERR_NO_KEY = "no API key configured"
ERR_NO_LOGIN = "no login configured"  # `hermes usage`: no credential is configured for the provider
ERR_UNSUPPORTED = "no quota windows for this login"  # an Anthropic API key (limits need OAuth), or no usage endpoint
# Causes that will not fix themselves by retrying. Anything else (timeouts, a provider's own unavailable message,
# unknown output) is a transient ERR_FETCH, so strict limits keep refusing rather than silently stop guarding.
PERMANENT_ERRORS = (ERR_NO_KEY, ERR_NO_LOGIN, ERR_UNSUPPORTED)

_thread_lock = threading.Lock()
_bg_running = set()


# ----------------------------------------------------------------------------------------------- small helpers

def hermes_home() -> Path:
    """The active profile's Hermes home (context-local profile override, then HERMES_HOME, then default)."""
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def load_config() -> dict:
    """The active profile's merged config.yaml, read-only. {} outside Hermes or on any error."""
    try:
        from hermes_cli.config import load_config_readonly
        cfg = load_config_readonly()
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def plugin_settings(config: dict, plugin_id: str) -> dict:
    """plugins.entries.<plugin_id>.settings from a config dict ({} when absent or malformed)."""
    entries = ((config.get("plugins") or {}) if isinstance(config.get("plugins"), dict) else {}).get("entries")
    entry = entries.get(plugin_id) if isinstance(entries, dict) else None
    settings = entry.get("settings") if isinstance(entry, dict) else None
    return settings if isinstance(settings, dict) else {}


def num(v):
    """A finite real number, else None. Rejects bools, NaN, +/-Infinity and ints too large for a float."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        try:
            f = float(v)
        except (OverflowError, ValueError):
            return None
        if math.isfinite(f):
            return f
    return None


def parse_utc(iso):
    """Aware UTC datetime from an ISO 8601 string; an offset-less value is UTC (never the host's zone)."""
    if not isinstance(iso, str) or not iso.strip():
        return None
    try:
        t = datetime.fromisoformat(iso.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc)


def norm_reset(iso):
    """Reset time normalized to ISO UTC with an explicit +00:00 offset, or None."""
    t = parse_utc(iso)
    return t.isoformat() if t else None


def display_timezone(config: dict, setting: str = "") -> str | None:
    """IANA zone for displaying times: the plugin setting, else Hermes' `timezone`, else None (host local)."""
    from zoneinfo import ZoneInfo
    for name in (setting, config.get("timezone") if isinstance(config, dict) else None):
        if isinstance(name, str) and name.strip():
            try:
                ZoneInfo(name.strip())
                return name.strip()
            except Exception:
                continue
    return None


def format_reset(iso, tz: str | None = None) -> str:
    """'Fri 3:00 PM PST' in the given zone (host local when None); '' when unknown."""
    t = parse_utc(iso)
    if t is None:
        return ""
    if tz:
        from zoneinfo import ZoneInfo
        t = t.astimezone(ZoneInfo(tz))
    else:
        t = t.astimezone()
    return t.strftime("%a ") + t.strftime("%I:%M %p").lstrip("0") + (" " + t.strftime("%Z") if t.strftime("%Z") else "")


_CODEX_MODEL = re.compile(r"(gpt-\d|codex)")


def family(provider: str = "", model: str = "") -> str:
    """Which tracked subscription a route draws on: 'Claude', 'Codex', 'Ollama' or ''.

    1. A known provider id decides (KNOWN), whatever the model: an ollama-cloud model named gpt-oss is Ollama.
    2. A provider id containing 'claude' is a Claude alias (custom:claude-proxy).
    3. Any other named provider (openrouter, openai, gemini, ...) is billed elsewhere: ''.
    4. No provider, 'auto', or a 'custom' endpoint: judge by the model name (last path segment): claude* is Claude,
       gpt-<digit>* or codex* is Codex (gpt-oss and other open models are not).
    """
    p = (provider or "").strip().lower()
    if p in KNOWN:
        return KNOWN[p]["family"]
    if "claude" in p:
        return "Claude"
    if p and not p.startswith("custom") and p != "auto":
        return ""
    m = (model or "").strip().lower().split("/")[-1]
    if m.startswith("claude"):
        return "Claude"
    if _CODEX_MODEL.match(m):
        return "Codex"
    return ""


# ----------------------------------------------------------------------------------------- provider selection

def canonical_id(value) -> str:
    """A provider id, stripped; known ids lowercased (Hermes treats them case-insensitively). '' when not a string."""
    if not isinstance(value, str) or not value.strip():
        return ""
    value = value.strip()
    return value.lower() if value.lower() in KNOWN else value


def _disambiguate(providers: list) -> list:
    """Give providers that share a label distinct labels ('Claude', 'Claude (anthropic)')."""
    seen = set()
    for p in providers:
        if p["label"] in seen:
            p["label"] = f"{p['label']} ({p['id']})"
        seen.add(p["label"])
    return providers


def _config_providers(config: dict) -> list:
    """Every provider id the config routes work to: main model, fallbacks, delegation, auxiliary tasks."""
    found = []

    def add(value):
        value = canonical_id(value)
        if value and value not in found:
            found.append(value)

    def add_route(route):
        if isinstance(route, dict):
            add(route.get("provider"))
            for item in route.get("fallback_chain") or []:
                if isinstance(item, dict):
                    add(item.get("provider"))

    add_route(config.get("model"))
    fallback = config.get("fallback_model")
    for route in fallback if isinstance(fallback, list) else [fallback]:
        add_route(route)
    for route in config.get("fallback_providers") or []:
        if isinstance(route, dict):
            add_route(route)
        else:
            add(route)
    delegation = config.get("delegation") if isinstance(config.get("delegation"), dict) else {}
    add(delegation.get("provider"))
    backends = delegation.get("backends") if isinstance(delegation.get("backends"), dict) else {}
    model_map = backends.get("model_map") if isinstance(backends.get("model_map"), dict) else {}
    for option in model_map.get("options") or []:
        add_route(option)
    aux = config.get("auxiliary") if isinstance(config.get("auxiliary"), dict) else {}
    for task in aux.values():
        add_route(task)
    return found


def resolve_providers(config: dict, explicit=None, observed=()) -> list:
    """The providers to report, as [{'id', 'label', 'family'}].

    explicit (a plugin's `providers` setting): a list of provider ids or {'id', 'label'} dicts, used as given
    (unknown ids are read through `hermes usage`). Empty/None = automatic: every provider in KNOWN that the config
    routes work to, plus any KNOWN provider in `observed` (providers seen at runtime, e.g. after a /model switch),
    in KNOWN order. Every configured account is kept (two Claude routes can use two different logins); labels are
    made distinct.
    """
    out = []
    if explicit:
        for item in explicit if isinstance(explicit, list) else [explicit]:
            pid = canonical_id(item.get("id") if isinstance(item, dict) else item)
            if not pid or any(p["id"] == pid for p in out):
                continue
            known = KNOWN.get(pid, {})
            label = item.get("label") if isinstance(item, dict) and isinstance(item.get("label"), str) else ""
            out.append({"id": pid, "label": label.strip() or known.get("label") or pid,
                        "family": known.get("family", family(pid))})
        return _disambiguate(out)
    used = set(_config_providers(config)) | {canonical_id(p) for p in observed or ()}
    for pid, meta in KNOWN.items():
        if pid in used:
            out.append({"id": pid, **meta})
    return _disambiguate(out)


# ---------------------------------------------------------------------------------------------- fetching

def _blank() -> dict:
    return {"session": None, "week": None, "session_resets": None, "week_resets": None, "notes": [], "error": None}


def _safe_notes(details) -> list:
    """Allowlisted notes rebuilt from `hermes usage` details; nothing passes through verbatim."""
    notes = []
    for s in details or []:
        if not isinstance(s, str):
            continue
        if s.startswith("Extra usage:"):
            state = s.split(":", 1)[1].strip().lower()
            notes.append("Extra usage: off" if state == "off" else "Extra usage: ON" if state == "on"
                         else "Extra usage: unknown")
        else:
            m = re.fullmatch(r"You have (\d{1,3}) resets? banked.*", s)
            if m:
                notes.append(f"{int(m.group(1))} resets banked")
    return notes


def _hermes_argv(args: list) -> list:
    try:
        from hermes_cli.chat_launch import hermes_command
        return hermes_command(args)
    except Exception:
        exe = shutil.which("hermes")
        if not exe:
            raise RuntimeError("hermes command not found")
        return [exe, *args]


def _usage_env(provider: str, home: Path, config: dict) -> dict:
    env = os.environ.copy()
    env["HERMES_HOME"] = str(home)  # the profile being served, not whatever the process was started with
    if provider == DIRECTSDK and str(plugin_settings(config, DIRECTSDK).get("claude_config_dir") or "").strip():
        # DirectSDK is pointed at a logged-in Claude config directory: an OAuth token inherited from the parent
        # process (possibly stale) must not override that login for this read-only probe.
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    return env


def fetch_hermes_usage(provider: str, home: Path, config: dict) -> dict:
    """Session/week windows from `hermes usage --provider <id> --json`. Any failure -> fixed `error`, no readings."""
    out = _blank()
    try:
        r = subprocess.run(_hermes_argv(["usage", "--provider", provider, "--json"]), capture_output=True,
                           text=True, timeout=USAGE_TIMEOUT, env=_usage_env(provider, home, config),
                           stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            # Hermes prints one stderr line naming the cause; only two causes are permanent.
            cause = (r.stderr or "").lower()
            out["error"] = (ERR_NO_LOGIN if "no credential is configured" in cause
                            else ERR_UNSUPPORTED if "has no usage endpoint" in cause else ERR_FETCH)
            return out
        d = json.loads(r.stdout)
        for w in d.get("windows") or []:
            if not isinstance(w, dict):
                continue
            label = str(w.get("label", "")).lower()
            slot = "session" if label.startswith(("current session", "session")) else "week" if "week" in label else None
            if slot and out[slot] is None:
                out[slot] = num(w.get("used_percent"))
                out[slot + "_resets"] = norm_reset(w.get("resets_at"))
        out["notes"] = _safe_notes(d.get("details"))
        if out["session"] is None and out["week"] is None:
            reason = d.get("unavailable_reason")
            reason = reason.strip().lower() if isinstance(reason, str) else ""
            if provider == "anthropic" and "oauth" in reason:
                out["error"] = ERR_UNSUPPORTED  # API-key login: Anthropic only reports limits for OAuth accounts
            else:
                out["error"] = ERR_FETCH if reason else ERR_EMPTY  # e.g. "Claude Code did not answer in time"
    except Exception:
        out = _blank()
        out["error"] = ERR_FETCH
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect, so a Bearer key is never re-sent to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _ollama_key() -> str:
    try:
        from hermes_cli.config import get_env_value
        value = get_env_value("OLLAMA_API_KEY")
        if value:
            return str(value).strip()
    except Exception:
        pass
    return os.environ.get("OLLAMA_API_KEY", "").strip()


def fetch_ollama(key: str) -> dict:
    """Ollama Cloud included quota (100 - remaining_percent) and purchased balance from /api/balance."""
    out = _blank()
    key = (key or "").strip()
    if not key:
        out["error"] = ERR_NO_KEY
        return out
    try:
        opener = urllib.request.build_opener(_NoRedirect)
        req = urllib.request.Request(OLLAMA_BALANCE_URL, headers={"Authorization": f"Bearer {key}"})
        with opener.open(req, timeout=HTTP_TIMEOUT) as resp:
            d = json.loads(resp.read())
        inc = d.get("included") if isinstance(d.get("included"), dict) else {}
        for slot, src in (("session", "session"), ("week", "weekly")):
            w = inc.get(src) if isinstance(inc.get(src), dict) else {}
            remaining = num(w.get("remaining_percent"))
            if remaining is not None:
                out[slot] = round(min(100.0, max(0.0, 100 - remaining)), 1)
            out[slot + "_resets"] = norm_reset(w.get("resets_at"))
        purchased = d.get("purchased") if isinstance(d.get("purchased"), dict) else {}
        balance = num(purchased.get("balance_usd"))
        if balance is not None:
            out["notes"] = [f"Purchased balance ${balance:.2f}"]
        if out["session"] is None and out["week"] is None:
            out["error"] = ERR_EMPTY
    except Exception:
        out = _blank()
        out["error"] = ERR_FETCH
    return out


def fetch_provider(provider: str, home: Path, config: dict, secrets: dict) -> dict:
    if provider == "ollama-cloud":
        return fetch_ollama(secrets.get("ollama_key", ""))
    return fetch_hermes_usage(provider, home, config)


def fetch_local(url: str):
    """True when the health URL answers 200, False otherwise (None when no URL is configured)."""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        with urllib.request.urlopen(url.strip(), timeout=LOCAL_TIMEOUT) as resp:
            return resp.status == 200
    except Exception:
        return False


# ----------------------------------------------------------------------------------------------- shared cache

def cache_path(home: Path) -> Path:
    return Path(home) / "cache" / "quota-status" / "snapshot.json"


def read_cache(home: Path) -> dict:
    """The cache file, or an empty snapshot when it is missing, unreadable or from another schema version."""
    try:
        data = json.loads(cache_path(home).read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("schema") == SCHEMA and isinstance(data.get("providers"), dict):
            data.setdefault("local", {})
            if not isinstance(data["local"], dict):
                data["local"] = {}
            return data
    except Exception:
        pass
    return {"schema": SCHEMA, "providers": {}, "local": {}}


def _write_cache(home: Path, data: dict) -> None:
    path = cache_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows: a reader has the file open for a moment
            time.sleep(0.05 * (attempt + 1))
    os.replace(tmp, path)


@contextmanager
def _file_lock(path: Path, blocking: bool, timeout: float = LOCK_TIMEOUT):
    """Cross-process exclusive lock (fcntl on POSIX, msvcrt on Windows). Yields True when held, False when not."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    held = False
    try:
        deadline = time.monotonic() + (timeout if blocking else 0)
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.1)
        yield held
    finally:
        if held:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def _due(entry, max_age: float, now: float) -> bool:
    checked = num((entry or {}).get("checked"))
    return checked is None or not 0 <= now - checked <= max_age


def _stale_items(data: dict, providers: list, local_url: str, max_age: float, force: bool) -> tuple:
    now = time.time()
    due = [p for p in providers if force or _due(data["providers"].get(p["id"]), max_age, now)]
    local = data.get("local") or {}
    local_due = bool(local_url) and (force or local.get("url") != local_url or _due(local, max_age, now))
    return due, local_due


def _refresh(home: Path, config: dict, secrets: dict, providers: list, local_url: str, max_age: float,
             force: bool, blocking: bool) -> bool:
    """Fetch what is due and merge it into the cache under the cross-process lock. False if the lock was busy."""
    with _file_lock(cache_path(home).with_name("refresh.lock"), blocking=blocking) as held:
        if not held:
            return False
        data = read_cache(home)  # re-read: another process may have refreshed while we waited
        due, local_due = _stale_items(data, providers, local_url, max_age, force)
        if not due and not local_due:
            return True
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=max(1, len(due) + 1)) as pool:
            jobs = {p["id"]: (p, pool.submit(fetch_provider, p["id"], home, config, secrets)) for p in due}
            local_job = pool.submit(fetch_local, local_url) if local_due else None
            results = {}
            for pid, (p, job) in jobs.items():
                try:
                    results[pid] = (p, job.result())
                except Exception:  # fetchers catch their own errors; this is the last line of defence
                    results[pid] = (p, {**_blank(), "error": ERR_FETCH})
            try:
                local_up = local_job.result() if local_job else None
            except Exception:
                local_up = False
        data = read_cache(home)  # merge into the newest file, never over another writer's providers
        now = time.time()
        for pid, (p, reading) in results.items():
            entry = data["providers"].get(pid) if isinstance(data["providers"].get(pid), dict) else {}
            entry.update({"id": pid, "label": p["label"], "family": p["family"], "checked": now,
                          "error": reading["error"]})
            if reading["session"] is not None or reading["week"] is not None:
                entry["good"] = {k: reading[k] for k in ("session", "week", "session_resets", "week_resets", "notes")}
                entry["good"]["fetched"] = now
            data["providers"][pid] = entry
        if local_due:
            data["local"] = {"url": local_url, "up": local_up, "checked": now}
        data["schema"] = SCHEMA
        _write_cache(home, data)
        return True


def _refresh_background(home: Path, config: dict, secrets: dict, providers: list, local_url: str, max_age: float,
                        force: bool):
    key = str(home)
    with _thread_lock:
        if key in _bg_running:
            return
        _bg_running.add(key)

    def run():
        try:
            _refresh(home, config, secrets, providers, local_url, max_age, force, blocking=False)
        except Exception:
            pass
        finally:
            with _thread_lock:
                _bg_running.discard(key)

    threading.Thread(target=run, name="quota-status-refresh", daemon=True).start()


def get_snapshot(providers: list, *, home: Path | None = None, config: dict | None = None, local_url: str = "",
                 max_age: float = 300, mode: str = "sync", force: bool = False) -> dict:
    """Readings for `providers` (from resolve_providers) plus the local server, refreshed as needed.

    mode: "cache" never fetches; "background" returns the cache at once and refreshes due items in a daemon thread
    (skipped while another refresh holds the lock); "sync" refreshes due items before returning (waits for another
    process's refresh instead of repeating it). An item is due when its last CHECK (success or failure) is older
    than max_age seconds, or always with force=True.

    Returns {"providers": [entry...], "local": {"url", "up", "checked"} or None}. Each entry:
      id, label, family, checked (last attempt, epoch s), error (last attempt: None or a fixed string),
      good: {session, week, session_resets, week_resets, notes, fetched} from the last SUCCESSFUL check, or None.
    A failed check never erases the last good reading; callers decide how old a reading may be (good.fetched).
    """
    home = Path(home) if home else hermes_home()
    config = load_config() if config is None else config
    local_url = local_url.strip() if isinstance(local_url, str) else ""
    if mode not in ("cache", "background", "sync"):
        raise ValueError("mode must be cache, background or sync")
    if mode != "cache":
        due, local_due = _stale_items(read_cache(home), providers, local_url, max_age, force)
        if due or local_due:
            # Secrets are resolved here, in the caller's thread: a multiplexed gateway scopes them per profile with
            # context variables, which a background thread would not inherit.
            secrets = {"ollama_key": _ollama_key()} if any(p["id"] == "ollama-cloud" for p in due) else {}
            if mode == "background":
                _refresh_background(home, config, secrets, providers, local_url, max_age, force)
            else:
                _refresh(home, config, secrets, providers, local_url, max_age, force, blocking=True)
    data = read_cache(home)
    entries = []
    for p in providers:
        entry = data["providers"].get(p["id"]) if isinstance(data["providers"].get(p["id"]), dict) else {}
        good = entry.get("good") if isinstance(entry.get("good"), dict) else None
        entries.append({"id": p["id"], "label": p["label"], "family": p["family"],
                        "checked": num(entry.get("checked")), "error": entry.get("error") if entry else None,
                        "good": good})
    local = data.get("local") or {}
    return {"providers": entries,
            "local": local if local_url and local.get("url") == local_url else None}


# ------------------------------------------------------------------------------------------------------- CLI

def report_lines(snapshot: dict, tz: str | None = None, max_age: float = 1200, local_label: str = "") -> list:
    """Plain-text lines, e.g. 'Claude session 12% used, week 40% used (resets Fri 3:00 PM PST)'."""
    lines = []
    now = time.time()
    pct = lambda v: "n/a" if v is None else f"{v:.0f}% used"
    for e in snapshot["providers"]:
        g = e.get("good")
        if not g or not 0 <= now - (num(g.get("fetched")) or 0) <= max_age:
            lines.append(f"{e['label']} session n/a, week n/a ({e.get('error') or 'no recent reading'})")
            continue
        resets = format_reset(g.get("session_resets"), tz)
        notes = ", ".join(g.get("notes") or [])
        lines.append(f"{e['label']} session {pct(g.get('session'))}, week {pct(g.get('week'))}"
                     + (f" (session resets {resets})" if resets else "") + (f", {notes}" if notes else ""))
    local = snapshot.get("local")
    if local:
        lines.append(f"{local_label or 'Local server'}: " + ("up" if local.get("up") else "DOWN" if local.get("up") is False else "unknown"))
    return lines


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Print subscription quota (percent used). Read-only, no LLM calls.")
    parser.add_argument("--refresh", action="store_true", help="ignore the cache and ask the providers now")
    parser.add_argument("--plugin", default="usage-chip", help="plugin whose settings to use (default usage-chip)")
    args = parser.parse_args(argv)
    config = load_config()
    settings = plugin_settings(config, args.plugin)
    providers = resolve_providers(config, settings.get("providers"))
    if not providers:
        print("No supported subscription providers found in this profile's config.")
        return 1
    snap = get_snapshot(providers, config=config, local_url=str(settings.get("local_health_url") or ""),
                        max_age=0 if args.refresh else 300, mode="sync", force=args.refresh)
    tz = display_timezone(config, str(settings.get("timezone") or ""))
    for line in report_lines(snap, tz, local_label=str(settings.get("local_label") or "")):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
