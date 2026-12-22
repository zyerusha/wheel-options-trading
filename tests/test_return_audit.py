"""Money-weighted returns (XIRR) and index comparisons, checked against figures
worked out by hand from the rows in each test.

Tests headed "FIXED DEFECT" guard a defect from the December 2026 return audit;
the comment says what the app used to do.
"""

from __future__ import annotations

import os
import sys
import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_engine import tx  # noqa: E402
from wheel import benchmark as bm  # noqa: E402
from wheel.accounts import _combine_account_return, _combine_benchmark, _combine_capital_series  # noqa: E402
from wheel.api import Dashboard, _open_position_row  # noqa: E402
from wheel.engine import build_cycles  # noqa: E402
from wheel.marketdata import PricePoint  # noqa: E402
from wheel.metrics import wheel_cash_flow_events, wheel_terminal_value  # noqa: E402
from wheel.parser import ASSIGNED, BTC, BTO, BUY_STOCK, EXPIRED, SELL_STOCK, STO  # noqa: E402


def flow(day: str, amount: float) -> bm.CashFlowEvent:
    return bm.CashFlowEvent(date=date.fromisoformat(day), amount=amount, label="", source="test")


def wheel_gain(rows, through: str, prices: dict[str, float]) -> float:
    """What is left today less the net dollars put in: the wheel's profit."""
    cycles, _ = build_cycles(rows)
    put_in = sum(amount for _, amount, _ in wheel_cash_flow_events(cycles))
    return wheel_terminal_value(cycles, date.fromisoformat(through), prices) - put_in


class TestXirrByHand(unittest.TestCase):
    def test_ten_percent_in_exactly_one_year(self):
        # 1,000 -> 1,100 over 365 days.
        flows = [(date(2025, 1, 1), -1000.0), (date(2026, 1, 1), 1100.0)]
        self.assertAlmostEqual(bm.xirr(flows), 10.0, places=4)

    def test_a_short_period_is_compounded_up_to_a_year(self):
        # 10% lost in 73 days (a fifth of a year) is 0.9 ** 5 - 1 = -40.951% a year.
        flows = [(date(2026, 1, 1), -1000.0), (date(2026, 3, 15), 900.0)]
        self.assertAlmostEqual(bm.xirr(flows), -40.951, places=3)

    def test_a_later_deposit_is_weighted_by_its_own_time(self):
        # 1,000 for two years plus 1,000 for one year at 10%: 1,210 + 1,100.
        flows = [(date(2025, 1, 1), -1000.0), (date(2026, 1, 1), -1000.0), (date(2027, 1, 1), 2310.0)]
        self.assertAlmostEqual(bm.xirr(flows), 10.0, places=4)


class TestIndexReplayByHand(unittest.TestCase):
    PRICES = {date(2026, 1, 1): 100.0, date(2026, 2, 1): 125.0, date(2026, 3, 1): 150.0}

    def _price(self, day):
        return PricePoint(day, self.PRICES[day])

    def test_deposit_and_withdrawal_trade_at_their_own_day(self):
        # Buy 1,000 / 100 = 10 shares, sell 500 / 125 = 4; 6 x 150 = 900.
        flows = [flow("2026-01-01", 1000.0), flow("2026-02-01", -500.0)]
        index_value = bm.simulate_benchmark(flows, date(2026, 3, 1), self._price)
        self.assertAlmostEqual(index_value, 900.0, places=6)
        # The account ended at 1,000, so it did 100 better than the index.
        compared = bm.compare_to_benchmark(flows, 1000.0, index_value, date(2026, 3, 1))
        self.assertAlmostEqual(compared.value_added, 100.0, places=6)


