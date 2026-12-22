"""AVAV-2026-1 end-to-end accounting audit (Dec 20 2026), the parts the real
ledger adds to ``tests/test_avav_reconciliation.py``.

That file freezes the 26 AVAV rows and checks everything through Dec 9, the
last AVAV trade. The real account kept trading other tickers until Dec 16, so
the dashboard measures this wheel's days and capital through Dec 16 (the
account's last transaction date, ``Dashboard.last_date``). This file:

* freezes the same 26 rows exactly as the broker exported them (Price,
  Quantity, Commission, Fees, Amount) and reconciles each row's cash;
* adds one unrelated Dec 16 row so the through date matches the real
  account, and re-derives days active, average capital, PPD and annualized
  ROC by hand for that date;
* checks the per-lot Breakeven column, the premium before/after fees split
  and the Transactions table's split/merged broker rows;
* pins the presentation defects the audit found: the weekly PPD series
  stopped at the last week that realized P&L (fixed), and a ledger row's lot
  break-even counted fills made later that same day (fixed).

Every expected figure is worked out here with plain arithmetic on the frozen
rows, never by calling the code under test a second way.
"""

from __future__ import annotations

import math
import os
import sys
import unittest
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_engine import tx  # noqa: E402
from tests.test_trade_log import _option_row, _trade_log  # noqa: E402
from wheel.metrics import weekly_ppd_series  # noqa: E402
from wheel.parser import ASSIGNED, BTC, BUY_STOCK, STO  # noqa: E402
from wheel.positions import AccountSnapshot  # noqa: E402

_PUT_SHARES = "YOU BOUGHT ASSIGNED PUTS AS OF {} AEROVIRONMENT INC COM USD0.0001 (AVAV) (Margin)"

# The broker's own columns, oldest first (opens before closes on the same
# day): run date, action, symbol, Quantity, Price, Commission, Fees, Amount,
# "as of" date for assignments. Copied from History_for_Account_488896608.csv;
# IRA_2026.csv holds the same rows up to Oct 16 and nothing else for AVAV.
BROKER_ROWS = [
    ("2026-09-14", STO, "-AVAV260918P142", -1, 3.5, 0.65, 0.01, 349.34, None),
    ("2026-09-14", STO, "-AVAV260918P150", -1, 3.0, 0.65, 0.01, 299.34, None),
    ("2026-09-14", BTC, "-AVAV260918P142", 1, 1.19, 0.65, 0.01, -119.66, None),
    ("2026-09-16", STO, "-AVAV260925P149", -1, 3.3, 0.65, 0.01, 329.34, None),
    ("2026-09-16", BTC, "-AVAV260918P150", 1, 1.5, 0.65, 0.01, -150.66, None),
    ("2026-09-17", STO, "-AVAV260925P157.5", -1, 3.3, 0.65, 0.01, 329.34, None),
    ("2026-09-17", BTC, "-AVAV260925P149", 1, 1.5, 0.65, 0.01, -150.66, None),
    ("2026-09-21", STO, "-AVAV260925P157.5", -2, 2.0, 1.30, 0.03, 398.67, None),
    ("2026-09-23", STO, "-AVAV261002P150", -3, 3.0, 1.95, 0.06, 897.99, None),
    ("2026-09-24", STO, "-AVAV261002P157.5", -3, 7.21, 1.95, 0.09, 2160.96, None),
    ("2026-09-24", BTC, "-AVAV260925P157.5", 3, 4.38, 1.95, 0.04, -1315.99, None),
    ("2026-10-01", STO, "-AVAV261106P150", -3, 14.6, 1.95, 0.14, 4377.91, None),
    ("2026-10-01", BTC, "-AVAV261002P150", 3, 9.3, 1.95, 0.04, -2791.99, None),
    ("2026-10-02", ASSIGNED, "-AVAV261002P157.5", 3, None, 0.0, 0.0, 0.0, "2026-10-01"),
    ("2026-10-02", BUY_STOCK, "AVAV", 300, 157.5, 0.0, 0.0, -47250.0, "2026-10-01"),
    ("2026-10-02", STO, "-AVAV261030C160", -3, 3.02, 1.95, 0.06, 903.99, None),
    ("2026-10-14", BTC, "-AVAV261030C160", 3, 0.35, 0.0, 0.04, -105.04, None),  # no commission charged
    ("2026-10-16", STO, "-AVAV261120C155", -3, 1.35, 1.95, 0.04, 403.01, None),
    ("2026-10-23", BTC, "-AVAV261120C155", 3, 0.5, 0.0, 0.04, -150.04, None),  # no commission charged
    ("2026-11-05", ASSIGNED, "-AVAV261106P150", 3, None, 0.0, 0.0, 0.0, "2026-11-04"),
    ("2026-11-05", BUY_STOCK, "AVAV", 300, 150.0, 0.0, 0.0, -45000.0, "2026-11-04"),
    ("2026-11-09", STO, "-AVAV261211C150", -3, 4.2, 1.95, 0.07, 1257.98, None),
    ("2026-11-17", BTC, "-AVAV261211C150", 3, 0.84, 1.95, 0.04, -253.99, None),
    ("2026-12-09", STO, "-AVAV261231C145", -3, 4.0, 1.95, 0.07, 1197.98, None),
    ("2026-12-09", STO, "-AVAV261231C160", -1, 2.1, 0.65, 0.01, 209.34, None),
    ("2026-12-09", STO, "-AVAV261231C160", -2, 2.1, 1.30, 0.03, 418.67, None),
]


