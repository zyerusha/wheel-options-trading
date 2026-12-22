"""AVAV wheel reconciliation, and the open-option marking it exposed.

The real AVAV-2026-1 wheel (Zafrir's IRA, ``data/zafrir-ira``): every
transaction from Sep 14 to Dec 9 2026, frozen here as the import pipeline
merges them (the two overlapping exports de-duplicated), so the regression
suite never drifts as the account keeps trading.

Every expected figure is re-derived *in this file* from the frozen rows with
plain arithmetic -- sums of the broker's own ``Amount`` column, share counts
times lot prices -- never by calling the code under test a second way.

The audit that produced this file found the option ledger reconciling to the
cent, but the three covered calls sold on Dec 9 were valued as if they would
expire worthless: their whole $1,825.99 premium was counted as already
earned, because the only option prices on hand came from a Positions file
downloaded before they were sold. Open legs are now also marked against the
live option chain (``Dashboard._live_option_last_prices``), the newer price
winning per contract (``newest_option_marks``).
"""

from __future__ import annotations

import os
import sys
import unittest
import math
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_engine import tx  # noqa: E402
from tests.test_trade_log import _option_row, _trade_log  # noqa: E402
from wheel.api import newest_option_marks, open_option_mark_status  # noqa: E402
from wheel.marketdata import OptionChainSnapshot, OptionContractQuote  # noqa: E402
from wheel.parser import ASSIGNED, BTC, BUY_STOCK, SELL_STOCK, STO  # noqa: E402
from wheel.positions import AccountSnapshot  # noqa: E402

_PUT_SHARES = "YOU BOUGHT ASSIGNED PUTS AS OF {} AEROVIRONMENT INC COM USD0.0001 (AVAV) (Margin)"

AVAV_TRANSACTIONS = [
    tx("2026-09-14", STO, "-AVAV260918P142", -1, 3.5, 349.34, commission=0.65, fees=0.01),
    tx("2026-09-14", BTC, "-AVAV260918P142", 1, 1.19, -119.66, commission=0.65, fees=0.01),
    tx("2026-09-14", STO, "-AVAV260918P150", -1, 3.0, 299.34, commission=0.65, fees=0.01),
    tx("2026-09-16", BTC, "-AVAV260918P150", 1, 1.5, -150.66, commission=0.65, fees=0.01),
    tx("2026-09-16", STO, "-AVAV260925P149", -1, 3.3, 329.34, commission=0.65, fees=0.01),
    tx("2026-09-17", BTC, "-AVAV260925P149", 1, 1.5, -150.66, commission=0.65, fees=0.01),
    tx("2026-09-17", STO, "-AVAV260925P157.5", -1, 3.3, 329.34, commission=0.65, fees=0.01),
    tx("2026-09-21", STO, "-AVAV260925P157.5", -2, 2.0, 398.67, commission=1.30, fees=0.03),
    tx("2026-09-23", STO, "-AVAV261002P150", -3, 3.0, 897.99, commission=1.95, fees=0.06),
    tx("2026-09-24", BTC, "-AVAV260925P157.5", 3, 4.38, -1315.99, commission=1.95, fees=0.04),
    tx("2026-09-24", STO, "-AVAV261002P157.5", -3, 7.21, 2160.96, commission=1.95, fees=0.09),
    tx("2026-10-01", BTC, "-AVAV261002P150", 3, 9.3, -2791.99, commission=1.95, fees=0.04),
    tx("2026-10-01", STO, "-AVAV261106P150", -3, 14.6, 4377.91, commission=1.95, fees=0.14),
    tx("2026-10-02", ASSIGNED, "-AVAV261002P157.5", 3, None, 0.0, as_of="2026-10-01"),
    tx("2026-10-02", BUY_STOCK, "AVAV", 300, 157.5, -47250.0, as_of="2026-10-01", action_raw=_PUT_SHARES.format("10-01-26")),
    tx("2026-10-02", STO, "-AVAV261030C160", -3, 3.02, 903.99, commission=1.95, fees=0.06),
    tx("2026-10-14", BTC, "-AVAV261030C160", 3, 0.35, -105.04, fees=0.04),
    tx("2026-10-16", STO, "-AVAV261120C155", -3, 1.35, 403.01, commission=1.95, fees=0.04),
    tx("2026-10-23", BTC, "-AVAV261120C155", 3, 0.5, -150.04, fees=0.04),
    tx("2026-11-05", ASSIGNED, "-AVAV261106P150", 3, None, 0.0, as_of="2026-11-04"),
    tx("2026-11-05", BUY_STOCK, "AVAV", 300, 150.0, -45000.0, as_of="2026-11-04", action_raw=_PUT_SHARES.format("11-04-26")),
    tx("2026-11-09", STO, "-AVAV261211C150", -3, 4.2, 1257.98, commission=1.95, fees=0.07),
    tx("2026-11-17", BTC, "-AVAV261211C150", 3, 0.84, -253.99, commission=1.95, fees=0.04),
    tx("2026-12-09", STO, "-AVAV261231C145", -3, 4.0, 1197.98, commission=1.95, fees=0.07),
    tx("2026-12-09", STO, "-AVAV261231C160", -1, 2.1, 209.34, commission=0.65, fees=0.01),
    tx("2026-12-09", STO, "-AVAV261231C160", -2, 2.1, 418.67, commission=1.30, fees=0.03),
]

