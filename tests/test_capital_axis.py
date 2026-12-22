"""The Capital deployed chart's axis top ignores a one-day spike (app.js
``capitalAxisPeak``). Runs the real function through Node."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import unittest

APP_JS = os.path.join(os.path.dirname(__file__), "..", "wheel", "static", "app.js")
NODE = shutil.which("node")


def _read_app_js() -> str:
    with open(APP_JS, encoding="utf-8") as handle:
        return handle.read()


def _function(source: str, name: str) -> str:
    match = re.search(r"^function " + re.escape(name) + r"\(.*?^\}\r?$", source, re.S | re.M)
    if not match:
        raise AssertionError(f"{name} not found in app.js")
    return match.group(0)


def _constant(source: str, name: str) -> str:
    match = re.search(r"^const " + re.escape(name) + r" = [^;]+;", source, re.M)
    if not match:
        raise AssertionError(f"{name} not found in app.js")
    return match.group(0)


@unittest.skipUnless(NODE, "node is required to run app.js helpers")
class CapitalAxisPeakTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = _read_app_js()
        cls.script_head = _constant(source, "CAPITAL_OUTLIER_RATIO") + "\n" + _function(source, "capitalAxisPeak")

    def _peak(self, totals: list[float]) -> float:
        script = self.script_head + "\nprocess.stdout.write(String(capitalAxisPeak(JSON.parse(process.argv[1]))));\n"
        result = subprocess.run([NODE, "-e", script, json.dumps(totals)], capture_output=True, text=True, check=True)
        return float(result.stdout)

    def test_one_day_assignment_spike_is_left_off_the_scale(self):
        # Wheel Trading: $236k for one day, about $13k on the days either side.
        self.assertEqual(self._peak([236323.5, 13124.51, 13124.51, 13124.51, 0.01]), 13124.51)

    def test_steady_account_keeps_its_highest_day(self):
        self.assertEqual(self._peak([10000.0, 9000.0, 8000.0]), 10000.0)

    def test_exactly_three_times_is_not_a_spike(self):
        self.assertEqual(self._peak([30.0, 10.0]), 30.0)

    def test_just_over_three_times_is_a_spike(self):
        self.assertEqual(self._peak([31.0, 10.0]), 10.0)

    def test_empty_or_zero_days_give_zero(self):
        self.assertEqual(self._peak([]), 0.0)
        self.assertEqual(self._peak([0.0, 0.0]), 0.0)

    def test_single_day_is_its_own_peak(self):
        self.assertEqual(self._peak([5000.0]), 5000.0)


if __name__ == "__main__":
    unittest.main()