def _transaction(row):
    day, action, symbol, qty, price, commission, fees, amount, as_of = row
    action_raw = _PUT_SHARES.format(date.fromisoformat(as_of).strftime("%m-%d-%y")) if action == BUY_STOCK else None
    return tx(day, action, symbol, qty, price, amount, commission=commission, fees=fees, as_of=as_of, action_raw=action_raw)


# The account's last transaction (another ticker) is dated Dec 16, so that is
# the date every AVAV day count and capital average runs through.
THROUGH = date(2026, 12, 16)
_LAST_ACCOUNT_ROW = tx("2026-12-16", STO, "-ZZZZ270115P10", -1, 0.5, 49.34, commission=0.65, fees=0.01)

PRICE = 137.33  # AVAV close Dec 18 2026, the payload's current price
LAST_PRICE = {"AVAV261231C145": 2.65, "AVAV261231C160": 0.42}  # Dec 18 last trades
START = date(2026, 9, 14)
OPTION_REALIZED = 6669.84  # sum of the 11 closed legs (see test_avav_reconciliation.CLOSED_LEGS)


def _wheel(through_row=True):
    rows = [_transaction(row) for row in BROKER_ROWS] + ([_LAST_ACCOUNT_ROW] if through_row else [])
    snapshots = [
        AccountSnapshot(
            account_number="Z1",
            account_name="IRA",
            as_of=datetime(2026, 12, 18, 17, 0),
            as_of_source="footer",
            rows=[_option_row("-" + symbol, last_price=price) for symbol, price in LAST_PRICE.items()],
        )
    ]
    wheels = _trade_log(rows, prices={"AVAV": PRICE}, snapshots=snapshots)["wheels"]
    (wheel,) = [wheel for wheel in wheels if wheel["underlying"] == "AVAV"]
    return wheel


def _option_rows():
    return [row for row in BROKER_ROWS if row[2].startswith("-")]


class TestBrokerRowCash(unittest.TestCase):
    """Item 1 and 9: every broker row's Amount is Price x Quantity x 100
    less (sale) or plus (purchase) its own commission and fees."""

    def test_every_row_amount_reconciles(self):
        for day, action, symbol, qty, price, commission, fees, amount, _ in BROKER_ROWS:
            if action == ASSIGNED:
                self.assertEqual(amount, 0.0)  # the shares row carries the cash
                continue
            gross = price * abs(qty) * (100 if symbol.startswith("-") else 1)
            expected = gross - commission - fees if qty < 0 else -(gross + commission + fees)
            with self.subTest(day=day, symbol=symbol):
                self.assertAlmostEqual(amount, expected, places=2)

    def test_fee_totals(self):
        commission = sum(row[5] for row in BROKER_ROWS)
        fees = sum(row[6] for row in BROKER_ROWS)
        self.assertAlmostEqual(commission, 27.30, places=2)
        self.assertAlmostEqual(fees, 0.87, places=2)
        self.assertAlmostEqual(_wheel()["total_fees_commissions"], 28.17, places=2)


