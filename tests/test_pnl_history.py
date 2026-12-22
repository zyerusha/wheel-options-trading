"""Realized vs mark-to-market P/L history (wheel/pnlhistory.py).

One small wheel, every expected figure worked out by hand from its rows and
a hand-written price table:

* Mon Mar 2 2026: buy 100 AAA for $1,000 ($10.00); sell a call for $50.
* Tue Mar 3: buy the call back for $20 -> option P/L realized +$30.
* Wed Mar 4: sell 40 shares for $480 ($12.00) -> stock P/L realized
  40 x ($12 - $10) = +$80; 60 shares left at $10.00.
* Thu Mar 5: a $6 dividend is paid.

Closes: Mar 2 $10, Mar 3 $11, Mar 4 $12, Mar 5 $9.

    date    realized               unrealized               total
    Mar 2   0                      100 x (10 - 10) = 0         0
    Mar 3   30                     100 x (11 - 10) = 100     130
    Mar 4   30 + 80 = 110           60 x (12 - 10) = 120     230
    Mar 5   110 + 6 = 116           60 x (9 - 10)  = -60      56
"""

from __future__ import annotations

import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_engine import tx  # noqa: E402
from wheel.engine import build_cycles  # noqa: E402
from wheel.parser import BTC, BTO, BUY_STOCK, SELL_STOCK, STC, STO  # noqa: E402
from wheel.pnlhistory import DailyClose, TodayValuation, combine_pnl_history, pnl_history  # noqa: E402

ROWS = [
    tx("2026-03-02", BUY_STOCK, "AAA", 100, 10.0, -1000.0),
    tx("2026-03-02", STO, "-AAA260320C12", -1, 0.50, 50.0),
    tx("2026-03-03", BTC, "-AAA260320C12", 1, 0.20, -20.0),
    tx("2026-03-04", SELL_STOCK, "AAA", -40, 12.0, 480.0),
]
CLOSES = {
    "AAA": [
        DailyClose(date(2026, 3, 2), 10.0),
        DailyClose(date(2026, 3, 3), 11.0),
        DailyClose(date(2026, 3, 4), 12.0),
        DailyClose(date(2026, 3, 5), 9.0),
    ]
}
DIVIDENDS = [(date(2026, 3, 5), 6.0)]


def _history(closes=CLOSES, through=date(2026, 3, 5), today=None):
    cycles, _ = build_cycles(ROWS)
    return pnl_history(cycles, closes, through, dividend_payments=DIVIDENDS, today=today)


class TestHistoricalRows(unittest.TestCase):
    def test_each_day_uses_its_own_close_and_shares(self):
        rows = {row["date"]: row for row in _history()["rows"]}
        expected = {
            "2026-03-02": (0.0, 0.0, 0.0),
            "2026-03-03": (30.0, 100.0, 130.0),
            "2026-03-04": (110.0, 120.0, 230.0),
            "2026-03-05": (116.0, -60.0, 56.0),
        }
        self.assertEqual(set(rows), set(expected))
        for day, (realized, unrealized, total) in expected.items():
            self.assertEqual(
                (rows[day]["realized_pl"], rows[day]["unrealized_stock_pl"], rows[day]["total_pl"]),
                (realized, unrealized, total),
                day,
            )

    def test_realized_parts(self):
        last = _history()["rows"][-1]
        self.assertEqual(
            (last["option_realized_pl"], last["stock_realized_pl"], last["dividends_received"]), (30.0, 80.0, 6.0)
        )

    def test_realized_never_moves_with_prices(self):
        doubled = {"AAA": [DailyClose(point.day, point.close * 2) for point in CLOSES["AAA"]]}
        self.assertEqual(
            [row["realized_pl"] for row in _history()["rows"]],
            [row["realized_pl"] for row in _history(closes=doubled)["rows"]],
        )

    def test_sold_shares_are_not_counted_twice(self):
        # Mar 4: the 40 sold shares are in realized (+80) and gone from
        # unrealized (60 shares, not 100: 100 x 2 = 200 would double count).
        row = {r["date"]: r for r in _history()["rows"]}["2026-03-04"]
        self.assertEqual(row["unrealized_stock_pl"], 60 * (12.0 - 10.0))

    def test_a_missing_close_is_named_not_zero_priced(self):
        # The only close is Feb 20, more than MAX_CLOSE_AGE_DAYS before the
        # Mar 4 sale: AAA is listed as unpriced and left out of unrealized,
        # while realized still counts the sale.
        stale = {"AAA": [DailyClose(date(2026, 2, 20), 10.0)]}
        history = _history(closes=stale)
        row = {r["date"]: r for r in history["rows"]}["2026-03-04"]
        self.assertEqual(row["unpriced_tickers"], ["AAA"])
        self.assertEqual(row["unrealized_stock_pl"], 0.0)
        self.assertEqual(row["realized_pl"], 110.0)
        self.assertTrue(history["warnings"])


