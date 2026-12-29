"""Break-even price over time chart: the backend series it draws.

The Trade Log's chart plots ``break_even_history`` (``_break_even_history``
in wheel/api.py): one point per ledger date holding the day's final
break-even, read straight from the ledger's ``running_break_even`` column,
with each transaction's own before/after figures for the tooltip. Its
readout shows ``break_even_gap_per_share`` / ``dollars_to_break_even`` and
the Profit Target gaps. These tests pin that series to the wheel's own
break-even (never a second calculation), one point per date, and the
per-share vs whole-position figures.

The AVAV fixture is the real AVAV-2026-1 ledger (IRA account) as the broker
exported it: a put roll ladder, two put assignments that arrive as broker
"YOU BOUGHT ASSIGNED PUTS" share rows, covered calls sold and bought back,
and two different calls sold on one day (one of them in two fills).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_engine import tx  # noqa: E402
from tests.test_trade_log import _trade_log  # noqa: E402
from wheel.parser import ASSIGNED, BTC, BUY_STOCK, SELL_STOCK, STO  # noqa: E402

APP_JS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "wheel", "static", "app.js")

_BOUGHT_ASSIGNED_1001 = "YOU BOUGHT ASSIGNED PUTS AS OF 10-01-26 AEROVIRONMENT INC COM USD0.0001 (AVAV) (Margin)"
_BOUGHT_ASSIGNED_1104 = "YOU BOUGHT ASSIGNED PUTS AS OF 11-04-26 AEROVIRONMENT INC COM USD0.0001 (AVAV) (Margin)"

AVAV_LEDGER = [
    tx("2026-09-14", STO, "-AVAV260918P150", -1.0, 3.0, 299.34, row_id=1429, commission=0.65, fees=0.01),
    tx("2026-09-14", STO, "-AVAV260918P142", -1.0, 3.5, 349.34, row_id=1435, commission=0.65, fees=0.01),
    tx("2026-09-14", BTC, "-AVAV260918P142", 1.0, 1.19, -119.66, row_id=1436, commission=0.65, fees=0.01),
    tx("2026-09-16", BTC, "-AVAV260918P150", 1.0, 1.5, -150.66, row_id=1444, commission=0.65, fees=0.01),
    tx("2026-09-16", STO, "-AVAV260925P149", -1.0, 3.3, 329.34, row_id=1447, commission=0.65, fees=0.01),
    tx("2026-09-17", STO, "-AVAV260925P157.5", -1.0, 3.3, 329.34, row_id=1453, commission=0.65, fees=0.01),
    tx("2026-09-17", BTC, "-AVAV260925P149", 1.0, 1.5, -150.66, row_id=1454, commission=0.65, fees=0.01),
    tx("2026-09-21", STO, "-AVAV260925P157.5", -2.0, 2.0, 398.67, row_id=1487, commission=1.3, fees=0.03),
    tx("2026-09-23", STO, "-AVAV261002P150", -3.0, 3.0, 897.99, row_id=1497, commission=1.95, fees=0.06),
    tx("2026-09-24", BTC, "-AVAV260925P157.5", 3.0, 4.38, -1315.99, row_id=1505, commission=1.95, fees=0.04),
    tx("2026-09-24", STO, "-AVAV261002P157.5", -3.0, 7.21, 2160.96, row_id=1506, commission=1.95, fees=0.09),
    tx("2026-10-01", BTC, "-AVAV261002P150", 3.0, 9.3, -2791.99, row_id=1533, commission=1.95, fees=0.04),
    tx("2026-10-01", STO, "-AVAV261106P150", -3.0, 14.6, 4377.91, row_id=1538, commission=1.95, fees=0.14),
    tx("2026-10-02", BUY_STOCK, "AVAV", 300.0, 157.5, -47250.0, row_id=1539, as_of="2026-10-01",
       action_raw=_BOUGHT_ASSIGNED_1001),
    tx("2026-10-02", ASSIGNED, "-AVAV261002P157.5", 3.0, None, 0.0, row_id=1540, as_of="2026-10-01",
       action_raw="ASSIGNED as of 2026-10-01 PUT (AVAV) AEROVIRONMENT INC OCT 02 26 $157.5 (100 SHS) (Cash)"),
    tx("2026-10-02", STO, "-AVAV261030C160", -3.0, 3.02, 903.99, row_id=1546, commission=1.95, fees=0.06),
    tx("2026-10-14", BTC, "-AVAV261030C160", 3.0, 0.35, -105.04, row_id=1587, fees=0.04),
    tx("2026-10-16", STO, "-AVAV261120C155", -3.0, 1.35, 403.01, row_id=1599, commission=1.95, fees=0.04),
    tx("2026-10-23", BTC, "-AVAV261120C155", 3.0, 0.5, -150.04, row_id=1619, fees=0.04),
    tx("2026-11-05", BUY_STOCK, "AVAV", 300.0, 150.0, -45000.0, row_id=1642, as_of="2026-11-04",
       action_raw=_BOUGHT_ASSIGNED_1104),
    tx("2026-11-05", ASSIGNED, "-AVAV261106P150", 3.0, None, 0.0, row_id=1643, as_of="2026-11-04",
       action_raw="ASSIGNED as of 2026-11-04 PUT (AVAV) AEROVIRONMENT INC NOV 06 26 $150 (100 SHS) (Cash)"),
    tx("2026-11-09", STO, "-AVAV261211C150", -3.0, 4.2, 1257.98, row_id=1652, commission=1.95, fees=0.07),
    tx("2026-11-17", BTC, "-AVAV261211C150", 3.0, 0.84, -253.99, row_id=1687, commission=1.95, fees=0.04),
    tx("2026-12-09", STO, "-AVAV261231C145", -3.0, 4.0, 1197.98, row_id=1721, commission=1.95, fees=0.07),
    tx("2026-12-09", STO, "-AVAV261231C160", -2.0, 2.1, 418.67, row_id=1722, commission=1.3, fees=0.03),
    tx("2026-12-09", STO, "-AVAV261231C160", -1.0, 2.1, 209.34, row_id=1723, commission=0.65, fees=0.01),
]

# Yahoo's Dec 18, 2026 close, the price the Trade Log showed.
AVAV_PRICE = 137.33


def _wheel(transactions, prices):
    (wheel,) = _trade_log(transactions, prices=prices)["wheels"]
    return wheel


class BreakEvenHistoryInvariants:
    """Rules every wheel's series must keep, whatever its ledger."""

    def assert_series_consistent(self, wheel):
        history = wheel["break_even_history"]
        ledger = wheel["transactions"]
        dates = [p["date"] for p in history]
        # One point per date, in date order: no two indistinguishable labels.
        self.assertEqual(dates, sorted(set(dates)))
        for point in history:
            day_rows = [r for r in ledger if r["date"] == point["date"]]
            # Every ledger row of the day is listed, in ledger order.
            self.assertEqual([t["type"] for t in point["transactions"]], [r["type"] for r in day_rows])
            self.assertEqual([t["sequence"] for t in point["transactions"]], list(range(1, len(day_rows) + 1)))
            if point is history[-1]:
                # The line ends on today's Wheel breakeven, the number the table
                # and summary show (see _break_even_history). Its transactions
                # keep their cash-flow before/after figures.
                self.assertEqual(point["break_even"], wheel["wheel_breakeven_price"])
            else:
                # Earlier days: the value is the last row's running break-even
                # (same column as the table) -- never the Profit Target.
                self.assertEqual(point["break_even"], day_rows[-1]["running_break_even"])
                self.assertEqual(point["break_even"], point["transactions"][-1]["break_even_after"])
            self.assertAlmostEqual(point["net_cash_flow"], sum(r["net_cash_flow"] or 0.0 for r in day_rows), places=2)
            # Each fill starts where the one before it ended.
            for earlier, later in zip(point["transactions"], point["transactions"][1:]):
                self.assertEqual(later["break_even_before"], earlier["break_even_after"])
            self.assertEqual(point["break_even_before"], point["transactions"][0]["break_even_before"])
        for earlier, later in zip(history, history[1:]):
            self.assertEqual(later["break_even_before"], earlier["break_even"])
        # The last step is the wheel's own Break-even price while shares are held.
        if wheel["break_even_price"] is not None:
            self.assertEqual(history[-1]["break_even"], wheel["break_even_price"])


