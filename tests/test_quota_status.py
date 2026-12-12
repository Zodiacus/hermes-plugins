"""Tests for shared/quota_status.py (run from the repo root: tools/hpy -m unittest discover -s tests -v)."""
import http.server
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("quota_status_under_test", ROOT / "shared" / "quota_status.py")
qs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qs)

DIRECTSDK = "claude-subscription-directsdk-experimental"
CONFIG = {
    "model": {"provider": DIRECTSDK, "default": "claude-opus"},
    "fallback_model": [{"provider": DIRECTSDK}, {"provider": "openai-codex"}, {"provider": "ollama-cloud"}],
    "auxiliary": {"vision": {"provider": "custom", "fallback_chain": [{"provider": "ollama-cloud"}]}},
    "timezone": "America/Los_Angeles",
}


def usage_json(session=12, week=40, details=("Extra usage: off",)):
    return json.dumps({"windows": [
        {"label": "Current session", "used_percent": session, "resets_at": "2030-01-01T10:00:00Z"},
        {"label": "Current week (all models)", "used_percent": week, "resets_at": "2030-01-05T10:00:00"},
    ], "details": list(details)})


class Helpers(unittest.TestCase):
    def test_num(self):
        self.assertEqual(qs.num(5), 5.0)
        for bad in (True, float("nan"), float("inf"), 10 ** 400, "5", None):
            self.assertIsNone(qs.num(bad))

    def test_parse_utc_and_norm(self):
        self.assertEqual(qs.norm_reset("2030-01-01T10:00:00"), "2030-01-01T10:00:00+00:00")  # offset-less = UTC
        self.assertEqual(qs.norm_reset("2030-01-01T02:00:00-08:00"), "2030-01-01T10:00:00+00:00")
        self.assertEqual(qs.norm_reset("2030-01-01T10:00:00Z"), "2030-01-01T10:00:00+00:00")
        for bad in ("", "soon", None, 5):
            self.assertIsNone(qs.norm_reset(bad))

    def test_format_reset_and_timezone(self):
        self.assertEqual(qs.format_reset("2030-01-01T20:30:00Z", "America/Los_Angeles"), "Tue 12:30 PM PST")
        self.assertEqual(qs.format_reset("bad", "America/Los_Angeles"), "")
        self.assertEqual(qs.display_timezone(CONFIG), "America/Los_Angeles")
        self.assertEqual(qs.display_timezone(CONFIG, "Europe/Paris"), "Europe/Paris")
        self.assertEqual(qs.display_timezone(CONFIG, "Not/AZone"), "America/Los_Angeles")
        self.assertIsNone(qs.display_timezone({}, ""))

    def test_family(self):
        cases = {
            # a known provider id decides, whatever the model
            ("anthropic", ""): "Claude", (DIRECTSDK, "gpt-6"): "Claude", ("ANTHROPIC", "x"): "Claude",
            ("openai-codex", ""): "Codex", ("openai-codex", "claude-x"): "Codex",
            ("ollama-cloud", "kimi"): "Ollama", ("ollama-cloud", "gpt-oss:120b"): "Ollama",
            ("ollama-cloud", "claude-like"): "Ollama",
            # provider aliases containing claude
            ("custom:Claude-proxy", "x"): "Claude", ("claude-team", ""): "Claude",
            # other named providers are billed elsewhere
            ("openrouter", "openai/gpt-6"): "", ("openrouter", "anthropic/claude-x"): "", ("openai", "gpt-6"): "",
            ("gemini", "gemini-3"): "", ("nous", "hermes-5"): "",
            # no provider or a custom endpoint: judge by model name
            ("custom", "anthropic/CLAUDE-x"): "Claude", ("custom:local", "gpt-6.1-sol"): "Codex",
            ("", "codex-mini"): "Codex", ("", "gpt-oss-20b"): "", ("custom", "qwen"): "", ("", ""): "",
            (None, None): ""}
        for (provider, model), want in cases.items():
            self.assertEqual(qs.family(provider, model), want, (provider, model))

    def test_plugin_settings(self):
        cfg = {"plugins": {"entries": {"usage-chip": {"settings": {"red": 95}}}}}
        self.assertEqual(qs.plugin_settings(cfg, "usage-chip"), {"red": 95})
        for bad in ({}, {"plugins": None}, {"plugins": {"entries": []}}, {"plugins": {"entries": {"usage-chip": 3}}}):
            self.assertEqual(qs.plugin_settings(bad, "usage-chip"), {})