class TestMoneyMarketFund(unittest.TestCase):
    """SPAXX next to a stock, with Yahoo's month-long SPAXX history: its only
    closes are Mar 5 and 6.

    * Mon Mar 2 2026: buy 100 AAA for $1,000; 500 SPAXX reinvested for $500.
    * Wed Mar 4: 200 SPAXX sold for $200 -> realized 200 x ($1 - $1) = 0.

    AAA closes $10, $11, $12, $9 on Mar 2-5, so unrealized is AAA's alone:
    0, 100, 200, -100, and SPAXX adds shares x ($1.00 - $1.00) = 0.
    """

    SPAXX_CLOSES = [DailyClose(date(2026, 3, 5), 1.0), DailyClose(date(2026, 3, 6), 1.0)]

    def _history(self, *, spaxx_closes=None, fund="SPAXX", fund_paid=500.0, today=None):
        cycles, _ = build_cycles(
            [
                tx("2026-03-02", BUY_STOCK, "AAA", 100, 10.0, -1000.0),
                tx("2026-03-02", BUY_STOCK, fund, 500, fund_paid / 500, -fund_paid),
                tx("2026-03-04", SELL_STOCK, fund, -200, 1.0, 200.0),
            ]
        )
        closes = {**CLOSES, fund: self.SPAXX_CLOSES if spaxx_closes is None else spaxx_closes}
        return pnl_history(cycles, closes, date(2026, 3, 5), today=today)

    def test_days_before_yahoos_history_use_the_fixed_price(self):
        history = self._history()
        rows = {row["date"]: row for row in history["rows"]}
        self.assertEqual(
            {day: row["fixed_price_tickers"] for day, row in rows.items()},
            {"2026-03-02": ["SPAXX"], "2026-03-03": ["SPAXX"], "2026-03-04": ["SPAXX"], "2026-03-05": []},
        )
        self.assertEqual([row["unpriced_tickers"] for row in history["rows"]], [[], [], [], []])
        self.assertEqual(history["warnings"], [])
        for day, unrealized in (("2026-03-02", 0.0), ("2026-03-03", 100.0), ("2026-03-04", 200.0), ("2026-03-05", -100.0)):
            self.assertEqual(rows[day]["unrealized_stock_pl"], unrealized, day)
            self.assertEqual(rows[day]["total_pl"], unrealized, day)

    def test_fund_shares_are_really_valued(self):
        # Made-up cost of $490 for 500 shares ($0.98), so valuing them shows:
        # Mar 3: AAA 100 + 500 x ($1.00 - $0.98) = 110.
        # Mar 4: 200 sold at $1.00 -> realized 200 x $0.02 = 4; unrealized
        #        AAA 200 + 300 x $0.02 = 206; total 210.
        # Mar 5 (a real $1.00 close): AAA -100 + 6 = -94; total -90.
        rows = {row["date"]: row for row in self._history(fund_paid=490.0)["rows"]}
        self.assertEqual(rows["2026-03-03"]["unrealized_stock_pl"], 110.0)
        self.assertEqual(
            [(rows[day]["realized_pl"], rows[day]["unrealized_stock_pl"], rows[day]["total_pl"]) for day in ("2026-03-04", "2026-03-05")],
            [(4.0, 206.0, 210.0), (4.0, -94.0, -90.0)],
        )

    def test_a_fund_off_one_dollar_stays_unpriced(self):
        broken = [DailyClose(date(2026, 3, 5), 0.97), DailyClose(date(2026, 3, 6), 0.97)]
        history = self._history(spaxx_closes=broken)
        rows = {row["date"]: row for row in history["rows"]}
        self.assertEqual(rows["2026-03-03"]["unpriced_tickers"], ["SPAXX"])
        self.assertEqual(rows["2026-03-03"]["fixed_price_tickers"], [])
        # Mar 5 has a real close, which always wins: -100 + 300 x (0.97 - 1).
        self.assertEqual(rows["2026-03-05"]["unrealized_stock_pl"], -109.0)
        self.assertIn("On 3 day(s) no recent closing price was found for SPAXX", history["warnings"][0])

    def test_an_unlisted_fund_stays_unpriced(self):
        history = self._history(fund="ZZZXX")
        self.assertEqual(history["rows"][0]["unpriced_tickers"], ["ZZZXX"])
        self.assertIn("ZZZXX", history["warnings"][0])

    def test_total_meets_todays_mark_to_market(self):
        # Mar 6: AAA live at $9 (100 x -1 = -100), 300 SPAXX live at $1.00 (0).
        today = TodayValuation(
            valuation_date=date(2026, 3, 6),
            mark_to_market_pl=-100.0,
            option_realized_pl=0.0,
            stock_realized_pl=0.0,
            dividends_received=0.0,
            stock_unrealized_pl=-100.0,
            option_open_pl=0.0,
            option_open_pl_marked=True,
        )
        history = self._history(today=today)
        self.assertEqual(history["today"]["total_pl"], -100.0)
        self.assertEqual(history["today"]["rounding_adjustment"], 0.0)
        self.assertEqual(history["rows"][-1]["total_pl"], history["today"]["total_pl"])
        self.assertEqual(history["warnings"], [])

    def test_combined_view_keeps_both_lists(self):
        combined = combine_pnl_history([self._history(), self._history(fund="ZZZXX")])
        self.assertEqual(combined["rows"][0]["fixed_price_tickers"], ["SPAXX"])
        self.assertEqual(combined["rows"][0]["unpriced_tickers"], ["ZZZXX"])