class TestPremiumBooks(unittest.TestCase):
    """Item 2: premium sold before and after fees, bought back, still open."""

    def setUp(self):
        self.wheel = _wheel()
        self.book = self.wheel["option_books"]["wheel"]

    def test_premium_before_and_after_fees(self):
        sold = [row for row in _option_rows() if row[1] == STO]
        before_fees = sum(row[4] * -row[3] * 100 for row in sold)  # 13,554.00
        opening_fees = sum(row[5] + row[6] for row in sold)  # 20.14
        self.assertAlmostEqual(before_fees, 13554.00, places=2)
        self.assertAlmostEqual(opening_fees, 20.14, places=2)
        self.assertAlmostEqual(self.wheel["premium_sold_before_fees"], before_fees, places=2)
        self.assertAlmostEqual(self.wheel["gross_premium_received"], before_fees - opening_fees, places=2)

    def test_bought_back_and_open_premium(self):
        bought = [row for row in _option_rows() if row[1] == BTC]
        self.assertAlmostEqual(sum(row[7] for row in bought), -5038.03, places=2)  # 5,030.00 + 8.03 fees
        self.assertAlmostEqual(self.book["bought_back"], -5038.03, places=2)
        self.assertAlmostEqual(self.book["open_premium"], 1197.98 + 209.34 + 418.67, places=2)
        self.assertAlmostEqual(self.book["fees"], 28.17, places=2)

    def test_mark_to_market_split(self):
        # Option side: realized + open calls at their Dec 18 last trade.
        option_side = OPTION_REALIZED + (1825.99 - 300 * (2.65 + 0.42))  # 6,669.84 + 904.99
        holding_side = 300 * (PRICE - 157.5) + 300 * (PRICE - 150.0)  # -9,852.00
        self.assertAlmostEqual(self.wheel["option_mtm_pl"], option_side, places=2)
        self.assertAlmostEqual(self.wheel["holding_mtm_pl"], holding_side, places=2)
        self.assertAlmostEqual(self.wheel["mark_to_market_pl"], option_side + holding_side, places=2)


class TestTransactionsTable(unittest.TestCase):
    """Item 9: the table splits one broker fill closing two opens and merges
    two broker rows of one order, without changing any total."""

    def setUp(self):
        self.rows = _wheel()["transactions"]

    def test_split_buy_back_keeps_the_broker_total(self):
        # One broker row bought back 3 Sep 25 $157.50 puts opened on two days.
        parts = [r for r in self.rows if r["date"] == "2026-09-24" and r["type"] == "Buy Put"]
        self.assertEqual(sorted(r["quantity"] for r in parts), [1.0, 2.0])
        self.assertAlmostEqual(sum(r["net_cash_flow"] for r in parts), -1315.99, places=2)
        self.assertAlmostEqual(sum(r["fees"] for r in parts), 1.95 + 0.04, places=2)

    def test_merged_sale_keeps_the_broker_total(self):
        # Two broker rows (1 + 2 contracts) of the Dec 31 $160 call.
        (merged,) = [r for r in self.rows if r["date"] == "2026-12-09" and r["strike"] == 160.0]
        self.assertEqual(merged["quantity"], 3.0)
        self.assertAlmostEqual(merged["net_cash_flow"], 209.34 + 418.67, places=2)
        self.assertAlmostEqual(merged["fees"], 0.65 + 0.01 + 1.30 + 0.03, places=2)

    def test_no_fee_or_cash_counted_twice(self):
        self.assertAlmostEqual(sum(r["fees"] for r in self.rows), 28.17, places=2)
        option_cash = sum(row[7] for row in _option_rows())  # 8,495.83
        self.assertAlmostEqual(sum(r["net_cash_flow"] for r in self.rows), option_cash - 92250.0, places=2)
        self.assertAlmostEqual(self.rows[-1]["running_cash_flow"], option_cash - 92250.0, places=2)