class Providers(unittest.TestCase):
    def test_auto_detects_routes_in_display_order(self):
        got = qs.resolve_providers(CONFIG)
        self.assertEqual([p["id"] for p in got], [DIRECTSDK, "openai-codex", "ollama-cloud"])
        self.assertEqual([p["family"] for p in got], ["Claude", "Codex", "Ollama"])
        self.assertEqual(qs.FAMILIES, ("Claude", "Codex", "Ollama"))

    def test_explicit_known_id_case_normalized(self):
        got = qs.resolve_providers({}, ["OpenAI-Codex", "openai-codex"])
        self.assertEqual(got, [{"id": "openai-codex", "label": "Codex", "family": "Codex"}])

    def test_every_configured_claude_account_kept_with_distinct_labels(self):
        # DirectSDK and anthropic can be two different logins: both are tracked (review finding 3)
        cfg = {"model": {"provider": "anthropic"}, "delegation": {"provider": DIRECTSDK}}
        got = qs.resolve_providers(cfg)
        self.assertEqual([p["id"] for p in got], [DIRECTSDK, "anthropic"])
        self.assertEqual([p["label"] for p in got], ["Claude", "Claude (anthropic)"])
        self.assertEqual({p["family"] for p in got}, {"Claude"})
        got = qs.resolve_providers({}, [{"id": "anthropic", "label": "Work"}, {"id": "openai-codex", "label": "Work"}])
        self.assertEqual([p["label"] for p in got], ["Work", "Work (openai-codex)"])

    def test_auto_discovery_is_case_insensitive(self):
        # finding 6: Hermes accepts ANTHROPIC; discovery must too, or the route is never tracked
        cfg = {"delegation": {"provider": "ANTHROPIC"}, "model": {"provider": " Ollama-Cloud "}}
        self.assertEqual([p["id"] for p in qs.resolve_providers(cfg)], ["anthropic", "ollama-cloud"])

    def test_observed_providers_join_auto_but_not_explicit(self):
        # finding 5: a provider seen at runtime (e.g. after /model) is tracked even if not in the saved config
        cfg = {"model": {"provider": "custom:local"}}
        self.assertEqual(qs.resolve_providers(cfg), [])
        self.assertEqual([p["id"] for p in qs.resolve_providers(cfg, None, ("Ollama-Cloud", "", "openrouter"))],
                         ["ollama-cloud"])
        self.assertEqual([p["id"] for p in qs.resolve_providers(cfg, ["openai-codex"], ("ollama-cloud",))],
                         ["openai-codex"])

    def test_model_map_and_fallback_providers(self):
        cfg = {"delegation": {"backend": "model_map", "backends": {"model_map": {"options": [
            {"name": "code", "provider": "openai-codex"}]}}}, "fallback_providers": ["ollama-cloud", None, 3]}
        self.assertEqual([p["id"] for p in qs.resolve_providers(cfg)], ["openai-codex", "ollama-cloud"])

    def test_unsupported_and_malformed_config(self):
        self.assertEqual(qs.resolve_providers({"model": {"provider": "openrouter"}}), [])
        for bad in ({}, {"model": "x", "fallback_model": None, "delegation": [], "auxiliary": "x"},
                    {"fallback_model": {"provider": "openai-codex"}}):
            qs.resolve_providers(bad)  # never raises

    def test_explicit_list(self):
        got = qs.resolve_providers(CONFIG, ["openai-codex", {"id": "anthropic", "label": "Work Claude"},
                                            {"id": "my-provider"}, "openai-codex", "", 5])
        self.assertEqual(got, [{"id": "openai-codex", "label": "Codex", "family": "Codex"},
                               {"id": "anthropic", "label": "Work Claude", "family": "Claude"},
                               {"id": "my-provider", "label": "my-provider", "family": ""}])