class AvavRegressionTest(BreakEvenHistoryInvariants, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wheel = _wheel(AVAV_LEDGER, {"AVAV": AVAV_PRICE})
        cls.by_date = {p["date"]: p for p in cls.wheel["break_even_history"]}

    def test_current_figures(self):
        wheel = self.wheel
        self.assertEqual(wheel["break_even_price"], 139.59)
        # The chart's Now line reads this same field the summary tile does.
        self.assertEqual(wheel["current_price"], AVAV_PRICE)
        self.assertEqual(wheel["profit_target"], 157.0)
        self.assertEqual(wheel["shares_held"], 600.0)
        self.assertEqual(wheel["break_even_shares"], 600.0)
        self.assertEqual(wheel["break_even_gap_per_share"], 2.26)
        # Whole position: 600 shares x the unrounded gap ($139.5903 - $137.33),
        # so it sits within half a cent per share of 600 x $2.26 = $1,356.
        self.assertAlmostEqual(wheel["dollars_to_break_even"], 1356.17, places=2)
        self.assertLessEqual(abs(wheel["dollars_to_break_even"] - 600 * 2.26), 600 * 0.005)
        self.assertEqual(wheel["profit_target_gap_per_share"], 19.67)
        self.assertAlmostEqual(wheel["dollars_to_profit_target"], 600 * 19.67, places=2)

    def test_series_is_consistent(self):
        self.assert_series_consistent(self.wheel)

    def test_one_step_per_date(self):
        self.assertEqual(
            [(p["date"], p["break_even"]) for p in self.wheel["break_even_history"]],
            [
                ("2026-10-01", 142.12),
                ("2026-10-02", 139.11),
                ("2026-10-14", 139.46),
                ("2026-10-16", 138.11),
                ("2026-10-23", 138.61),
                ("2026-11-04", 144.31),
                ("2026-11-09", 142.21),
                ("2026-11-17", 142.63),
                ("2026-12-09", 139.59),
            ],
        )
        self.assertEqual(self.wheel["break_even_history_through"] >= "2026-12-09", True)

    def test_first_point_is_the_put_assignment_day_with_its_roll(self):
        # The put roll, the assignment and the share purchase share Oct 1; the
        # earlier put premium is inside the first value and has no point.
        first = self.wheel["break_even_history"][0]
        self.assertIsNone(first["break_even_before"])
        self.assertEqual(
            sorted(t["type"] for t in first["transactions"]),
            ["Buy Put", "Buy Shares", "Put Assigned", "Sell Put"],
        )
        buy = next(t for t in first["transactions"] if t["type"] == "Buy Shares")
        self.assertEqual(buy["description"], "300 shares at $157.50")
        self.assertEqual(buy["net_cash_flow"], -47250.0)

    def test_covered_call_sale_lowers_and_buyback_raises(self):
        sold = self.by_date["2026-10-02"]["transactions"][0]
        self.assertEqual(sold["type"], "Sell Call")
        self.assertLess(sold["break_even_after"], sold["break_even_before"])
        self.assertEqual(sold["net_cash_flow"], 903.99)
        bought_back = self.by_date["2026-10-14"]["transactions"][0]
        self.assertEqual(bought_back["type"], "Buy Call")
        self.assertGreater(bought_back["break_even_after"], bought_back["break_even_before"])
        self.assertEqual(
            bought_back["description"],
            "3 CC contracts, $160.00 strike, expires Oct 30, 2026, at $0.35 per share",
        )

    def test_second_assignment_raises_to_new_average(self):
        point = self.by_date["2026-11-04"]
        self.assertEqual([t["type"] for t in point["transactions"]], ["Put Assigned", "Buy Shares"])
        self.assertEqual(point["break_even_before"], 138.61)
        self.assertEqual(point["break_even"], 144.31)

    def test_two_calls_on_one_day_make_one_step(self):
        point = self.by_date["2026-12-09"]
        self.assertEqual(len(point["transactions"]), 2)
        self.assertEqual(point["break_even_before"], 142.63)
        self.assertEqual(point["transactions"][0]["break_even_after"], 140.64)
        self.assertEqual(point["break_even"], 139.59)
        # Two fills of the $160 call are one leg: $418.67 + $209.34.
        self.assertEqual(point["transactions"][1]["net_cash_flow"], 628.01)
        self.assertEqual(point["net_cash_flow"], 1825.99)


class OtherWheelsTest(BreakEvenHistoryInvariants, unittest.TestCase):
    """Generic ledgers: nothing about the series is specific to AVAV."""

    BASIC = [
        tx("2025-01-02", STO, "-MU250117P100", -1, 3.0, 300.0, row_id=1),
        tx("2025-01-17", ASSIGNED, "-MU250117P100", 1, None, 0.0, row_id=2, as_of="2025-01-17"),
        tx("2025-01-20", STO, "-MU250221C105", -1, 1.5, 150.0, row_id=3),
    ]

    def test_price_above_break_even_gives_negative_gaps(self):
        wheel = _wheel(self.BASIC, {"MU": 99.0})
        self.assert_series_consistent(wheel)
        self.assertEqual([p["break_even"] for p in wheel["break_even_history"]], [97.0, 95.5])
        self.assertEqual(wheel["break_even_gap_per_share"], -3.5)
        self.assertAlmostEqual(wheel["dollars_to_break_even"], -350.0, places=2)
        self.assertAlmostEqual(
            wheel["dollars_to_profit_target"], 100 * wheel["profit_target_gap_per_share"], places=2
        )

    def test_without_a_price_the_gaps_are_unknown_but_history_stays(self):
        wheel = _wheel(self.BASIC, {})
        self.assert_series_consistent(wheel)
        self.assertEqual(len(wheel["break_even_history"]), 2)
        for field in (
            "break_even_gap_per_share",
            "dollars_to_break_even",
            "profit_target_gap_per_share",
            "dollars_to_profit_target",
        ):
            self.assertIsNone(wheel[field], field)

    def test_selling_all_shares_ends_the_line(self):
        # The sale day keeps its point (the sale is in its tooltip) with no
        # break-even, so the chart's line stops there.
        wheel = _wheel(
            self.BASIC[:2] + [tx("2025-02-01", SELL_STOCK, "MU", -100, 101.0, 10100.0, row_id=3)],
            {"MU": 92.0},
        )
        self.assert_series_consistent(wheel)
        history = wheel["break_even_history"]
        self.assertEqual([p["break_even"] for p in history], [97.0, None])
        self.assertEqual(history[-1]["break_even_before"], 97.0)
        self.assertEqual(history[-1]["transactions"][0]["description"], "100 shares at $101.00")

    def test_put_only_wheel_has_no_series(self):
        wheel = _wheel([tx("2025-01-02", STO, "-MU250117P100", -1, 3.0, 300.0, row_id=1)], {"MU": 99.0})
        self.assertEqual(wheel["break_even_history"], [])
        self.assertIsNone(wheel["break_even_gap_per_share"])


@unittest.skipIf(shutil.which("node") is None, "Node.js is not installed")
class ShadingGeometryTest(unittest.TestCase):
    """`bandRunsAgainstLevel` in app.js splits the area between the plotted
    break-even line and today's price at interpolated crossings, so no fill
    lands on the wrong side of either line. Pure geometry, run in Node."""

    def _runs(self, xs, values, reference):
        script = (
            "const src = require('fs').readFileSync(process.argv[1], 'utf8');"
            "eval(src.match(/function bandRunsAgainstLevel[\\s\\S]*?\\r?\\n}\\r?\\n/)[0]);"
            "process.stdout.write(JSON.stringify(bandRunsAgainstLevel("
            + f"{xs}, {values}, {reference})));"
        )
        import json

        out = subprocess.run(["node", "-e", script, APP_JS], capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def test_crossings_are_interpolated(self):
        runs = self._runs([0, 10, 20, 30], [5, 15, 15, 5], 10)
        self.assertEqual([r["side"] for r in runs], ["below", "above", "below"])
        self.assertEqual(runs[0]["points"], [[0, 5], [5, 10]])
        self.assertEqual(runs[1]["points"], [[5, 10], [10, 15], [20, 15], [25, 10]])
        self.assertEqual(runs[2]["points"], [[25, 10], [30, 5]])

    def test_step_line_crosses_on_its_vertical_jump(self):
        # A step from 12 down to 8 at x=10 crosses 10 at x=10 exactly.
        runs = self._runs([0, 10, 10, 20], [12, 12, 8, 8], 10)
        self.assertEqual([r["side"] for r in runs], ["above", "below"])
        self.assertEqual(runs[0]["points"][-1], [10, 10])

    def test_one_side_only(self):
        runs = self._runs([0, 10], [12, 13], 10)
        self.assertEqual(runs, [{"side": "above", "points": [[0, 12], [10, 13]]}])


if __name__ == "__main__":
    unittest.main()