PRICE = 137.33  # AVAV's close on Dec 18 2026, the price the audit ran against
OPEN_SYMBOLS = {"AVAV261231C145", "AVAV261231C160"}
# Last trade on Dec 18 2026 for the two open calls (Yahoo's chain, as audited).
LAST_PRICE = {"AVAV261231C145": 2.65, "AVAV261231C160": 0.42}


def _option_rows():
    return [t for t in AVAV_TRANSACTIONS if t.occ_symbol]


# ---- the independent reconstruction, straight off the frozen rows ----
OPTION_CASH = round(sum(t.amount for t in _option_rows()), 2)  # every option row's Amount
OPEN_CASH = round(sum(t.amount for t in _option_rows() if t.action == STO and t.occ_symbol in OPEN_SYMBOLS), 2)
SOLD_CASH = round(sum(t.amount for t in _option_rows() if t.action == STO), 2)
FEES = round(sum(t.commission + t.fees for t in AVAV_TRANSACTIONS), 2)
COST_TO_CLOSE = 300 * LAST_PRICE["AVAV261231C145"] + 300 * LAST_PRICE["AVAV261231C160"]
SHARES_MARKED = 300 * (PRICE - 157.5) + 300 * (PRICE - 150.0)


def _avav(**kwargs) -> dict:
    (wheel,) = _trade_log(AVAV_TRANSACTIONS, prices={"AVAV": PRICE}, **kwargs)["wheels"]
    return wheel


def _positions_file(as_of: datetime, marks: dict[str, float]) -> list[AccountSnapshot]:
    return [
        AccountSnapshot(
            account_number="Z1",
            account_name="IRA",
            as_of=as_of,
            as_of_source="footer",
            rows=[_option_row("-" + symbol, last_price=price) for symbol, price in marks.items()],
        )
    ]


class TestHandDerivedFigures(unittest.TestCase):
    """Sanity-check this file's own arithmetic against the audit's hand
    figures, so a typo in the frozen rows can't make both sides agree."""

    def test_reconstruction(self):
        self.assertEqual(len(AVAV_TRANSACTIONS), 26)
        self.assertAlmostEqual(SOLD_CASH, 13533.86, places=2)
        self.assertAlmostEqual(OPTION_CASH, 8495.83, places=2)  # 13,533.86 sold - 5,038.03 bought back
        self.assertAlmostEqual(OPEN_CASH, 1825.99, places=2)  # 1,197.98 + 209.34 + 418.67
        self.assertAlmostEqual(FEES, 28.17, places=2)
        self.assertAlmostEqual(COST_TO_CLOSE, 921.00, places=2)
        self.assertAlmostEqual(SHARES_MARKED, -9852.00, places=2)