class TestOptionBooks(unittest.TestCase):
    """Realized option P/L split into wheel / hedge books, adding up to the
    option line. Adds a long put hedge to the wheel: bought for $300 on
    Mar 2, sold for $120 on Mar 4 -> hedge realized -$180."""

    def _rows(self):
        rows = ROWS + [
            tx("2026-03-02", BTO, "-AAA260417P9", 1, 3.00, -300.0),
            tx("2026-03-04", STC, "-AAA260417P9", -1, 1.20, 120.0),
        ]
        cycles, _ = build_cycles(rows)
        return pnl_history(cycles, CLOSES, date(2026, 3, 5), dividend_payments=DIVIDENDS)["rows"]

    def test_books_add_up_to_the_option_line(self):
        last = self._rows()[-1]
        self.assertEqual(last["option_realized_by_book"], {"wheel": 30.0, "spread": 0.0, "hedge": -180.0})
        self.assertEqual(last["option_realized_pl"], 30.0 - 180.0)
        self.assertEqual(last["option_realized_book_rounding"], 0.0)

    def test_hedges_and_spreads_is_the_option_line_less_the_wheel(self):
        # Hedges plus spreads, from the same cent-rounded books: -180 + 0.
        last = self._rows()[-1]
        self.assertEqual(last["option_realized_non_wheel"], -180.0)
        self.assertEqual(
            last["option_realized_non_wheel"], last["option_realized_pl"] - last["option_realized_by_book"]["wheel"]
        )
        self.assertEqual(self._rows()[0]["option_realized_non_wheel"], 0.0)

    def test_regrouped_realized_parts_add_up_to_realized_pl(self):
        # Wheel premium + hedges + spread with its shares + other stock = realized, before dividends.
        row = self._rows()[-1]
        parts = row["option_realized_by_book"]["wheel"] + row["option_realized_by_book"]["hedge"]
        parts += row["spread_with_shares_realized_pl"] + row["stock_other_realized_pl"]
        self.assertEqual(round(parts, 2), round(row["realized_pl"] - row["dividends_received"], 2))

    def test_spread_with_its_shares_is_zero_without_a_spread_assignment(self):
        # The fixture has no spread, so no shares came from one.
        self.assertTrue(all(row["spread_with_shares_realized_pl"] == 0.0 for row in self._rows()))

    def test_hedge_counts_on_its_close_date(self):
        by_day = {row["date"]: row["option_realized_by_book"]["hedge"] for row in self._rows()}
        self.assertEqual((by_day["2026-03-03"], by_day["2026-03-04"]), (0.0, -180.0))


