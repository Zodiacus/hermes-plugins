"""Runs the tripwire scenario suite (tests/tripwire_scenarios.py) in a subprocess and fails if any scenario fails.

The tripwire is a standalone root tool, not a Hermes plugin: it uses only the Python standard library, so this test
needs no Hermes install. It never sends anything (the scenarios use --print) and only writes to a temp folder.
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

SCENARIOS = Path(__file__).resolve().parent / "tripwire_scenarios.py"


@unittest.skipUnless(sys.platform.startswith("linux") and hasattr(os, "fwalk"), "the tripwire is Linux-only")
class TripwireScenarios(unittest.TestCase):
    def test_all_scenarios_pass(self):
        r = subprocess.run([sys.executable, "-I", str(SCENARIOS)], capture_output=True, text=True, timeout=600)
        failed = [line for line in r.stdout.splitlines() if line.startswith("FAIL")]
        summary = (r.stdout.strip().splitlines() or ["(no output)"])[-1]
        self.assertEqual(r.returncode, 0, f"{summary}\n" + "\n".join(failed) + f"\n{r.stderr[-2000:]}")
        self.assertIn(", 0 failed", summary)


if __name__ == "__main__":
    unittest.main()