class TestWheelFlowsAddUpToWheelProfit(unittest.TestCase):
    def test_put_assigned_then_shares_sold(self):
        # 200 premium, 100 shares bought at 50 and sold at 53: 200 + 300 = 500.
        rows = [
            tx("2026-01-05", STO, "ABC260116P50", 1, 2.0, 200.0),
            tx("2026-01-16", ASSIGNED, "ABC260116P50", 1, None, 0.0),
            tx("2026-02-02", SELL_STOCK, "ABC", 100, 53.0, 5300.0),
        ]
        self.assertAlmostEqual(wheel_gain(rows, "2026-02-02", {}), 500.0, places=2)

    # FIXED DEFECT: any lot bought on the day of a put assignment is taken for the
    # assigned lot, so the cash paid for it is never counted as money put in.
    # It returned 1,350: the right 750 plus the 600 the shares cost.
    # Real case: WFC, zafrir-ira, Jan 20 2026, 50 shares at $87 = $4,350.
    def test_shares_bought_on_an_assignment_day_are_money_put_in(self):
        rows = [
            tx("2026-01-05", STO, "ABC260116P50", 1, 2.0, 200.0),
            tx("2026-01-16", ASSIGNED, "ABC260116P50", 1, None, 0.0),
            tx("2026-01-16", BUY_STOCK, "ABC", 10, 60.0, -600.0),
            tx("2026-01-20", STO, "ABC260130C70", 1, 1.0, 100.0),
            tx("2026-01-29", BTC, "ABC260130C70", 1, 0.0, 0.0),
        ]
        # Premium 200 + 100; assigned shares 100 x (55 - 50) = 500; bought
        # shares 10 x (55 - 60) = -50. Total 750.
        self.assertAlmostEqual(wheel_gain(rows, "2026-01-30", {"ABC": 55.0}), 750.0, places=2)

    # FIXED DEFECT: a credit spread is counted as if its short put were backed by the
    # full strike. Today 75,000 + 100 goes in for a position that can lose at
    # most 500 less its credit. Real case: three SPY spreads in wheel-trading (a
    # $10,000 account) put $673,500 into the comparison in three days.
    def test_a_credit_spread_ties_up_its_width_not_the_strike(self):
        rows = [
            tx("2026-01-05", STO, "SPY260116P750", 1, 3.0, 300.0),
            tx("2026-01-05", BTO, "SPY260116P745", 1, 1.0, -100.0),
        ]
        cycles, _ = build_cycles(rows)
        put_in = sum(amount for _, amount, _ in wheel_cash_flow_events(cycles))
        # The width is the collateral: (750 - 745) x 100.
        self.assertAlmostEqual(put_in, 500.0, places=2)


class TestTransfersAreMoneyInOrOut(unittest.TestCase):
    # FIXED DEFECT: Fidelity's "Paid" wording matches no pattern, so the withdrawal
    # is dropped with a warning. Real case: $31,000 out of joint in 2026.
    def test_electronic_transfer_paid_is_a_withdrawal(self):
        self.assertEqual(bm.classify_cashflow("Electronic Funds Transfer Paid (Cash)"), bm.EXTERNAL_OUT)

    # FIXED DEFECT: transfers between accounts are dropped too. For the account that
    # receives the money it is a deposit, not profit. Real case: $2,000 from
    # joint to wheel-trading on Nov 17 2026.
    def test_transfers_between_accounts_move_money_for_each_account(self):
        self.assertEqual(bm.classify_cashflow("TRANSFERRED FROM VS X00-000000-1 (Cash)"), bm.EXTERNAL_IN)
        self.assertEqual(bm.classify_cashflow("TRANSFERRED TO VS X00-000000-1 (Cash)"), bm.EXTERNAL_OUT)