class TestAvavLedger(unittest.TestCase):
    def setUp(self):
        self.wheel = _avav()

    def test_premium_sold_is_net_of_opening_fees(self):
        # Before fees it would be 13,554.00; the tile shows cash actually credited.
        self.assertAlmostEqual(self.wheel["gross_premium_received"], SOLD_CASH, places=2)

    def test_fees_counted_once(self):
        self.assertAlmostEqual(self.wheel["total_fees_commissions"], FEES, places=2)

    def test_realized_option_pl_excludes_open_legs(self):
        # Every option dollar is either realized or still riding on an open leg.
        self.assertAlmostEqual(self.wheel["option_realized_pl"], OPTION_CASH - OPEN_CASH, places=2)
        self.assertAlmostEqual(self.wheel["option_realized_pl"], 6669.84, places=2)

    def test_assignments_are_not_option_cash(self):
        # The two put assignments bought 600 shares at the strike; that cash is
        # stock cost, never an option expense, and kept the premium realized.
        self.assertEqual(self.wheel["shares_held"], 600.0)
        self.assertAlmostEqual(self.wheel["cost_basis_per_share"], (47250 + 45000) / 600, places=2)
        self.assertAlmostEqual(self.wheel["stock_realized_pl"], 0.0, places=2)
        self.assertAlmostEqual(self.wheel["stock_unrealized_pl"], SHARES_MARKED, places=2)

    def test_open_contracts_and_capital(self):
        self.assertEqual(self.wheel["open_contracts"], 6)
        # Calls covered by tracked shares tie up no extra capital.
        self.assertAlmostEqual(self.wheel["capital_committed_now"], 47250 + 45000, places=2)


class TestAvavMarkToMarket(unittest.TestCase):
    def assertReconciles(self, wheel: dict) -> None:
        self.assertEqual(
            wheel["mark_to_market_pl"],
            round(wheel["option_realized_pl"] + wheel["open_option_pl"] + wheel["stock_unrealized_pl"], 2),
        )

    def test_no_price_for_the_open_calls_is_flagged_estimate(self):
        # Nothing prices the calls: each falls back to its whole premium, and
        # the figure says it is an estimate rather than a mark.
        wheel = _avav()
        self.assertFalse(wheel["open_option_pl_marked"])
        self.assertAlmostEqual(wheel["open_option_pl"], OPEN_CASH, places=2)
        self.assertReconciles(wheel)

    def test_positions_file_from_before_the_calls_leaves_them_unmarked(self):
        # The regression: the newest Positions file predates the Dec 9 calls.
        wheel = _avav(snapshots=_positions_file(datetime(2026, 11, 30, 17, 0), {"AVAV261211C150": 1.10}))
        self.assertFalse(wheel["open_option_pl_marked"])

    def test_live_chain_marks_the_calls(self):
        wheel = _avav_with_chain(
            {
                "AVAV261231C145": (LAST_PRICE["AVAV261231C145"], datetime(2026, 12, 18, 20, 37, tzinfo=timezone.utc)),
                "AVAV261231C160": (LAST_PRICE["AVAV261231C160"], datetime(2026, 12, 18, 20, 10, tzinfo=timezone.utc)),
            }
        )
        if wheel is None:
            self.skipTest("the Dec 31 2026 calls have expired; the chain is only read for unexpired legs")
        self.assertTrue(wheel["open_option_pl_marked"])
        self.assertAlmostEqual(wheel["open_option_pl"], OPEN_CASH - COST_TO_CLOSE, places=2)
        self.assertAlmostEqual(wheel["open_option_pl"], 904.99, places=2)
        self.assertAlmostEqual(wheel["mark_to_market_pl"], -2277.17, places=2)
        self.assertReconciles(wheel)

    def test_same_marks_from_a_positions_file(self):
        # Date-independent twin of the live-chain test: the same Last prices
        # from a Positions file give the same marked result.
        wheel = _avav(snapshots=_positions_file(datetime(2026, 12, 18, 17, 0), LAST_PRICE))
        self.assertTrue(wheel["open_option_pl_marked"])
        self.assertAlmostEqual(wheel["open_option_pl"], OPEN_CASH - COST_TO_CLOSE, places=2)
        self.assertAlmostEqual(wheel["mark_to_market_pl"], 6669.84 + 904.99 - 9852.00, places=2)
        self.assertReconciles(wheel)