class TestLotBreakEvens(unittest.TestCase):
    """Item 5: each lot's Breakeven column is its raw cost less only the
    option cash its own shares earned (CLAUDE.md lot-level option credit)."""

    # Put roll chain ending in the Oct 1 $157.50 assignment:
    # P142 + P150 Sep 18 + P149 + both Sep 25 $157.50 opens + the Oct 2 $157.50.
    CHAIN_TO_LOT_1 = (349.34 - 119.66) + (299.34 - 150.66) + (329.34 - 150.66) + (329.34 + 398.67 - 1315.99) + 2160.96
    # Oct 2 $150 put rolled on Oct 1 into the Nov 6 $150, assigned Nov 4.
    CHAIN_TO_LOT_2 = (897.99 - 2791.99) + 4377.91
    CALLS_ON_300 = (903.99 - 105.04) + (403.01 - 150.04)  # sold while only lot 1 was held
    CALLS_ON_600 = (1257.98 - 253.99) + (1197.98 + 209.34 + 418.67)  # sold while both lots were held

    def test_hand_figures(self):
        self.assertAlmostEqual(self.CHAIN_TO_LOT_1, 2130.02, places=2)
        self.assertAlmostEqual(self.CHAIN_TO_LOT_2, 2483.91, places=2)
        # Every AVAV option dollar lands on a lot: nothing stays wheel-level.
        total = self.CHAIN_TO_LOT_1 + self.CHAIN_TO_LOT_2 + self.CALLS_ON_300 + self.CALLS_ON_600
        self.assertAlmostEqual(total, sum(row[7] for row in _option_rows()), places=2)

    def test_each_lot_break_even(self):
        lot_1 = 157.5 - self.CHAIN_TO_LOT_1 / 300 - self.CALLS_ON_300 / 300 - self.CALLS_ON_600 / 600
        lot_2 = 150.0 - self.CHAIN_TO_LOT_2 / 300 - self.CALLS_ON_600 / 600
        self.assertAlmostEqual(lot_1, 142.18, places=2)  # 142.1769
        self.assertAlmostEqual(lot_2, 137.00, places=2)  # 137.0037
        lots = {lot["acquired"]: lot for lot in _wheel()["share_lots"]}
        self.assertEqual(sorted(lots), ["2026-10-01", "2026-11-04"])
        self.assertAlmostEqual(lots["2026-10-01"]["net_adjusted_cost_basis"], lot_1, places=2)
        self.assertAlmostEqual(lots["2026-11-04"]["net_adjusted_cost_basis"], lot_2, places=2)
        # With every dollar on a lot, the share-weighted lot figure is the wheel's.
        self.assertAlmostEqual((lot_1 + lot_2) / 2, 139.59, places=2)

    def test_broker_basis_is_a_different_definition(self):
        # Fidelity's Positions file (Nov 30) shows $85,711.13 for the 600
        # shares: each lot's cost less only its own assigned put's premium.
        # The app keeps the raw strike as the lot cost; documented, not a defect.
        self.assertAlmostEqual(47250 - 2160.96 + 45000 - 4377.91, 85711.13, places=2)
        lots = _wheel()["share_lots"]
        self.assertEqual(sorted(lot["basis_per_share"] for lot in lots), [150.0, 157.5])


def _daily_capital_through(last: date) -> list[float]:
    """Open put strikes x 100 x contracts, plus the cost of shares held, each
    day Sep 14 to ``last``. A put stops counting on its close/assignment day;
    the assigned shares count from that same day."""
    puts = [
        (142, 1, "2026-09-14", "2026-09-14"),
        (150, 1, "2026-09-14", "2026-09-16"),
        (149, 1, "2026-09-16", "2026-09-17"),
        (157.5, 1, "2026-09-17", "2026-09-24"),
        (157.5, 2, "2026-09-21", "2026-09-24"),
        (150, 3, "2026-09-23", "2026-10-01"),
        (157.5, 3, "2026-09-24", "2026-10-01"),
        (150, 3, "2026-10-01", "2026-11-04"),
    ]
    lots = [(47250.0, date(2026, 10, 1)), (45000.0, date(2026, 11, 4))]
    capital, day = [], START
    while day <= last:
        open_puts = sum(s * 100 * n for s, n, o, c in puts if date.fromisoformat(o) <= day < date.fromisoformat(c))
        capital.append(open_puts + sum(cost for cost, acquired in lots if day >= acquired))
        day += timedelta(days=1)
    return capital