class TestBothSidesUseTheSameDate(unittest.TestCase):
    # FIXED DEFECT: the wheel's shares are priced today, but both sides are dated at
    # the last transaction and the index uses that older day's close. Today the
    # index stays at 100 and "value added" is 2,000. Real case: zafrir-ira's
    # shares at Dec 18 prices against SPY at its Dec 16 close.
    def test_a_stock_that_moves_exactly_like_the_index_adds_nothing(self):
        rows = [
            tx("2026-01-05", STO, "ABC260109P100", 1, 0.0, 0.0),
            tx("2026-01-09", ASSIGNED, "ABC260109P100", 1, None, 0.0),
            tx("2026-01-12", STO, "ABC260116C200", 1, 0.0, 0.0),
            tx("2026-01-14", BTC, "ABC260116C200", 1, 0.01, -1.0),
        ]
        cycles, _ = build_cycles(rows)
        index_prices = [PricePoint(date(2026, 1, 5), 100.0), PricePoint(date(2026, 1, 16), 120.0)]
        dashboard = SimpleNamespace(all_cycles=cycles, last_date=date(2026, 1, 14))
        with mock.patch("wheel.api.marketdata.get_price_series", return_value=(index_prices, [])):
            compared = Dashboard._build_wheel_return(dashboard, {"ABC": 120.0})
        # Both rose from 100 to 120; only the $1 call buy-back separates them.
        self.assertAlmostEqual(compared["value_added"], 0.0, delta=2.0)


class TestMoneyMovedAfterTheLastSnapshot(unittest.TestCase):
    # FIXED DEFECT (no real row triggers it today): a deposit dated after the last
    # Positions snapshot counts as money put in, though the ending value can't
    # contain it. Today a flat account shows a large loss.
    def test_a_deposit_after_the_ending_value_is_left_out(self):
        def snapshot(day: str):
            return SimpleNamespace(
                account_number="X1", as_of=datetime.fromisoformat(day), total_value=1000.0, source=day
            )

        deposit = tx(
            "2026-07-15", "OTHER", "", 0, amount=500.0, action_raw="Electronic Funds Transfer Received (Cash)"
        )
        dashboard = SimpleNamespace(
            snapshots=[snapshot("2026-01-01"), snapshot("2026-06-30")],
            opening_balance=None,
            transactions=[deposit],
        )
        index_prices = [PricePoint(date(2026, 1, 1), 100.0)]
        with mock.patch("wheel.api.marketdata.get_price_series", return_value=(index_prices, [])):
            compared = Dashboard._build_benchmark(dashboard)
        self.assertAlmostEqual(compared["actual"]["xirr_pct"], 0.0, places=2)


class TestSpreadCapitalWhenOneSideCloses(unittest.TestCase):
    def test_flows_still_add_up_when_the_short_put_is_assigned(self):
        rows = [
            tx("2026-01-05", STO, "ABC260116P50", 1, 3.0, 300.0),
            tx("2026-01-05", BTO, "ABC260116P45", 1, 1.0, -100.0),
            tx("2026-01-16", ASSIGNED, "ABC260116P50", 1, None, 0.0),
            tx("2026-01-16", EXPIRED, "ABC260116P45", 1, None, 0.0),
        ]
        cycles, _ = build_cycles(rows)
        by_day: dict = {}
        for day, amount, _ in wheel_cash_flow_events(cycles):
            by_day[day] = by_day.get(day, 0.0) + amount
        # In: the $500 width. On assignment: the other $4,500 of the $5,000
        # strike, less the $200 the options made.
        self.assertAlmostEqual(by_day[date(2026, 1, 5)], 500.0)
        self.assertAlmostEqual(by_day[date(2026, 1, 16)], 4300.0)
        # 200 premium + 100 shares x (48 - 50) = 0.
        self.assertAlmostEqual(wheel_gain(rows, "2026-01-20", {"ABC": 48.0}), 0.0)


class TestHeadlineReturn(unittest.TestCase):
    def test_under_a_year_shows_the_plain_return(self):
        yearly = bm.xirr([(date(2026, 1, 1), -1000.0), (date(2026, 3, 15), 900.0)])
        shown, annualized = bm.headline_return(yearly, date(2026, 1, 1), date(2026, 3, 15))
        self.assertAlmostEqual(shown, -10.0, places=4)
        self.assertFalse(annualized)

    def test_from_one_year_on_shows_the_yearly_rate(self):
        self.assertEqual(bm.headline_return(8.0, date(2025, 1, 1), date(2026, 1, 1)), (8.0, True))


