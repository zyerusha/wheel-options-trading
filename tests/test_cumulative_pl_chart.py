"""Cumulative Wheel P/L chart: realized and mark-to-market lines.

The backend's ``pnl_history`` (wheel/pnlhistory.py) carries one row per date
(cumulative ``realized_pl`` and ``total_pl``) plus a ``today`` valuation.
``pnlHistoryPoints`` in wheel/static/app.js turns it into the chart's points
and ``drawPnl`` draws two lines from them. These tests run the real function
with node and pin:

* every backend figure reaches the chart unchanged, to the cent;
* today's point comes last, flagged, and equals the backend's total;
* the backend payload is never mutated;
* render() feeds the chart ``pnl_history`` while Cash Flow / PPD keep the
  plain transaction series, so today's valuation is never a trade there.

Fixture values: the zafrir-ira 2026 view as the backend built it on
2026-12-20 (after the dividend split by ex-date).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import unittest

APP_JS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "wheel", "static", "app.js")

NODE = shutil.which("node")


def _extract_function(source: str, name: str) -> str:
    """Return the full text of top-level ``function name(...) { ... }``."""
    match = re.search(r"^function " + re.escape(name) + r"\(.*?^\}\r?$", source, re.S | re.M)
    if not match:
        raise AssertionError(f"{name} not found in app.js")
    return match.group(0)


def _read_app_js() -> str:
    with open(APP_JS, encoding="utf-8") as handle:
        return handle.read()


def _row(day: str, realized: float, unrealized: float) -> dict:
    return {
        "date": day,
        "option_realized_pl": 93735.33,
        "stock_realized_pl": 26730.8,
        "dividends_received": round(realized - 93735.33 - 26730.8, 2),
        "realized_pl": realized,
        "unrealized_stock_pl": unrealized,
        "total_pl": round(realized + unrealized, 2),
        "unpriced_tickers": [],
    }


ZAFRIR_HISTORY = {
    "rows": [
        _row("2026-12-17", 127093.35, -65112.28),
        _row("2026-12-18", 127093.35, -64735.94),
    ],
    "today": {
        "date": "2026-12-20",
        "option_realized_pl": 93735.33,
        "stock_realized_pl": 26730.8,
        "dividends_received": 6627.22,
        "realized_pl": 127093.35,
        "unrealized_stock_pl": -63434.53,
        "open_option_pl": -18175.97,
        "open_option_pl_marked": True,
        "rounding_adjustment": -0.01,
        "total_pl": 45482.84,
    },
    "warnings": [],
}


@unittest.skipUnless(NODE, "node is required to run app.js helpers")
class PnlHistoryPointsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.function_source = _extract_function(_read_app_js(), "pnlHistoryPoints")

    def _points(self, history) -> dict:
        script = (
            self.function_source
            + "\nconst input = JSON.parse(process.argv[1]);\n"
            + "const before = JSON.stringify(input);\n"
            + "const out = pnlHistoryPoints(input);\n"
            + "process.stdout.write(JSON.stringify({ out, unchanged: JSON.stringify(input) === before }));\n"
        )
        result = subprocess.run(
            [NODE, "-e", script, json.dumps(history)], capture_output=True, text=True, check=True
        )
        return json.loads(result.stdout)

    def test_rows_then_today_in_order(self):
        out = self._points(ZAFRIR_HISTORY)["out"]
        self.assertEqual([p["date"] for p in out], ["2026-12-17", "2026-12-18", "2026-12-20"])
        self.assertEqual([p["today"] for p in out], [False, False, True])

    def test_figures_pass_through_to_the_cent(self):
        out = self._points(ZAFRIR_HISTORY)["out"]
        self.assertEqual(out[1]["realized_pl"], 127093.35)
        self.assertEqual(out[1]["total_pl"], 62357.41)
        self.assertEqual(out[-1]["total_pl"], 45482.84)
        today = out[-1]
        self.assertAlmostEqual(
            today["realized_pl"] + today["unrealized_stock_pl"] + today["open_option_pl"] + today["rounding_adjustment"],
            today["total_pl"],
            places=6,
        )

    def test_input_is_not_mutated(self):
        self.assertTrue(self._points(ZAFRIR_HISTORY)["unchanged"])

    def test_no_today_point_for_a_historical_view(self):
        out = self._points({**ZAFRIR_HISTORY, "today": None})["out"]
        self.assertEqual([p["today"] for p in out], [False, False])

    def test_today_alone_still_plots(self):
        out = self._points({"rows": [], "today": ZAFRIR_HISTORY["today"], "warnings": []})["out"]
        self.assertEqual(len(out), 1)

    def test_missing_history_is_empty(self):
        self.assertEqual(self._points(None)["out"], [])


class CumulativePlWiringTests(unittest.TestCase):
    """Static checks on how render() and drawPnl() use the history."""

    @classmethod
    def setUpClass(cls):
        cls.source = _read_app_js()

    def test_chart_reads_pnl_history_and_cash_flow_keeps_pnl_series(self):
        self.assertIn("drawPnl(data.pnl_history);", self.source)
        self.assertRegex(self.source, r"drawCashFlow\(cash_flow\.months, cash_flow\.trailing, pnl_series\)")
        self.assertNotIn("appendMarkToMarketPoint(", self.source)

    def test_every_part_of_the_total_is_its_own_line(self):
        # Realized P/L is grouped by source: wheel, hedges, spread with its
        # shares, other stock. Those four plus unrealized and dividends make Total.
        source = self.source
        for key, label in (
            ("spread_with_shares_realized_pl", "Spread P/L with its assigned shares (realized)"),
            ("stock_other_realized_pl", "Other stock P/L (realized, shares sold)"),
            ("unrealized_stock_pl", "Stock P/L (unrealized, shares still held)"),
            ("dividends_received", "Dividends"),
            ("total_pl", "Total P/L (mark-to-market)"),
        ):
            self.assertRegex(source, rf"key: '{key}',\s*label: '{re.escape(label)}'")
        for book_label in ("Wheel premium P/L (realized, no spreads or hedges)", "Hedges and long options P/L (realized)"):
            self.assertIn(book_label, source)

    def test_main_chart_lines_are_the_parts_and_the_total_only(self):
        self.assertIn("const lines = [...PNL_PART_LINES, PNL_TOTAL_LINE];", self.source)
        self.assertNotIn("PNL_SPREAD_SHARES_STOCK_LINE", self.source)
        self.assertNotIn("PNL_SPREAD_ALONE_LINE", self.source)

    def test_old_option_and_stock_realized_lines_are_off_the_main_chart(self):
        match = re.search(r"const PNL_PART_LINES = \[(.*?)\];", self.source, re.S)
        self.assertIsNotNone(match)
        main_chart_lines = match.group(1)
        self.assertNotIn("'option_realized_pl'", main_chart_lines)
        self.assertNotIn("'stock_realized_pl'", main_chart_lines)

    def test_tooltip_breaks_options_into_books_and_today_has_open_options(self):
        draw_pnl = _extract_function(self.source, "drawPnl")
        self.assertIn("point.option_realized_book_rounding", draw_pnl)
        self.assertIn("point.open_option_pl_book_rounding", draw_pnl)
        self.assertIn("'Open options (today only)'", draw_pnl)
        self.assertIn("pnl-mtm-marker", draw_pnl)
        self.assertIn("point.today ? 'Today (mark-to-market)' : point.date", draw_pnl)

    def test_chart_does_no_arithmetic_on_the_figures(self):
        draw_pnl = _extract_function(self.source, "drawPnl")
        for computed in ("realized_pl +", "realized_pl -", "total_pl -", "unrealized_stock_pl +"):
            self.assertNotIn(computed, draw_pnl)


if __name__ == "__main__":
    unittest.main()