def _chain(expiry: date, quotes: dict[str, tuple[float, datetime]], right: str = "C") -> OptionChainSnapshot:
    from wheel.parser import parse_occ_symbol

    contracts = []
    for symbol, (last, traded) in quotes.items():
        _, _, strike, _ = parse_occ_symbol(symbol)
        contracts.append(
            OptionContractQuote(
                contract_symbol=symbol,
                strike=strike,
                right=right,
                bid=None,
                ask=None,
                last_price=last,
                last_trade_date=traded,
                implied_volatility=None,
                in_the_money=None,
            )
        )
    return OptionChainSnapshot("AVAV", expiry, PRICE, None, tuple(contracts))


def _avav_with_chain(quotes: dict[str, tuple[float, datetime]]) -> dict | None:
    expiry = date(2026, 12, 31)
    if expiry < date.today():
        return None
    return _avav(option_chains={("AVAV", expiry): _chain(expiry, quotes)})


class TestLiveChainMarks(unittest.TestCase):
    """Date-independent: a leg expiring in 2099 is always still open."""

    STO_FAR = [tx("2026-12-01", STO, "-AVAV991217C200", -1, 5.0, 499.34, commission=0.65, fees=0.01)]
    EXPIRY = date(2099, 12, 17)

    def _wheel(self, *, chain_last=None, traded=None, snapshot=None):
        chains = {}
        if chain_last is not None:
            chains[("AVAV", self.EXPIRY)] = _chain(self.EXPIRY, {"AVAV991217C200": (chain_last, traded)})
        (wheel,) = _trade_log(self.STO_FAR, prices={"AVAV": PRICE}, option_chains=chains, snapshots=snapshot)["wheels"]
        return wheel

    def test_chain_price_marks_a_leg_no_positions_file_has(self):
        wheel = self._wheel(chain_last=1.20, traded=datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc))
        self.assertTrue(wheel["open_option_pl_marked"])
        self.assertAlmostEqual(wheel["open_option_pl"], 499.34 - 120.0, places=2)

    def test_newer_positions_file_beats_an_older_chain_trade(self):
        wheel = self._wheel(
            chain_last=1.20,
            traded=datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc),
            snapshot=_positions_file(datetime(2026, 12, 18, 17, 0), {"AVAV991217C200": 0.80}),
        )
        self.assertAlmostEqual(wheel["open_option_pl"], 499.34 - 80.0, places=2)

    def test_newer_chain_trade_beats_an_older_positions_file(self):
        wheel = self._wheel(
            chain_last=1.20,
            traded=datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc),
            snapshot=_positions_file(datetime(2026, 11, 30, 17, 0), {"AVAV991217C200": 0.80}),
        )
        self.assertAlmostEqual(wheel["open_option_pl"], 499.34 - 120.0, places=2)

    def test_failed_chain_falls_back_to_the_positions_file(self):
        wheel = self._wheel(snapshot=_positions_file(datetime(2026, 11, 30, 17, 0), {"AVAV991217C200": 0.80}))
        self.assertTrue(wheel["open_option_pl_marked"])
        self.assertAlmostEqual(wheel["open_option_pl"], 499.34 - 80.0, places=2)

    def test_contract_with_no_trade_is_not_invented(self):
        wheel = self._wheel(chain_last=None)
        self.assertFalse(wheel["open_option_pl_marked"])
        self.assertAlmostEqual(wheel["open_option_pl"], 499.34, places=2)


class TestNewestOptionMarks(unittest.TestCase):
    def test_latest_date_wins_regardless_of_source_order(self):
        older = [("X", 1.0, date(2026, 11, 30))]
        newer = [("X", 2.0, date(2026, 12, 18))]
        self.assertEqual(newest_option_marks(older, newer), {"X": (2.0, date(2026, 12, 18))})
        self.assertEqual(newest_option_marks(newer, older), {"X": (2.0, date(2026, 12, 18))})

    def test_same_day_goes_to_the_later_source(self):
        marks = newest_option_marks([("X", 1.0, date(2026, 12, 18))], [("X", 2.0, date(2026, 12, 18))])
        self.assertEqual(marks, {"X": (2.0, date(2026, 12, 18))})

    def test_unknown_date_ranks_oldest(self):
        marks = newest_option_marks([("X", 1.0, date(2020, 1, 1))], [("X", 2.0, None)])
        self.assertEqual(marks, {"X": (1.0, date(2020, 1, 1))})

    def test_prices_pass_through_unchanged(self):
        marks = newest_option_marks([("X", 0.415, date(2026, 1, 1)), ("Y", 0.0, None)])
        self.assertEqual(marks, {"X": (0.415, date(2026, 1, 1)), "Y": (0.0, None)})