class Fetch(unittest.TestCase):
    def run_usage(self, stdout="", code=0, config=None, env=None, provider=DIRECTSDK, stderr=""):
        calls = []

        def fake(argv, **kw):
            calls.append(kw)
            return subprocess.CompletedProcess(argv, code, stdout=stdout, stderr=stderr)
        with patch.object(qs, "_hermes_argv", lambda a: ["hermes", *a]), patch.object(qs.subprocess, "run", fake), \
                patch.dict(os.environ, env or {}, clear=False):
            out = qs.fetch_hermes_usage(provider, Path("/tmp/profile-x"), config or {})
        return out, calls

    def test_windows_parsed(self):
        out, calls = self.run_usage(usage_json())
        self.assertEqual((out["session"], out["week"], out["error"]), (12.0, 40.0, None))
        self.assertEqual(out["week_resets"], "2030-01-05T10:00:00+00:00")
        self.assertEqual(out["notes"], ["Extra usage: off"])
        self.assertEqual(calls[0]["env"]["HERMES_HOME"], "/tmp/profile-x")

    def test_failures_are_fixed_strings(self):
        for stdout, code in (("", 1), ("not json", 0), (json.dumps({"windows": []}), 0)):
            out, _ = self.run_usage(stdout, code)
            self.assertIsNone(out["session"])
            self.assertIn(out["error"], (qs.ERR_FETCH, qs.ERR_EMPTY))
        out, _ = self.run_usage(usage_json(session=float("nan"), week=1e400))
        self.assertEqual(out["error"], qs.ERR_EMPTY)

    def test_login_without_windows_is_permanent_error(self):
        # `hermes usage --json` for an Anthropic API-key login: exit 0, no windows, unavailable_reason set
        doc = json.dumps({"windows": [], "details": [], "unavailable_reason":
                          "Anthropic account limits are only available for OAuth-backed Claude accounts."})
        out, _ = self.run_usage(doc, provider="anthropic")
        self.assertEqual(out["error"], qs.ERR_UNSUPPORTED)
        self.assertIn(qs.ERR_UNSUPPORTED, qs.PERMANENT_ERRORS)
        self.assertNotIn(qs.ERR_FETCH, qs.PERMANENT_ERRORS)
        self.assertNotIn(qs.ERR_EMPTY, qs.PERMANENT_ERRORS)
        out, _ = self.run_usage(json.dumps({"windows": [], "unavailable_reason": "  "}), provider="anthropic")
        self.assertEqual(out["error"], qs.ERR_EMPTY)

    def test_other_unavailable_reasons_are_transient(self):
        # finding 1: DirectSDK reports timeouts through unavailable_reason with exit 0; that must stay transient
        for reason in ("Claude Code did not answer in time",
                       "Claude Code gave no usage answer (needs a version with get_usage)",
                       "Anthropic account limits are only available for OAuth-backed Claude accounts."):
            with self.subTest(reason=reason):
                out, _ = self.run_usage(json.dumps({"windows": [], "unavailable_reason": reason}))  # DirectSDK
                self.assertEqual(out["error"], qs.ERR_FETCH)
        out, _ = self.run_usage(json.dumps({"windows": [], "unavailable_reason": "rate limited"}), provider="anthropic")
        self.assertEqual(out["error"], qs.ERR_FETCH)

    def test_exit_1_causes(self):
        # the stderr lines `hermes usage` prints (checked on a real install)
        cases = {"No account usage available for provider 'anthropic': no credential is configured for it.":
                 qs.ERR_NO_LOGIN,
                 "No account usage available for provider 'nous': the provider has no usage endpoint.": qs.ERR_UNSUPPORTED,
                 "No account usage available for provider 'openai-codex': the fetch failed: HTTP 503": qs.ERR_FETCH,
                 "No account usage available for provider 'x': every configured credential is cooling down or disabled.":
                 qs.ERR_FETCH, "": qs.ERR_FETCH}
        for stderr, want in cases.items():
            with self.subTest(stderr=stderr):
                out, _ = self.run_usage("", code=1, stderr=stderr)
                self.assertEqual(out["error"], want)
        self.assertIn(qs.ERR_NO_LOGIN, qs.PERMANENT_ERRORS)

    def test_notes_allowlisted(self):
        out, _ = self.run_usage(usage_json(details=("Extra usage: on", "You have 3 resets banked (expire soon)",
                                                    "Account: secret@example.com", 7)))
        self.assertEqual(out["notes"], ["Extra usage: ON", "3 resets banked"])

    def test_inherited_claude_token_dropped_only_with_config_dir(self):
        env = {"CLAUDE_CODE_OAUTH_TOKEN": "stale"}
        _, calls = self.run_usage(usage_json(), env=env)
        self.assertEqual(calls[0]["env"].get("CLAUDE_CODE_OAUTH_TOKEN"), "stale")
        cfg = {"plugins": {"entries": {DIRECTSDK: {"settings": {"claude_config_dir": "/x"}}}}}
        _, calls = self.run_usage(usage_json(), config=cfg, env=env)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", calls[0]["env"])
        self.assertEqual(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"), None)  # parent env untouched

    def test_ollama_without_key_sends_nothing(self):
        with patch.object(qs.urllib.request, "build_opener", side_effect=AssertionError("no request")):
            self.assertEqual(qs.fetch_ollama("")["error"], qs.ERR_NO_KEY)


class _Handler(http.server.BaseHTTPRequestHandler):
    routes = {}
    seen_auth = []

    def do_GET(self):
        _Handler.seen_auth.append((self.path, self.headers.get("Authorization")))
        status, headers, body = self.routes.get(self.path, (404, {}, b""))
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _Handler.seen_auth.clear()

    def test_ollama_balance(self):
        body = {"included": {"session": {"remaining_percent": 75, "resets_at": "2030-01-01T00:00:00Z"},
                             "weekly": {"remaining_percent": 120}}, "purchased": {"balance_usd": 1.5}}
        _Handler.routes = {"/api/balance": (200, {}, json.dumps(body).encode())}
        with patch.object(qs, "OLLAMA_BALANCE_URL", self.base + "/api/balance"):
            out = qs.fetch_ollama("k-123")
        self.assertEqual((out["session"], out["week"]), (25.0, 0.0))  # clamped to 0..100
        self.assertEqual(out["notes"], ["Purchased balance $1.50"])
        self.assertEqual(_Handler.seen_auth, [("/api/balance", "Bearer k-123")])

    def test_ollama_redirect_never_resends_key(self):
        _Handler.routes = {"/api/balance": (302, {"Location": self.base + "/elsewhere"}, b""),
                           "/elsewhere": (200, {}, b"{}")}
        with patch.object(qs, "OLLAMA_BALANCE_URL", self.base + "/api/balance"):
            out = qs.fetch_ollama("k-123")
        self.assertEqual(out["error"], qs.ERR_FETCH)
        self.assertEqual([p for p, _ in _Handler.seen_auth], ["/api/balance"])

    def test_local_health(self):
        _Handler.routes = {"/health": (200, {}, b"ok"), "/sick": (503, {}, b"")}
        self.assertIs(qs.fetch_local(self.base + "/health"), True)
        self.assertIs(qs.fetch_local(self.base + "/sick"), False)
        self.assertIs(qs.fetch_local("http://127.0.0.1:1/nothing"), False)
        self.assertIsNone(qs.fetch_local(""))


class Snapshot(unittest.TestCase):
    PROVIDERS = [{"id": DIRECTSDK, "label": "Claude", "family": "Claude"},
                 {"id": "openai-codex", "label": "Codex", "family": "Codex"}]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.calls = []
        self.results = {DIRECTSDK: {"session": 10.0, "week": 20.0}, "openai-codex": {"session": 1.0, "week": 2.0}}

    def fake_fetch(self, pid, home, config, secrets):
        self.calls.append(pid)
        r = qs._blank()
        res = self.results[pid]
        if isinstance(res, str):
            r["error"] = res
        else:
            r.update(res)
        return r

    def snap(self, **kw):
        kw.setdefault("config", {})
        with patch.object(qs, "fetch_provider", self.fake_fetch):
            return qs.get_snapshot(self.PROVIDERS, home=self.home, **kw)

    def test_sync_then_cached(self):
        s = self.snap()
        self.assertEqual(sorted(self.calls), sorted([DIRECTSDK, "openai-codex"]))
        self.assertEqual(s["providers"][0]["good"]["session"], 10.0)
        self.assertIsNone(s["local"])
        self.snap(max_age=300)
        self.assertEqual(len(self.calls), 2)  # fresh: no new fetch
        self.snap(max_age=300, force=True)
        self.assertEqual(len(self.calls), 4)

    def test_cache_mode_never_fetches(self):
        s = self.snap(mode="cache")
        self.assertEqual(self.calls, [])
        self.assertIsNone(s["providers"][0]["good"])

    def test_failure_keeps_last_good_reading(self):
        self.snap()
        good_at = self.snap(mode="cache")["providers"][0]["good"]["fetched"]
        self.results[DIRECTSDK] = qs.ERR_FETCH
        s = self.snap(force=True)
        e = s["providers"][0]
        self.assertEqual(e["error"], qs.ERR_FETCH)
        self.assertEqual(e["good"]["session"], 10.0)
        self.assertEqual(e["good"]["fetched"], good_at)
        self.assertGreaterEqual(e["checked"], good_at)

    def test_failed_check_not_retried_until_due(self):
        self.results[DIRECTSDK] = qs.ERR_FETCH
        self.snap()
        self.snap(max_age=300)
        self.assertEqual(self.calls.count(DIRECTSDK), 1)

    def test_merge_keeps_other_writers_providers(self):
        self.snap()
        self.results["ollama-cloud"] = {"session": 5.0, "week": 6.0}
        with patch.object(qs, "fetch_provider", self.fake_fetch):
            qs.get_snapshot([{"id": "ollama-cloud", "label": "Ollama", "family": "Ollama"}], home=self.home, config={})
        data = json.loads(qs.cache_path(self.home).read_text())
        self.assertEqual(set(data["providers"]), {DIRECTSDK, "openai-codex", "ollama-cloud"})
        self.assertEqual(data["providers"][DIRECTSDK]["good"]["session"], 10.0)

    def test_fetcher_exception_becomes_fixed_error(self):
        def boom(pid, home, config, secrets):
            raise RuntimeError("token sk-secret-123 leaked")
        with patch.object(qs, "fetch_provider", boom):
            s = qs.get_snapshot(self.PROVIDERS, home=self.home, config={})
        self.assertEqual([e["error"] for e in s["providers"]], [qs.ERR_FETCH, qs.ERR_FETCH])
        self.assertNotIn("sk-secret", qs.cache_path(self.home).read_text())

    def test_corrupt_or_other_schema_cache_ignored(self):
        path = qs.cache_path(self.home)
        path.parent.mkdir(parents=True)
        for text in ("not json", json.dumps({"schema": 99, "providers": {}}), json.dumps([1, 2])):
            path.write_text(text)
            self.assertIsNone(self.snap(mode="cache")["providers"][0]["good"])
        self.snap()
        self.assertEqual(json.loads(path.read_text())["schema"], qs.SCHEMA)

    def test_local_server(self):
        with patch.object(qs, "fetch_local", return_value=True) as local:
            s = self.snap(local_url="http://192.0.2.10/health")
            self.assertEqual((s["local"]["up"], s["local"]["url"]), (True, "http://192.0.2.10/health"))
            self.snap(local_url="http://192.0.2.10/health")
            self.assertEqual(local.call_count, 1)
            self.snap(local_url="http://192.0.2.11/health")  # changed URL -> checked again
            self.assertEqual(local.call_count, 2)
        self.assertIsNone(self.snap(mode="cache")["local"])  # no URL requested -> no local entry

    def test_background_returns_immediately(self):
        gate = threading.Event()

        def slow(pid, home, config, secrets):
            gate.wait(5)
            return self.fake_fetch(pid, home, config, secrets)
        with patch.object(qs, "fetch_provider", slow):
            start = time.monotonic()
            s = qs.get_snapshot(self.PROVIDERS, home=self.home, config={}, mode="background")
            self.assertLess(time.monotonic() - start, 1)
            self.assertIsNone(s["providers"][0]["good"])
            qs.get_snapshot(self.PROVIDERS, home=self.home, config={}, mode="background")  # no second thread
            gate.set()
            for _ in range(100):
                if qs.get_snapshot(self.PROVIDERS, home=self.home, config={}, mode="cache")["providers"][0]["good"]:
                    break
                time.sleep(0.05)
        self.assertEqual(sorted(self.calls), sorted([DIRECTSDK, "openai-codex"]))

    def test_concurrent_sync_fetches_once(self):
        def slow(pid, home, config, secrets):
            time.sleep(0.3)
            return self.fake_fetch(pid, home, config, secrets)
        with patch.object(qs, "fetch_provider", slow):
            threads = [threading.Thread(target=qs.get_snapshot, args=(self.PROVIDERS,),
                                        kwargs={"home": self.home, "config": {}}) for _ in range(6)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        self.assertEqual(sorted(self.calls), sorted([DIRECTSDK, "openai-codex"]))

    def test_secrets_resolved_in_caller_thread(self):
        seen = []
        providers = [{"id": "ollama-cloud", "label": "Ollama", "family": "Ollama"}]
        self.results["ollama-cloud"] = {"session": 1.0, "week": 1.0}

        def key():
            seen.append(threading.current_thread() is threading.main_thread())
            return "k"
        with patch.object(qs, "_ollama_key", key), patch.object(qs, "fetch_provider", self.fake_fetch):
            qs.get_snapshot(providers, home=self.home, config={}, mode="background")
            for _ in range(100):
                if self.calls:
                    break
                time.sleep(0.02)
        self.assertEqual(seen, [True])

    def test_bad_mode(self):
        with self.assertRaises(ValueError):
            qs.get_snapshot(self.PROVIDERS, home=self.home, config={}, mode="later")

    def test_report_lines(self):
        s = self.snap()
        s["local"] = {"up": False}
        lines = qs.report_lines(s, "America/Los_Angeles", local_label="gpu-box")
        self.assertTrue(lines[0].startswith("Claude session 10% used, week 20% used"))
        self.assertEqual(lines[-1], "gpu-box: DOWN")
        s["providers"][1]["good"]["fetched"] -= 5000
        self.assertIn("Codex session n/a", qs.report_lines(s)[1])


class Lock(unittest.TestCase):
    def test_lock_held_by_other_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.lock"
            holder = subprocess.Popen([sys.executable, "-c", (
                "import sys, time, importlib.util as u\n"
                f"s=u.spec_from_file_location('q', {str(ROOT / 'shared' / 'quota_status.py')!r}); m=u.module_from_spec(s); s.loader.exec_module(m)\n"
                f"cm=m._file_lock(__import__('pathlib').Path({str(path)!r}), blocking=False); assert cm.__enter__()\n"
                "print('held', flush=True); time.sleep(3)")], stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline().strip(), "held")
                with qs._file_lock(path, blocking=False) as held:
                    self.assertFalse(held)
                with qs._file_lock(path, blocking=True, timeout=0.3) as held:
                    self.assertFalse(held)
            finally:
                holder.kill()
                holder.wait()
            with qs._file_lock(path, blocking=False) as held:
                self.assertTrue(held)


class VendoredCopies(unittest.TestCase):
    def test_copies_match_shared(self):
        r = subprocess.run([sys.executable, str(ROOT / "tools" / "sync_shared.py"), "--check"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
