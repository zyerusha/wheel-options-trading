"""Performance card: Option P/L (realized) includes the spread's whole result.

The card shows wheel + spreads (with the stock P/L of the shares the spread's
put assignment left behind) + hedges. That stock P/L is already inside Stock
realized P/L, so it must be counted for display only: Net realized P/L and
every other total keep the stock part exactly once.

Hand-worked fixture (amounts chosen so every cent is visible):

* Wheel: a cash-secured put on WHL, sold for $1,969.39, expires worthless.
  Wheel book = +1,969.39.
* Spread on XYZ, strikes 200 / 195, both opened Jan 1 and expiring Feb 21:
  short 200 put sold for $9,000.00; long 195 put bought for $131.13, expires
  worthless. Spread book = 9,000.00 - 131.13 = +8,868.87.
* The short put is assigned: 100 XYZ shares bought at $200 (cost $20,000).
  Sold on Mar 3 for $9,173.08 -> stock realized = 9,173.08 - 20,000 = -10,826.92.

Expected figures:

    option_realized_pl (unchanged)          1,969.39 + 8,868.87 = 10,838.26
    spread_with_shares_realized_pl          8,868.87 - 10,826.92 = -1,958.05
    option_realized_with_spread_shares_pl   1,969.39 - 1,958.05 = 11.34
    stock_realized_pl (unchanged)           -10,826.92
    net_realized_pl (unchanged)             10,838.26 - 10,826.92 = 11.34

The no-spread account: a cash-secured put assigned, its shares sold at a loss.
Those shares came from a plain put, not a spread, so nothing moves.
"""

from __future__ import annotations

import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_engine import tx  # noqa: E402
from wheel.engine import build_cycles  # noqa: E402
from wheel.metrics import portfolio_metrics  # noqa: E402
from wheel.parser import ASSIGNED, BTO, EXPIRED, SELL_STOCK, STO  # noqa: E402

THROUGH = date(2025, 3, 31)


def _wheel_trading_rows():
    return [
        tx("2025-01-01", STO, "-WHL250221P50", -1, 1.00, 1969.39, row_id=0),
        tx("2025-02-21", EXPIRED, "-WHL250221P50", 1, None, 0.0, row_id=1, as_of="2025-02-21"),
        tx("2025-01-01", STO, "-XYZ250221P200", -1, 90.00, 9000.00, row_id=2),
        tx("2025-01-01", BTO, "-XYZ250221P195", 1, 1.3113, -131.13, row_id=3),
        tx("2025-02-21", ASSIGNED, "-XYZ250221P200", 1, None, 0.0, row_id=4, as_of="2025-02-20"),
        tx("2025-02-21", EXPIRED, "-XYZ250221P195", 1, None, 0.0, row_id=5, as_of="2025-02-21"),
        tx("2025-03-03", SELL_STOCK, "XYZ", -100, 91.7308, 9173.08, row_id=6),
    ]


def _no_spread_rows():
    return [
        tx("2025-01-01", STO, "-XYZ250221P200", -1, 90.00, 9000.00, row_id=0),
        tx("2025-02-21", ASSIGNED, "-XYZ250221P200", 1, None, 0.0, row_id=1, as_of="2025-02-20"),
        tx("2025-03-03", SELL_STOCK, "XYZ", -100, 91.7308, 9173.08, row_id=2),
    ]


def _portfolio(rows):
    cycles, _ = build_cycles(rows)
    return portfolio_metrics(cycles, THROUGH)


class TestWheelTradingSpreadCase(unittest.TestCase):
    def setUp(self):
        self.portfolio = _portfolio(_wheel_trading_rows())

    def test_wheel_and_spread_books_match_the_worked_figures(self):
        self.assertAlmostEqual(self.portfolio.wheel_core_realized_pl, 1969.39, places=2)
        self.assertAlmostEqual(self.portfolio.spread_realized_pl, 8868.87, places=2)
        self.assertAlmostEqual(self.portfolio.hedge_realized_pl, 0.0, places=2)

    def test_spread_assigned_shares_carry_the_full_stock_loss(self):
        self.assertAlmostEqual(self.portfolio.spread_assigned_stock_realized_pl, -10826.92, places=2)

    def test_spread_with_its_shares_is_the_spread_plus_its_shares(self):
        self.assertAlmostEqual(self.portfolio.spread_with_shares_realized_pl, -1958.05, places=2)

    def test_performance_option_pl_is_wheel_plus_spread_with_shares_plus_hedges(self):
        p = self.portfolio
        self.assertAlmostEqual(p.option_realized_with_spread_shares_pl, 11.34, places=2)
        self.assertAlmostEqual(
            p.option_realized_with_spread_shares_pl,
            p.wheel_core_realized_pl + p.spread_with_shares_realized_pl + p.hedge_realized_pl,
            places=2,
        )

    def test_option_realized_and_stock_realized_are_unchanged(self):
        self.assertAlmostEqual(self.portfolio.option_realized_pl, 10838.26, places=2)
        self.assertAlmostEqual(self.portfolio.stock_realized_pl, -10826.92, places=2)

    def test_profit_per_day_uses_the_wheel_book_only(self):
        # PPD = wheel book P&L / days. A spread's option P&L must not raise it:
        # the Wheel Trading case would otherwise show 10,838.26 / days.
        p = self.portfolio
        self.assertAlmostEqual(p.wheel_option_realized_pl, 1969.39, places=2)
        # Wheel open 1 Jan - 3 Mar 2025 inclusive: 62 days (31 + 28 + 3).
        self.assertEqual(p.open_days, 62)
        self.assertAlmostEqual(p.profit_per_day, 1969.39 / p.open_days, places=6)

    def test_net_realized_counts_the_stock_loss_once(self):
        # Net realized = option (spread without its shares) + stock. Adding the
        # shares' loss to the option figure as well would give -10,815.58.
        p = self.portfolio
        self.assertAlmostEqual(p.net_realized_pl, 11.34, places=2)
        self.assertAlmostEqual(p.net_realized_pl, p.option_realized_pl + p.stock_realized_pl, places=2)


class TestNoSpreadAccountUnchanged(unittest.TestCase):
    def setUp(self):
        self.portfolio = _portfolio(_no_spread_rows())

    def test_shares_from_a_plain_put_are_not_spread_shares(self):
        # The stock loss is real, but it came from a cash-secured put.
        self.assertAlmostEqual(self.portfolio.stock_realized_pl, -10826.92, places=2)
        self.assertAlmostEqual(self.portfolio.spread_assigned_stock_realized_pl, 0.0, places=2)
        self.assertAlmostEqual(self.portfolio.spread_with_shares_realized_pl, 0.0, places=2)

    def test_performance_option_pl_equals_option_realized(self):
        self.assertAlmostEqual(
            self.portfolio.option_realized_with_spread_shares_pl, self.portfolio.option_realized_pl, places=2
        )
        self.assertAlmostEqual(self.portfolio.option_realized_pl, 9000.0, places=2)


if __name__ == "__main__":
    unittest.main()