class TestOpenOptionMarkStatus(unittest.TestCase):
    """Estimated and stale option values must be identifiable, never silent."""

    def setUp(self):
        from wheel.engine import build_cycles

        (self.cycle,), _ = build_cycles(AVAV_TRANSACTIONS)

    def test_all_priced_and_current(self):
        marks = {symbol: (price, date(2026, 12, 18)) for symbol, price in LAST_PRICE.items()}
        status = open_option_mark_status(self.cycle, marks, latest_session=date(2026, 12, 18))
        self.assertEqual(status["open_option_marks_as_of"], "2026-12-18")
        self.assertEqual(status["open_option_legs_unpriced"], 0)
        self.assertEqual(status["open_option_legs_stale"], 0)

    def test_price_older_than_the_latest_close_is_stale(self):
        marks = {
            "AVAV261231C145": (2.65, date(2026, 12, 18)),
            "AVAV261231C160": (0.42, date(2026, 12, 17)),
        }
        status = open_option_mark_status(self.cycle, marks, latest_session=date(2026, 12, 18))
        self.assertEqual(status["open_option_marks_as_of"], "2026-12-17")
        self.assertEqual(status["open_option_legs_stale"], 1)

    def test_missing_price_is_counted_not_zeroed(self):
        status = open_option_mark_status(self.cycle, {}, latest_session=date(2026, 12, 18))
        self.assertEqual(status["open_option_legs_unpriced"], 2)  # the $145 and the $160 calls
        self.assertIsNone(status["open_option_marks_as_of"])


class TestTwoBreakEvens(unittest.TestCase):
    """Cash-flow break-even treats open options as expiring worthless; the
    liquidation break-even buys them back at their current price, so it is
    the one that reconciles with mark-to-market P&L."""

    SHARES = 600
    SHARE_COST = 300 * 157.5 + 300 * 150.0  # $92,250, the two assignments

    def test_cash_flow_break_even(self):
        wheel = _avav(snapshots=_positions_file(datetime(2026, 12, 18, 17, 0), LAST_PRICE))
        expected = (self.SHARE_COST - OPTION_CASH) / self.SHARES  # (92,250 - 8,495.83) / 600
        self.assertAlmostEqual(wheel["break_even_price"], expected, places=2)
        self.assertAlmostEqual(wheel["break_even_price"], 139.59, places=2)

    def test_liquidation_break_even_includes_cost_to_close(self):
        wheel = _avav(snapshots=_positions_file(datetime(2026, 12, 18, 17, 0), LAST_PRICE))
        expected = (self.SHARE_COST - OPTION_CASH + COST_TO_CLOSE) / self.SHARES  # (92,250 - 8,495.83 + 921) / 600
        self.assertAlmostEqual(wheel["liquidation_break_even_price"], expected, places=2)
        self.assertAlmostEqual(wheel["liquidation_break_even_price"], 141.13, places=2)
        self.assertEqual(wheel["liquidation_break_even_shares"], self.SHARES)
        self.assertAlmostEqual(wheel["liquidation_break_even_gap_per_share"], expected - PRICE, places=2)

    def test_liquidation_break_even_reconciles_with_mark_to_market(self):
        wheel = _avav(snapshots=_positions_file(datetime(2026, 12, 18, 17, 0), LAST_PRICE))
        implied = (PRICE - wheel["liquidation_break_even_price"]) * self.SHARES
        # Within rounding of the published per-share price to the cent.
        self.assertAlmostEqual(implied, wheel["mark_to_market_pl"], delta=0.005 * self.SHARES)
        self.assertAlmostEqual(wheel["mark_to_market_pl"], -2277.17, places=2)

    def test_unpriced_options_make_the_two_equal(self):
        # With no price, an open option counts at its whole premium in both.
        wheel = _avav()
        self.assertAlmostEqual(wheel["liquidation_break_even_price"], wheel["break_even_price"], places=2)