class TestAccountReturnFollowsTheSelectedRange(unittest.TestCase):
    @staticmethod
    def _returns(start=None, end=None, *, typed=((date(2025, 1, 1), 1000.0),), first_trade="2024-12-30"):
        dashboard = SimpleNamespace(
            snapshots=[
                SimpleNamespace(account_number="X1", as_of=datetime.fromisoformat(day), total_value=value, source=day)
                for day, value in (("2026-08-08", 1500.0), ("2026-11-30", 1320.0))
            ],
            account_balances=typed,
            transactions=[
                tx(first_trade, "OTHER", "", 0, amount=0.0, action_raw="Dividend"),
                tx("2026-09-15", "OTHER", "", 0, amount=100.0, action_raw="Electronic Funds Transfer Received (Cash)"),
            ],
        )
        return Dashboard._build_account_return(dashboard, start, end)

    def test_no_range_is_per_full_year(self):
        result = self._returns()
        self.assertTrue(result["headline_is_yearly"])
        self.assertEqual(result["headline_pct"], result["yearly_return_pct"])
        self.assertEqual(result["gain"], 1320.0 - 1000.0 - 100.0)

    def test_a_range_shows_its_own_return_not_a_yearly_rate(self):
        result = self._returns(date(2026, 8, 6), date(2026, 12, 20))
        self.assertEqual((result["period_start"], result["as_of"]), ("2026-08-08", "2026-11-30"))
        self.assertFalse(result["headline_is_yearly"])
        self.assertEqual(result["gain"], -280.0)
        self.assertLess(result["headline_pct"], -17.0)  # 280 lost on 1,500 to 1,600 invested
        self.assertGreater(result["headline_pct"], -18.7)

    def test_a_range_of_over_a_year_is_still_that_ranges_total(self):
        result = self._returns(date(2025, 1, 1), date(2026, 12, 20))
        self.assertFalse(result["headline_is_yearly"])
        self.assertEqual(result["headline_pct"], result["total_return_pct"])

    def test_no_value_at_the_ranges_start_is_never_replaced(self):
        result = self._returns(date(2026, 1, 1), date(2026, 12, 20))
        self.assertFalse(result["available"])
        self.assertEqual(result["missing_value_on"], "2026-01-01")
        self.assertEqual(result["since_first_value"]["period_start"], "2025-01-01")

    def test_a_typed_year_end_value_unlocks_both_years(self):
        typed = ((date(2025, 1, 1), 1000.0), (date(2025, 12, 31), 1200.0))
        self.assertAlmostEqual(self._returns(date(2025, 1, 1), date(2025, 12, 31), typed=typed)["headline_pct"], 20.0)
        self.assertEqual(self._returns(date(2026, 1, 1), None, typed=typed)["start_value"], 1200.0)

    def test_an_account_opened_during_the_range_starts_at_its_first_value(self):
        result = self._returns(date(2026, 1, 1), None, typed=(), first_trade="2026-08-08")
        self.assertEqual(result["period_start"], "2026-08-08")

    def test_combined_never_leaves_an_account_out_quietly(self):
        ready = self._returns(date(2026, 8, 8), None)
        waiting = self._returns(date(2026, 1, 1), None)
        both = _combine_account_return({"a": {"account_return": ready}, "b": {"account_return": ready}})
        self.assertEqual((both["start_value"], both["headline_pct"]), (3000.0, ready["headline_pct"]))
        mixed = _combine_account_return({"a": {"account_return": ready}, "b": {"account_return": waiting}})
        self.assertFalse(mixed["available"])
        self.assertEqual(mixed["missing_accounts"], ["b"])
        self.assertTrue(mixed["since_first_value"]["available"])


