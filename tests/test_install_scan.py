"""Each plugin passes the security scan `hermes plugins install` runs on community plugins (clean verdict)."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ("quota-guard", "usage-chip", "write-guard", "routing-context")

try:
    from hermes_cli.plugins_install_scan import scan_plugin, should_allow_plugin_install
except ImportError:  # pragma: no cover - needs a Hermes install (run with tools/hpy)
    scan_plugin = None


@unittest.skipIf(scan_plugin is None, "Hermes not importable; run with tools/hpy")
class InstallScanTests(unittest.TestCase):
    def test_every_plugin_installs_without_confirmation(self):
        for plugin in PLUGINS:
            with self.subTest(plugin=plugin):
                result = scan_plugin(ROOT / plugin, source=f"example/hermes-plugins/{plugin}")
                allowed, reason = should_allow_plugin_install(result)
                findings = [(f.pattern_id, f.file, f.line) for f in result.findings]
                self.assertIs(allowed, True, f"{reason}: {findings}")


if __name__ == "__main__":
    unittest.main()