# ---- performance metrics, each worked out by hand from the rows above ----
# Closed legs (open -> close date, net cash). Days held are floored at 1.
CLOSED_LEGS = [
    ("P142 0918", "2026-09-14", "2026-09-14", 349.34 - 119.66),
    ("P150 0918", "2026-09-14", "2026-09-16", 299.34 - 150.66),
    ("P149 0925", "2026-09-16", "2026-09-17", 329.34 - 150.66),
    ("P157.5 0925 x1", "2026-09-17", "2026-09-24", 329.34 - 1315.99 / 3),
    ("P157.5 0925 x2", "2026-09-21", "2026-09-24", 398.67 - 1315.99 * 2 / 3),
    ("P150 1002", "2026-09-23", "2026-10-01", 897.99 - 2791.99),
    ("P157.5 1002 assigned", "2026-09-24", "2026-10-01", 2160.96),
    ("P150 1106 assigned", "2026-10-01", "2026-11-04", 4377.91),
    ("C160 1030", "2026-10-02", "2026-10-14", 903.99 - 105.04),
    ("C155 1120", "2026-10-16", "2026-10-23", 403.01 - 150.04),
    ("C150 1211", "2026-11-09", "2026-11-17", 1257.98 - 253.99),
]
# Closed by buying back and selling a replacement put the same day.
ROLLED = {"P142 0918", "P150 0918", "P149 0925", "P157.5 0925 x1", "P157.5 0925 x2", "P150 1002"}
START, LAST = date(2026, 9, 14), date(2026, 12, 9)


def _days_held(leg) -> int:
    return max(1, (date.fromisoformat(leg[2]) - date.fromisoformat(leg[1])).days)