class TestRealThroughDate(unittest.TestCase):
    """Item 8, measured through the account's real last date (Dec 16)."""

    def setUp(self):
        self.wheel = _wheel()

    def test_capital_hand_figures(self):
        capital = _daily_capital_through(THROUGH)
        self.assertEqual(len(capital), 94)  # Sep 14 - Dec 16 inclusive
        self.assertTrue(all(day > 0 for day in capital))  # no $0 day to exclude
        # 2 x 15,000 + 14,900 + 4 x 15,750 + 2 x 47,250 + 85 x 92,250 = 8,043,650
        self.assertEqual(sum(capital), 8043650.0)

    def test_days_active_and_profit_per_day(self):
        # Both ends counted: 14 Sep - 16 Dec 2026 is 94 days.
        days_active = (THROUGH - START).days + 1
        self.assertEqual(days_active, 94)
        self.assertEqual(self.wheel["days_active"], days_active)
        self.assertAlmostEqual(self.wheel["profit_per_day"], round(OPTION_REALIZED / 94, 2), places=2)  # 70.95
        # P&L per day held doesn't depend on the through date: 90 leg-days.
        self.assertAlmostEqual(self.wheel["pl_per_day_held"], round(OPTION_REALIZED / 90, 2), places=2)  # 74.11

    def test_average_capital_roi_and_annualized_roc(self):
        average = 8043650.0 / 94  # 85,570.74
        self.assertAlmostEqual(self.wheel["avg_collateral"], average, places=2)
        self.assertAlmostEqual(self.wheel["roi_on_avg_wheel_pct"], 100 * OPTION_REALIZED / average, places=6)
        roc = 100 * OPTION_REALIZED / average * 365 / 94
        self.assertAlmostEqual(roc, 30.27, places=2)
        self.assertAlmostEqual(self.wheel["annualized_wheel_roc_pct"], roc, places=6)

    def test_capital_now_and_profit_target(self):
        self.assertAlmostEqual(self.wheel["capital_committed_now"], 92250.0, places=2)  # calls covered by shares
        floor = max(92250.0 / 600, 139.59)  # cost basis beats both break-evens
        self.assertEqual(self.wheel["profit_target"], math.ceil(floor * 1.02 / 0.5) * 0.5)  # 157.0


# Realized option P&L by close date (legs dated at close; assignments keep
# their whole premium on the assignment date).
_REALIZED_BY_DAY = [
    ("2026-09-14", 349.34 - 119.66),
    ("2026-09-16", 299.34 - 150.66),
    ("2026-09-17", 329.34 - 150.66),
    ("2026-09-24", 329.34 + 398.67 - 1315.99),
    ("2026-10-01", 897.99 - 2791.99 + 2160.96),
    ("2026-10-14", 903.99 - 105.04),
    ("2026-10-23", 403.01 - 150.04),
    ("2026-11-04", 4377.91),
    ("2026-11-17", 1257.98 - 253.99),
]


class TestWeeklyPpdSeries(unittest.TestCase):
    """The Trade Log's weekly PPD chart for this wheel."""

    def setUp(self):
        rows = [{"date": day, "option_pl": pl} for day, pl in _REALIZED_BY_DAY]
        # AVAV-2026-1 is one wheel, open from 14 Sep 2026 and still active at THROUGH.
        self.series = weekly_ppd_series(rows, [(START, THROUGH)], THROUGH)
        self.by_week = {row["week_start"]: row for row in self.series}

    def test_hand_figures(self):
        self.assertAlmostEqual(sum(pl for _, pl in _REALIZED_BY_DAY), OPTION_REALIZED, places=2)

    def test_last_point_is_the_headline_ppd(self):
        # 14 Sep - 16 Dec 2026 inclusive: 17 + 31 + 30 + 16 = 94 open days.
        self.assertEqual(self.series[-1]["cum_days"], 94)
        self.assertAlmostEqual(self.series[-1]["cum_ppd"], round(OPTION_REALIZED / 94, 2), places=2)  # 70.95

    # DEFECT (audit Dec 20 2026, unfixed): weekly_ppd_series ends at the last
    # week that realized P&L (Nov 16-22) instead of the week holding
    # `through` (Dec 14-20), and that Nov 16-22 point is then measured to
    # Dec 16: its tooltip reads "PPD to date = $6,669.84 / 93 = $71.72" for a
    # week that ended on day 69 at $96.66/day, and the quiet weeks Nov 23 -
    # Dec 13 are missing from the chart. periodic_pl_series already runs to
    # `through`'s own bucket. Fix: in wheel/metrics.py weekly_ppd_series use
    # `last_week = _monday(through)` (zero-filling the quiet weeks).
    def test_series_runs_to_the_through_week(self):
        self.assertEqual(self.series[-1]["week_start"], "2026-12-14")
        self.assertEqual(self.by_week["2026-11-23"]["option_pl"], 0.0)
        nov_16 = self.by_week["2026-11-16"]
        self.assertEqual(nov_16["cum_days"], (date(2026, 11, 22) - START).days + 1)  # 70
        self.assertAlmostEqual(nov_16["cum_ppd"], round(OPTION_REALIZED / 70, 2), places=2)  # 95.26

    def test_wheel_payload_series_runs_to_the_through_week(self):
        self.assertEqual(_wheel()["ppd_series"][-1]["week_start"], "2026-12-14")