TODAY = TodayValuation(
    valuation_date=date(2026, 3, 9),
    mark_to_market_pl=50.01,
    option_realized_pl=30.0,
    stock_realized_pl=80.0,
    dividends_received=6.0,
    stock_unrealized_pl=-60.0,
    option_open_pl=4.0,
    option_open_pl_marked=True,
)


class TestTodayPoint(unittest.TestCase):
    def test_today_is_the_backend_total_and_its_parts_add_up(self):
        today = _history(today=TODAY)["today"]
        self.assertEqual(today["date"], "2026-03-09")
        self.assertEqual(today["total_pl"], 50.01)
        self.assertEqual(today["realized_pl"], 116.0)
        # 116 - 60 + 4 = 60.00; the backend total is 50.01 in this made-up
        # case, so the gap is shown as its own line, never hidden in a part.
        self.assertEqual(today["rounding_adjustment"], round(50.01 - 116.0 + 60.0 - 4.0, 2))

    def test_history_runs_to_the_day_before_today(self):
        # The view's last transaction is Mar 5, but closes up to Mar 8 (the
        # day before today's valuation) are plotted, never today's own date.
        closes = {"AAA": [*CLOSES["AAA"], DailyClose(date(2026, 3, 6), 9.5)]}
        days = [row["date"] for row in _history(closes=closes, today=TODAY)["rows"]]
        self.assertEqual(days[-1], "2026-03-06")
        self.assertNotIn("2026-03-09", days)

    def test_realized_today_matches_the_history(self):
        self.assertEqual(_history(today=TODAY)["warnings"], [])
        mismatch = TodayValuation(**{**TODAY.__dict__, "dividends_received": 7.0})
        self.assertTrue(_history(today=mismatch)["warnings"])


class TestCombine(unittest.TestCase):
    def test_accounts_carry_forward_and_add(self):
        a = {"rows": [{"date": "2026-03-02", **_fields(10, 5)}, {"date": "2026-03-04", **_fields(20, 5)}], "today": None}
        b = {"rows": [{"date": "2026-03-03", **_fields(1, -2)}], "today": None}
        rows = {row["date"]: row for row in combine_pnl_history([a, b])["rows"]}
        self.assertEqual(rows["2026-03-02"]["total_pl"], 15.0)  # b has no rows yet
        self.assertEqual(rows["2026-03-03"]["total_pl"], 15.0 + (-1.0))  # a carried from Mar 2
        self.assertEqual(rows["2026-03-04"]["total_pl"], 25.0 + (-1.0))  # b carried from Mar 3


def _fields(realized: float, unrealized: float) -> dict:
    return {
        "option_realized_pl": realized,
        "stock_realized_pl": 0.0,
        "spread_with_shares_realized_pl": 0.0,
        "stock_other_realized_pl": 0.0,
        "dividends_received": 0.0,
        "realized_pl": realized,
        "unrealized_stock_pl": unrealized,
        "total_pl": realized + unrealized,
        "unpriced_tickers": [],
        "fixed_price_tickers": [],
    }


if __name__ == "__main__":
    unittest.main()