def _daily_capital() -> list[float]:
    """Each day Sep 14 - Dec 9: open put strikes x 100 per contract, plus the
    cost of shares held. A put stops counting on its close / assignment date;
    assigned shares count from that same date."""
    puts = [  # strike, contracts, opened, closed (None = assigned on the date shares arrive)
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
    while day <= LAST:
        open_puts = sum(
            strike * 100 * n for strike, n, o, c in puts if date.fromisoformat(o) <= day < date.fromisoformat(c)
        )
        capital.append(open_puts + sum(cost for cost, acquired in lots if day >= acquired))
        day += timedelta(days=1)
    return capital


class TestAvavPerformanceMetrics(unittest.TestCase):
    def setUp(self):
        self.wheel = _avav(snapshots=_positions_file(datetime(2026, 12, 18, 17, 0), LAST_PRICE))
        self.realized = sum(leg[3] for leg in CLOSED_LEGS)

    def test_closed_legs_sum_to_realized_option_pl(self):
        self.assertEqual(len(CLOSED_LEGS), self.wheel["closed_leg_count"])
        self.assertAlmostEqual(self.realized, 6669.84, places=2)
        self.assertAlmostEqual(self.wheel["option_realized_pl"], self.realized, places=2)

    def test_win_rate(self):
        wins = sum(1 for leg in CLOSED_LEGS if leg[3] > 0)
        losses = sum(1 for leg in CLOSED_LEGS if leg[3] < 0)
        self.assertEqual((self.wheel["wins"], self.wheel["losses"]), (wins, losses))
        self.assertAlmostEqual(self.wheel["win_rate_pct"], 100 * wins / (wins + losses), places=6)

    def test_roll_rate(self):
        self.assertEqual(self.wheel["rolled_legs"], len(ROLLED))
        self.assertAlmostEqual(self.wheel["roll_rate_pct"], 100 * len(ROLLED) / len(CLOSED_LEGS), places=6)

    def test_days_in_trade_and_pl_per_day_held(self):
        total_days = sum(_days_held(leg) for leg in CLOSED_LEGS)
        self.assertEqual(total_days, 90)
        self.assertEqual(self.wheel["total_days_held"], total_days)
        self.assertAlmostEqual(self.wheel["avg_days_in_trade"], total_days / len(CLOSED_LEGS), places=6)
        self.assertAlmostEqual(self.wheel["pl_per_day_held"], round(self.realized / total_days, 2), places=2)

    def test_profit_per_day(self):
        days_active = (LAST - START).days + 1  # 87: first trade day to the last ledger date, both counted
        self.assertEqual(self.wheel["days_active"], days_active)
        self.assertAlmostEqual(self.wheel["profit_per_day"], round(self.realized / days_active, 2), places=2)

    def test_average_capital_and_annualized_roc(self):
        capital = _daily_capital()
        average = sum(capital) / len(capital)  # every day had money committed
        self.assertTrue(all(day > 0 for day in capital))
        self.assertAlmostEqual(self.wheel["avg_collateral"], average, places=2)
        self.assertAlmostEqual(average, 85033.33, places=2)
        roc = 100 * self.realized / average * 365 / ((LAST - START).days + 1)
        self.assertAlmostEqual(self.wheel["annualized_wheel_roc_pct"], roc, places=6)

    def test_profit_target(self):
        cost_basis = (300 * 157.5 + 300 * 150.0) / 600  # 153.75, above both break-evens
        target = math.ceil(cost_basis * 1.02 / 0.5) * 0.5  # 156.825 rounded up to $0.50
        self.assertEqual(self.wheel["profit_target"], target)
        self.assertEqual(target, 157.0)

    def test_capital_committed_now(self):
        self.assertAlmostEqual(self.wheel["capital_committed_now"], 300 * 157.5 + 300 * 150.0, places=2)


class TestStockFeesReachStockPl(unittest.TestCase):
    """Stock cash is the row's own Amount, so its commission and fees (and the
    exact fill behind a rounded Price) are counted in stock P&L exactly once."""

    def _wheel(self, rows, price):
        (wheel,) = _trade_log(rows, prices={"NRO": price})["wheels"]
        return wheel

    def test_sale_fee_reduces_realized_pl(self):
        rows = [
            tx("2025-06-05", BUY_STOCK, "NRO", 100, 10.00, -1000.00),
            # $0.05 SEC fee on the sale: Amount 1,099.95, not 100 x $11.
            tx("2025-10-17", SELL_STOCK, "NRO", -100, 11.00, 1099.95, fees=0.05),
        ]
        self.assertAlmostEqual(self._wheel(rows, 11.0)["stock_realized_pl"], 1099.95 - 1000.00, places=2)

    def test_rounded_price_uses_the_exact_amount(self):
        # The real NRO sale: 6,000 shares shown at $3.13, Amount $18,759 ($3.1265).
        rows = [
            tx("2025-06-05", BUY_STOCK, "NRO", 3000, 3.22, -9660.0),
            tx("2025-06-16", BUY_STOCK, "NRO", 3000, 3.16, -9480.0),
            tx("2025-10-17", SELL_STOCK, "NRO", -6000, 3.13, 18759.0),
        ]
        self.assertAlmostEqual(self._wheel(rows, 3.0)["stock_realized_pl"], 18759.0 - 9660.0 - 9480.0, places=2)

    def test_buy_commission_is_part_of_cost(self):
        rows = [tx("2025-06-05", BUY_STOCK, "NRO", 100, 10.00, -1004.95, commission=4.95)]
        wheel = self._wheel(rows, 12.0)
        self.assertAlmostEqual(wheel["cost_basis_per_share"], 10.0495, places=2)
        self.assertAlmostEqual(wheel["stock_unrealized_pl"], 1200.0 - 1004.95, places=2)

    def test_row_without_amount_falls_back_to_price_and_fees(self):
        rows = [
            tx("2025-06-05", BUY_STOCK, "NRO", 100, 10.00, 0.0, commission=1.00),
            tx("2025-10-17", SELL_STOCK, "NRO", -100, 11.00, 0.0, fees=1.00),
        ]
        self.assertAlmostEqual(self._wheel(rows, 11.0)["stock_realized_pl"], 1099.0 - 1001.0, places=2)


if __name__ == "__main__":
    unittest.main()