class TestClosedWheelPpdSeries(unittest.TestCase):
    """A wheel that ended before the account's last date: AVAV's first two
    put round trips alone (Sep 14 - Sep 16), with the account trading on to
    Dec 16."""

    def setUp(self):
        rows = [_transaction(row) for row in BROKER_ROWS[:3] + BROKER_ROWS[4:5]] + [_LAST_ACCOUNT_ROW]
        (self.wheel,) = [w for w in _trade_log(rows, prices={"AVAV": PRICE})["wheels"] if w["underlying"] == "AVAV"]
        self.realized = (349.34 - 119.66) + (299.34 - 150.66)  # 378.36

    def test_headline_ppd_uses_the_wheel_end(self):
        # 14, 15 and 16 Sep 2026 are the three days the wheel was open.
        self.assertEqual(self.wheel["end_date"], "2026-09-16")
        self.assertEqual(self.wheel["days_active"], 3)
        self.assertAlmostEqual(self.wheel["profit_per_day"], round(self.realized / 3, 2), places=2)  # 126.12

    # DEFECT (audit Dec 20 2026, unfixed; every closed / no-activity wheel in
    # the real payload, 36 of 62, e.g. joint MU-2025-4 $68.00/day headline vs
    # $0.46/day on its chart): wheel/api.py builds each wheel's ppd_series
    # with the account's `through` date, so a finished wheel's last point
    # divides by days up to the account's last transaction (93 here) instead
    # of its own days active (2): $4.07/day beside a $189.18/day headline.
    # Fix: pass `cycle.end_date or through` to weekly_ppd_series in
    # _trade_log_entry (together with the `last_week = _monday(through)` fix).
    def test_chart_ends_at_the_headline_ppd(self):
        last = self.wheel["ppd_series"][-1]
        self.assertEqual(last["cum_days"], 3)
        self.assertAlmostEqual(last["cum_ppd"], self.wheel["profit_per_day"], places=2)


class TestRunningLotBreakEven(unittest.TestCase):
    """The ledger's per-row figures behind the Profit Target tooltip."""

    def setUp(self):
        rows = _wheel()["transactions"]
        (self.c145,) = [r for r in rows if r["date"] == "2026-12-09" and r["strike"] == 145.0]
        (self.c160,) = [r for r in rows if r["date"] == "2026-12-09" and r["strike"] == 160.0]

    def test_wheel_break_even_after_each_row(self):
        before = (92250.0 - OPTION_REALIZED) / 600  # 142.6336 after the Nov 17 buy-back
        self.assertAlmostEqual(self.c145["running_break_even"], round(before - 1197.98 / 600, 2), places=2)  # 140.64
        self.assertAlmostEqual(self.c160["running_break_even"], 139.59, places=2)

    # Regression (audit Dec 20 2026, fixed): running_lot_break_even used to
    # stop at the end of the row's day, so the Dec 9 $145 call row already
    # counted the $160 calls sold after it that day (139.59 beside a wheel
    # break-even of 140.64). Every AVAV option dollar is lot-attributed, so
    # after each row the two must match. Each option row now carries its
    # engine fill and lot_option_credit leaves out the day's later fills.
    def test_lot_break_even_after_each_row(self):
        self.assertAlmostEqual(self.c145["running_lot_break_even"], self.c145["running_break_even"], places=2)
        self.assertAlmostEqual(self.c160["running_lot_break_even"], 139.59, places=2)

    def test_fill_tags_stay_internal(self):
        self.assertFalse([row for row in _wheel()["transactions"] if "_fill" in row or "_sort" in row])


if __name__ == "__main__":
    unittest.main()
