"""Path-loaded dashboard API tests: isolated homes, real shared-cache behavior, no network."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def reading(session=12, week=34, error=None, notes=None):
    return dict(session=session, week=week, session_resets="2030-01-02T03:04:00",
                week_resets="2030-01-08T03:04:00Z", notes=notes or [], error=error)


class UsageChipAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, HERMES_HOME=self.tmp.name)
        self.env.start()
        self.addCleanup(self.env.stop)
        path = ROOT / "usage-chip" / "dashboard" / "plugin_api.py"
        self.assertTrue(path.is_file(), "dashboard backend must exist")
        spec = importlib.util.spec_from_file_location("usage_chip_test_api", path)
        self.api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.api)
        self.q = self.api.quota_status
        self.settings = {"providers": ["openai-codex", "anthropic"]}
        self.config = {"plugins": {"entries": {"usage-chip": {"settings": self.settings}}}}
        for target, value in (("load_config", self.config), ("hermes_home", Path(self.tmp.name))):
            p = patch.object(self.q, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        self.fetch = patch.object(self.q, "fetch_provider", side_effect=lambda *a: reading()).start()
        self.local_fetch = patch.object(self.q, "fetch_local", return_value=None).start()
        self.addCleanup(patch.stopall)

    def test_v3_shape_order_and_utc(self):
        d = self.api.usage()
        self.assertEqual(d["v"], 3)
        self.assertEqual([p["id"] for p in d["providers"]], ["openai-codex", "anthropic"])
        self.assertEqual([p["label"] for p in d["providers"]], ["Codex", "Claude"])
        self.assertEqual(d["providers"][0]["session"], 12)
        self.assertEqual(d["providers"][0]["session_resets"], "2030-01-02T03:04:00+00:00")
        self.assertIsNone(d["local"])
        self.assertIsNone(d["tz"])
        self.assertEqual(d["thresholds"], {"session": 70, "week": 80, "red": 90})
        snap = self.q.get_snapshot(self.q.resolve_providers(self.config, self.settings["providers"]), mode="cache")
        self.assertEqual(d["fetched"], max(p["checked"] for p in snap["providers"]))
        json.dumps(d, allow_nan=False)

    def test_settings_and_cache_ttl(self):
        self.settings.update(providers=[{"id": "openai-codex", "label": "Coding"}],
                             local_label="gpu-box", local_health_url="http://192.0.2.10:8080/health",
                             timezone="Europe/Paris", warn_session=60, warn_week=75, red=95,
                             refresh_minutes=2)
        with patch.object(self.q, "fetch_local", return_value=True) as local:
            d = self.api.usage()
            self.assertEqual(d["local"], {"label": "gpu-box", "up": True})
            local.assert_called_once_with(self.settings["local_health_url"])
        self.assertEqual(d["tz"], "Europe/Paris")
        self.assertEqual(d["thresholds"], {"session": 60, "week": 75, "red": 95})
        self.assertEqual([p["label"] for p in d["providers"]], ["Coding"])
        self.assertEqual(self.fetch.call_count, 1)
        with patch.object(self.q.time, "time", return_value=d["fetched"] + 119):
            self.api.usage()
        self.assertEqual(self.fetch.call_count, 1)
        with patch.object(self.q.time, "time", return_value=d["fetched"] + 121):
            self.api.usage()
        self.assertEqual(self.fetch.call_count, 2)

    def test_timezone_config_and_local_hidden_without_url(self):
        self.config["timezone"] = "Asia/Tokyo"
        self.settings["local_label"] = "gpu-box"
        with patch.object(self.q, "fetch_local") as local:
            d = self.api.usage()
        self.assertIsNone(d["local"])
        local.assert_not_called()
        self.assertEqual(d["tz"], "Asia/Tokyo")

    def test_partial_failure_is_latest_check_not_old_good(self):
        self.api.usage()
        self.fetch.side_effect = lambda pid, *a: reading(error="sk-secret-provider") if pid == "anthropic" else reading(20, 40)
        d = self.api.usage(refresh=True)
        self.assertNotIn("fallback", d)
        self.assertEqual(d["providers"][0]["session"], 20)
        failed = d["providers"][1]
        self.assertIsNone(failed["session"])
        self.assertIsNone(failed["week"])
        self.assertEqual(failed["error"], "quota check failed")
        self.assertNotIn("sk-secret", json.dumps(d))

    def test_permanent_causes_shown_other_errors_generic(self):
        q = self.api.quota_status
        for error, shown in ((q.ERR_UNSUPPORTED, q.ERR_UNSUPPORTED), (q.ERR_NO_KEY, q.ERR_NO_KEY),
                             (q.ERR_EMPTY, "quota check failed"), ("anything else", "quota check failed")):
            with self.subTest(error=error):
                self.fetch.side_effect = (lambda e: lambda pid, *a: reading(None, None, error=e)
                                          if pid == "anthropic" else reading(20, 40))(error)
                d = self.api.usage(refresh=True)
                self.assertEqual(d["providers"][1]["error"], shown)

    def test_every_provider_permanently_unreadable_names_the_cause(self):
        # finding 8: an API-key-only Claude login must say why, not just "quota check failed"
        q = self.api.quota_status
        self.fetch.side_effect = lambda *a: reading(None, None, error=q.ERR_UNSUPPORTED)
        self.assertEqual(self.api.usage(refresh=True), {"error": q.ERR_UNSUPPORTED})
        self.fetch.side_effect = lambda pid, *a: reading(None, None, error=q.ERR_UNSUPPORTED if pid == "anthropic"
                                                         else q.ERR_NO_LOGIN)
        self.assertEqual(self.api.usage(refresh=True), {"error": "quota check failed"})  # mixed causes: generic
        self.fetch.side_effect = lambda pid, *a: reading(None, None, error=q.ERR_UNSUPPORTED if pid == "anthropic"
                                                         else q.ERR_FETCH)
        self.assertEqual(self.api.usage(refresh=True), {"error": "quota check failed"})  # a transient failure: generic

    def test_all_failed_returns_last_good_with_original_timestamp(self):
        good = self.api.usage()
        self.fetch.side_effect = lambda *a: reading(None, None, error="private failure")
        d = self.api.usage(refresh=True)
        self.assertTrue(d["fallback"])
        self.assertEqual(d["refresh_error"], "live quota check failed")
        self.assertEqual(d["providers"], good["providers"])
        self.assertEqual(d["fetched"], good["fetched"])
        self.assertTrue(self.api.usage()["fallback"])

    def test_never_good_fixed_error(self):
        self.fetch.side_effect = lambda *a: reading(None, None, error="sk-secret-provider")
        self.assertEqual(self.api.usage(), {"error": "quota check failed"})

    def test_exceptions_never_leak_and_preserve_good_data(self):
        self.fetch.side_effect = RuntimeError("sk-secret-exception-value")
        d = self.api.usage(refresh=True)
        self.assertEqual(d, {"error": "quota check failed"})
        self.fetch.side_effect = lambda *a: reading()
        good = self.api.usage(refresh=True)
        self.fetch.side_effect = RuntimeError("sk-secret-exception-value")
        d = self.api.usage(refresh=True)
        self.assertTrue(d["fallback"])
        self.assertEqual(d["providers"], good["providers"])
        self.assertNotIn("sk-secret", json.dumps(d))
        original = self.q.get_snapshot
        def broken(*a, **kw):
            if kw.get("mode") == "sync":
                raise RuntimeError("sk-secret-dashboard-exception")
            return original(*a, **kw)
        with patch.object(self.q, "get_snapshot", side_effect=broken):
            d = self.api.usage(refresh=True)
        self.assertTrue(d["fallback"])
        self.assertNotIn("sk-secret", json.dumps(d))

    def test_refresh_true_forces_new_check(self):
        self.api.usage()
        self.assertEqual(self.fetch.call_count, 2)
        self.api.usage()
        self.assertEqual(self.fetch.call_count, 2)
        self.api.usage(refresh=True)
        self.assertEqual(self.fetch.call_count, 4)

    def test_notes_are_allowlisted_and_rebuilt(self):
        notes = ["Extra usage: off", "Extra usage: ON", "Extra usage: unknown", "3 resets banked",
                 "Purchased balance $12.34", "sk-secret-provider-notes", "Purchased balance $Infinity"]
        self.fetch.side_effect = lambda *a: reading(notes=notes)
        d = self.api.usage()
        self.assertEqual(d["providers"][0]["notes"], notes[:5])
        self.assertNotIn("sk-secret", json.dumps(d))

    def test_nonfinite_numbers_and_malformed_settings_rejected(self):
        self.settings.update(warn_session=float("nan"), warn_week=float("inf"), red=True,
                             refresh_minutes=float("inf"), timezone="Not/AZone")
        for bad in (float("nan"), float("inf"), -float("inf"), True, 10 ** 400):
            with self.subTest(bad=type(bad).__name__):
                self.fetch.side_effect = lambda *a: reading(bad, 30)
                d = self.api.usage(refresh=True)
                self.assertIsNone(d["providers"][0]["session"])
                self.assertEqual(d["thresholds"], {"session": 70, "week": 80, "red": 90})
                self.assertIsNone(d["tz"])
                json.dumps(d, allow_nan=False)

    def test_no_providers_fixed_error_and_auto_detection(self):
        self.settings["providers"] = []
        self.assertEqual(self.api.usage(), {"error": "no supported providers"})
        self.config["model"] = {"provider": "openai-codex"}
        self.assertEqual([p["id"] for p in self.api.usage()["providers"]], ["openai-codex"])

    def test_cache_survives_backend_reload_and_fetched_is_max_checked(self):
        self.api.usage()
        cache_path = self.q.cache_path(Path(self.tmp.name))
        cache = json.loads(cache_path.read_text())
        cache["providers"]["openai-codex"]["checked"] = 100
        cache["providers"]["anthropic"]["checked"] = 200
        cache_path.write_text(json.dumps(cache))
        with patch.object(self.q.time, "time", return_value=201):
            self.assertEqual(self.api.usage()["fetched"], 200)
        self.fetch.side_effect = lambda *a: reading(None, None, error="failed")
        d = self.api.usage(refresh=True)
        self.assertTrue(d["fallback"])
        spec = importlib.util.spec_from_file_location("usage_chip_reloaded", ROOT / "usage-chip" / "dashboard" / "plugin_api.py")
        reloaded = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reloaded)
        with patch.object(reloaded.quota_status, "load_config", return_value=self.config), \
             patch.object(reloaded.quota_status, "hermes_home", return_value=Path(self.tmp.name)):
            again = reloaded.usage()
        self.assertEqual(again, d)

    def test_local_payload_only_accepts_booleans_and_uses_generic_default_label(self):
        self.settings["local_health_url"] = "http://192.0.2.10:8080/health"
        for value in (True, False, None, "private health detail", 1):
            with self.subTest(value=value):
                self.local_fetch.return_value = value
                d = self.api.usage(refresh=True)
                expected = value if isinstance(value, bool) else None
                self.assertEqual(d["local"], {"label": "Local server", "up": expected})
                self.assertNotIn("private health detail", json.dumps(d))
        self.fetch.side_effect = lambda *a: reading(None, None, error="failed")
        self.assertIsNone(self.api.usage(refresh=True)["local"]["up"])

    def test_endpoint_boolean_refresh(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.include_router(self.api.router)
        with TestClient(app) as client:
            self.assertEqual(client.get("/usage").status_code, 200)
            self.assertEqual(self.fetch.call_count, 2)
            client.get("/usage?refresh=false")
            self.assertEqual(self.fetch.call_count, 2)
            self.assertEqual(client.get("/usage?refresh=true").json()["v"], 3)
            self.assertEqual(self.fetch.call_count, 4)


if __name__ == "__main__":
    unittest.main()