class TestReplayGoesNegative(unittest.TestCase):
    @staticmethod
    def _price(day):
        return PricePoint(day, 100.0 if day < date(2026, 2, 1) else 50.0)

    def test_taking_out_more_than_the_index_position_holds(self):
        # $1,000 buys 10 shares; at $50 they hold only $500.
        self.assertTrue(
            bm.replay_goes_negative([flow("2026-01-01", 1000.0), flow("2026-02-01", -600.0)], self._price)
        )
        self.assertFalse(
            bm.replay_goes_negative([flow("2026-01-01", 1000.0), flow("2026-02-01", -500.0)], self._price)
        )


class TestCombinedLeavesOutOwnTransfers(unittest.TestCase):
    @staticmethod
    def _payload(number, events, ending):
        return {
            "net_worth": {"account_number": number},
            "benchmark": {
                "available": True,
                "warnings": [],
                "as_of": "2027-01-01",
                "cash_flow_events": [
                    {"date": day, "amount": amount, "label": label, "kind": kind} for day, amount, label, kind in events
                ],
                "actual": {"terminal_value": ending, "xirr_pct": None},
                "benchmark": {"name": "SPY", "terminal_value": ending, "xirr_pct": None},
                "series": [{"as_of": "2027-01-01", "actual_value": ending, "benchmark_value": ending}],
            },
        }

    def test_a_transfer_seen_from_one_side_only_is_not_new_money(self):
        # Two flat $1,000 accounts; B moves $200 to A. B's export ended before
        # the transfer, so only A's row exists.
        opening = ("2026-01-01", 1000.0, "Opening balance", "OPENING_BALANCE")
        moved = ("2026-06-01", 200.0, "TRANSFERRED FROM VS B00-000001-1 (Cash)", bm.EXTERNAL_IN)
        combined = _combine_benchmark(
            {
                "a": self._payload("A00000001", [opening, moved], 1200.0),
                "b": self._payload("B00000001", [opening], 800.0),
            }
        )
        self.assertAlmostEqual(combined["actual"]["xirr_pct"], 0.0, places=2)

    def test_a_transfer_that_funds_a_new_account_keeps_both_sides(self):
        # A sends $500 to B the day B's own record starts: out of A, back in
        # as B's opening balance.
        opening = ("2026-01-01", 1000.0, "Opening balance", "OPENING_BALANCE")
        sent = ("2026-06-01", -500.0, "TRANSFERRED TO VS B00-000001-1 (Cash)", bm.EXTERNAL_OUT)
        funded = ("2026-06-01", 500.0, "Opening balance", "OPENING_BALANCE")
        combined = _combine_benchmark(
            {
                "a": self._payload("A00000001", [opening, sent], 500.0),
                "b": self._payload("B00000001", [funded], 500.0),
            }
        )
        self.assertAlmostEqual(combined["actual"]["xirr_pct"], 0.0, places=2)


class TestCombinedCapitalCarriesForward(unittest.TestCase):
    def test_an_account_keeps_its_capital_after_its_export_ends(self):
        def account(points):
            return {"capital_series": [{"date": day, "stock": amount} for day, amount in points]}

        series = _combine_capital_series(
            {
                "a": account([("2026-01-01", 100.0), ("2026-01-02", 100.0), ("2026-01-03", 100.0)]),
                "b": account([("2026-01-01", 40.0)]),
                "closed": account([("2026-01-01", 0.0)]),
            }
        )
        self.assertEqual([point["total"] for point in series], [140.0, 140.0, 140.0])


class TestDaysToExpiryCountFromToday(unittest.TestCase):
    def test_open_position_counts_from_today_not_the_last_trade(self):
        cycles, _ = build_cycles([tx("2026-01-05", STO, "ABC260116P50", 1, 2.0, 200.0)])
        row = _open_position_row(
            cycles[0],
            cycles[0].legs[0],
            date(2026, 1, 5),
            today=date(2026, 1, 12),
            name=None,
            last_close=None,
            prev_close=None,
            cost_basis=None,
            wheel_breakeven=None,
        )
        self.assertEqual(row["days_to_expiry"], 4)


if __name__ == "__main__":
    unittest.main()
