"""Ledger accounting rules the audit settled, each checked against figures
worked out by hand from the rows in the test (never by calling the code
under test a second way):

* a dividend REINVESTMENT buys shares and the dividend still counts as income;
* ADR depositary fees and foreign tax withheld on a stock reduce that stock's
  wheel dividends;
* the account's fees are the sum of every wheel's fees, stock fees included;
* account mark-to-market P&L is the exact sum of each wheel's cent figure;
* the three option books (wheel, spread, hedge) add up to the option totals;
* a dividend is split by Yahoo's ex-date and cash per share: the wheel gets
  the part paid on its own shares; without that history, a dividend paid
  within 45 days of a wheel selling its shares is that wheel's, whole.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_engine import tx  # noqa: E402
from tests.test_trade_log import _trade_log  # noqa: E402
from wheel.engine import build_cycles  # noqa: E402
from wheel.marketdata import DividendEvent, MarketDataError, get_dividend_history, parse_yahoo_dividends  # noqa: E402
from wheel.metrics import (  # noqa: E402
    DIVIDEND_PAYMENT_LAG_DAYS,
    SPLIT_BY_EX_DATE,
    WHOLE_BY_PAYMENT_DATE,
    dividend_allocations_by_cycle,
    OPTION_BOOK_NAMES,
    cycle_metrics,
    dividends_by_cycle,
    portfolio_metrics,
)
from wheel.parser import ASSIGNED, BTC, BTO, BUY_STOCK, OTHER, SELL_STOCK, STO, classify_action  # noqa: E402

THROUGH = date(2026, 3, 31)


class TestReinvestment(unittest.TestCase):
    ROWS = [
        tx("2026-01-05", BUY_STOCK, "QQQ", 100, 500.0, -50000.0),
        tx("2026-02-02", OTHER, "QQQ", 0, amount=72.0, action_raw="DIVIDEND RECEIVED INVESCO QQQ TR (QQQ) (Cash)"),
        tx(
            "2026-02-02",
            BUY_STOCK,
            "QQQ",
            0.144,
            500.0,
            -72.0,
            action_raw="REINVESTMENT INVESCO QQQ TR (QQQ) (Cash)",
        ),
    ]

    def test_parser_reads_a_reinvestment_as_a_purchase(self):
        self.assertEqual(classify_action("REINVESTMENT INVESCO QQQ TR UNIT SER 1 (QQQ) (Cash)"), BUY_STOCK)
        self.assertEqual(classify_action("DIVIDEND RECEIVED INVESCO QQQ TR (QQQ) (Cash)"), OTHER)

    def test_reinvested_shares_are_held_and_the_dividend_is_income(self):
        (wheel,) = _trade_log(self.ROWS, prices={"QQQ": 510.0})["wheels"]
        self.assertAlmostEqual(wheel["shares_held"], 100.144, places=4)
        self.assertAlmostEqual(wheel["dividends"], 72.0, places=2)
        # Shares bought with the dividend cost the dividend: 50,000 + 72.
        self.assertAlmostEqual(wheel["stock_unrealized_pl"], 100.144 * 510.0 - 50072.0, places=2)


class TestTickerCharges(unittest.TestCase):
    def _dividends(self, charge_label: str, charge: float) -> float:
        rows = [
            tx("2026-01-05", BUY_STOCK, "VEON", 100, 40.0, -4000.0),
            tx("2026-02-02", OTHER, "VEON", 0, amount=30.0, action_raw="DIVIDEND RECEIVED VEON LTD (VEON) (Cash)"),
            tx("2026-02-03", OTHER, "VEON", 0, amount=charge, action_raw=charge_label),
        ]
        (wheel,) = _trade_log(rows, prices={"VEON": 40.0})["wheels"]
        return wheel["dividends"]

    def test_adr_fee_reduces_wheel_dividends(self):
        self.assertAlmostEqual(self._dividends("FEE CHARGED VEON LTD ADR (VEON) (Cash)", -5.0), 25.0, places=2)

    def test_foreign_tax_reduces_wheel_dividends(self):
        self.assertAlmostEqual(self._dividends("FOREIGN TAX PAID VEON LTD (VEON) (Cash)", -4.5), 25.5, places=2)


# Two wheels, both with cents that round differently per wheel than in total,
# plus a stock sale fee, a spread and a hedge.
PORTFOLIO_ROWS = [
    # Wheel A: put assigned, shares sold with an SEC fee.
    tx("2026-01-05", STO, "-AAA260116P10", -1, 0.505, 49.835, commission=0.65, fees=0.015),
    tx("2026-01-16", ASSIGNED, "-AAA260116P10", 1, None, 0.0, as_of="2026-01-16"),
    tx("2026-01-16", BUY_STOCK, "AAA", 100, 10.0, -1000.0, as_of="2026-01-16"),
    tx("2026-02-02", SELL_STOCK, "AAA", -100, 10.5, 1049.975, fees=0.025),
    # Wheel B: short put still open, a put spread, and a long hedge put.
    tx("2026-02-27", STO, "-BBB260417P20", -1, 1.005, 99.835, commission=0.65, fees=0.015),
    tx("2026-03-02", STO, "-BBB260417P19", -1, 0.80, 79.34, commission=0.65, fees=0.01),
    tx("2026-03-02", BTO, "-BBB260417P17", 1, 0.30, -30.66, commission=0.65, fees=0.01),
    tx("2026-03-09", BTC, "-BBB260417P19", 1, 0.40, -40.66, commission=0.65, fees=0.01),
    tx("2026-03-09", BTO, "-BBB260515P15", 1, 0.20, -20.66, commission=0.65, fees=0.01),
]


class TestPortfolioIsTheSumOfWheels(unittest.TestCase):
    def setUp(self):
        self.cycles, _ = build_cycles(PORTFOLIO_ROWS)
        prices = {"AAA": 10.0, "BBB": 20.0}
        marks = {"BBB260417P20": 0.5, "BBB260417P17": 0.1, "BBB260515P15": 0.15}
        self.per_cycle = [
            cycle_metrics(c, THROUGH, current_price=prices[c.underlying], option_mark_prices=marks)
            for c in self.cycles
        ]
        self.portfolio = portfolio_metrics(
            self.cycles, THROUGH, current_prices=prices, option_mark_prices=marks
        )

    def test_fees_include_stock_fees_and_sum_exactly(self):
        every_row = sum(t.commission + t.fees for t in PORTFOLIO_ROWS)
        self.assertAlmostEqual(sum(m.fees for m in self.per_cycle), every_row, places=6)
        self.assertAlmostEqual(self.portfolio.fees, every_row, places=6)

    def test_mark_to_market_is_the_sum_of_each_wheels_cent_figure(self):
        wheel_cents = [
            round(m.option_realized_pl + m.option_open_pl, 2)
            + round(m.stock_realized_pl + m.dividends_received + (m.stock_unrealized_pl or 0.0), 2)
            for m in self.per_cycle
        ]
        self.assertEqual(self.portfolio.mark_to_market_pl, round(sum(wheel_cents), 2))

    def test_option_books_add_up(self):
        for metric in [*self.per_cycle, self.portfolio]:
            books = metric.option_books
            self.assertEqual(set(books), set(OPTION_BOOK_NAMES))
            self.assertAlmostEqual(
                sum(b["realized_pl"] for b in books.values()), metric.option_realized_pl, places=6
            )
            self.assertAlmostEqual(
                sum(b["premium_sold"] for b in books.values()), metric.premium_received, places=6
            )
            for book in books.values():
                # realized = sold + bought back + longs bought + longs sold - still open
                self.assertAlmostEqual(
                    book["realized_pl"],
                    book["premium_sold"]
                    + book["bought_back"]
                    + book["longs_bought"]
                    + book["longs_sold"]
                    - book["open_premium"],
                    places=6,
                )

    def test_books_never_mix(self):
        bbb = next(m for m in self.per_cycle if m.underlying == "BBB")
        # Spread: 79.34 - 30.66 opened, the short leg bought back for 40.66;
        # the long leg is still open, so its cost is not realized yet.
        self.assertAlmostEqual(bbb.option_books["spread"]["premium_sold"], 79.34, places=2)
        self.assertAlmostEqual(bbb.option_books["hedge"]["longs_bought"], -20.66, places=2)
        self.assertAlmostEqual(bbb.option_books["wheel"]["premium_sold"], 99.835, places=3)


def _dividend(day: str, amount: float, ticker: str = "NRO") -> object:
    return tx(day, OTHER, ticker, 0, amount=amount, action_raw=f"DIVIDEND RECEIVED ({ticker}) (Cash)")


class TestDividendPaidAfterTheWheelCloses(unittest.TestCase):
    """The ledger only has the payment date; the ex-date (which decides who
    is paid) comes earlier. A payment up to DIVIDEND_PAYMENT_LAG_DAYS after
    the wheel sold its shares is that wheel's."""

    HELD = [
        tx("2025-06-05", BUY_STOCK, "NRO", 300, 3.0, -900.0),
        tx("2025-10-17", SELL_STOCK, "NRO", -300, 3.2, 960.0),
    ]

    def _attributed(self, rows) -> dict[str, float]:
        cycles, _ = build_cycles(rows)
        return dividends_by_cycle(cycles, rows)

    def test_the_lag_is_45_days(self):
        self.assertEqual(DIVIDEND_PAYMENT_LAG_DAYS, 45)

    def test_paid_two_weeks_after_the_sale(self):
        # The real NRO case: shares sold Oct 17 2025, $187.20 paid Oct 31.
        self.assertEqual(self._attributed([*self.HELD, _dividend("2025-10-31", 187.20)]), {"NRO-2025-1": 187.20})

    def test_paid_on_the_45th_day(self):
        self.assertEqual(self._attributed([*self.HELD, _dividend("2025-12-01", 10.0)]), {"NRO-2025-1": 10.0})

    def test_paid_later_than_45_days_belongs_to_no_wheel(self):
        self.assertEqual(self._attributed([*self.HELD, _dividend("2025-12-02", 10.0)]), {})

    def test_a_wheel_that_never_held_shares_gets_none(self):
        rows = [
            tx("2025-10-01", STO, "-NRO251017P3", -1, 0.10, 9.34),
            tx("2025-10-17", "EXPIRED", "-NRO251017P3", 1, None, 0.0, as_of="2025-10-17"),
            _dividend("2025-10-31", 5.0),
        ]
        self.assertEqual(self._attributed(rows), {})

    def test_a_newer_wheel_that_started_first_takes_it(self):
        rows = [
            *self.HELD,
            tx("2025-10-24", BUY_STOCK, "NRO", 100, 3.1, -310.0),
            _dividend("2025-10-31", 187.20),
        ]
        cycles, _ = build_cycles(rows)
        newer = max(cycles, key=lambda cycle: cycle.start_date)
        self.assertEqual(dividends_by_cycle(cycles, rows), {newer.cycle_id: 187.20})

    def test_trade_log_lists_the_row_and_counts_it(self):
        rows = [*self.HELD, _dividend("2025-10-31", 187.20)]
        (wheel,) = _trade_log(rows, prices={"NRO": 3.0})["wheels"]
        self.assertAlmostEqual(wheel["dividends"], 187.20, places=2)
        dividend_rows = [r for r in wheel["transactions"] if r["type"] == "Dividend"]
        self.assertEqual([r["net_cash_flow"] for r in dividend_rows], [187.20])
        self.assertAlmostEqual(wheel["mark_to_market_pl"], 960.0 - 900.0 + 187.20, places=2)

    def test_adr_fee_is_listed_with_its_own_label(self):
        rows = [
            tx("2026-01-05", BUY_STOCK, "VEON", 100, 40.0, -4000.0),
            tx("2026-02-03", OTHER, "VEON", 0, amount=-5.0, action_raw="FEE CHARGED VEON LTD ADR (VEON) (Cash)"),
        ]
        (wheel,) = _trade_log(rows, prices={"VEON": 40.0})["wheels"]
        types = [r["type"] for r in wheel["transactions"]]
        self.assertIn("Dividend tax/fee", types)
        self.assertAlmostEqual(wheel["dividends"], -5.0, places=2)


IVV_EX_JUN_2025 = DividendEvent(ex_date=date(2025, 6, 16), per_share=1.867)


class TestDividendSplitByExDate(unittest.TestCase):
    """With Yahoo's history, a payment is split by the shares each holder had
    at the close before the ex-date: the wheel keeps its own shares' part."""

    def _split(self, rows, history):
        cycles, _ = build_cycles(rows)
        return cycles, dividend_allocations_by_cycle(cycles, rows, history)

    def test_wheel_that_sold_before_the_ex_date_gets_nothing(self):
        # The real IVV-2025-2 case: 50 shares called away Jun 4; the Jun 20
        # payment ($354.72 = 190 shares x $1.867, ex-date Jun 16) was for
        # shares held outside the wheel.
        rows = [
            tx("2025-06-02", BUY_STOCK, "IVV", 50, 590.0, -29500.0),
            tx("2025-06-04", SELL_STOCK, "IVV", -50, 595.0, 29750.0),
            _dividend("2025-06-20", 354.72, "IVV"),
        ]
        _, split = self._split(rows, {"IVV": [IVV_EX_JUN_2025]})
        self.assertEqual(split, {})

    def test_wheel_gets_only_its_own_shares_part(self):
        # Paid on 190 shares; the wheel held 50 of them on Jun 13.
        rows = [
            tx("2025-06-02", BUY_STOCK, "IVV", 50, 590.0, -29500.0),
            _dividend("2025-06-20", 354.72, "IVV"),
        ]
        cycles, split = self._split(rows, {"IVV": [IVV_EX_JUN_2025]})
        (allocation,) = split[cycles[0].cycle_id]
        self.assertEqual(allocation.method, SPLIT_BY_EX_DATE)
        self.assertAlmostEqual(allocation.paid_shares, 354.72 / 1.867, places=6)  # 190 shares
        self.assertAlmostEqual(allocation.amount, round(354.72 * 50 / (354.72 / 1.867), 2), places=2)
        self.assertAlmostEqual(allocation.amount, 93.35, places=2)  # 50 x $1.867

    def test_shares_bought_on_the_ex_date_do_not_count(self):
        rows = [
            tx("2025-06-16", BUY_STOCK, "IVV", 50, 590.0, -29500.0),
            _dividend("2025-06-20", 93.35, "IVV"),
        ]
        self.assertEqual(self._split(rows, {"IVV": [IVV_EX_JUN_2025]})[1], {})

    def test_yahoo_rounding_does_not_create_outside_shares(self):
        # Real NRO: 6,000 shares paid $187.20; Yahoo lists $0.031 (really
        # $0.0312), implying 6,038.7 shares. Within 3%: the wheel had them all.
        rows = [
            tx("2025-06-05", BUY_STOCK, "NRO", 6000, 3.0, -18000.0),
            _dividend("2025-10-31", 187.20),
        ]
        cycles, split = self._split(rows, {"NRO": [DividendEvent(date(2025, 10, 20), 0.031)]})
        (allocation,) = split[cycles[0].cycle_id]
        self.assertEqual(allocation.amount, 187.20)

    def test_same_day_tax_is_split_the_same_way(self):
        rows = [
            tx("2025-06-02", BUY_STOCK, "IVV", 50, 590.0, -29500.0),
            _dividend("2025-06-20", 354.72, "IVV"),
            tx("2025-06-20", OTHER, "IVV", 0, amount=-19.0, action_raw="FOREIGN TAX PAID ISHARES CORE S&P 500 (IVV) (Cash)"),
        ]
        cycles, split = self._split(rows, {"IVV": [IVV_EX_JUN_2025]})
        amounts = sorted(a.amount for a in split[cycles[0].cycle_id])
        fraction = 50 / (354.72 / 1.867)
        self.assertEqual(amounts, sorted([round(354.72 * fraction, 2), round(-19.0 * fraction, 2)]))

    def test_no_matching_ex_date_falls_back_to_payment_date(self):
        rows = [*TestDividendPaidAfterTheWheelCloses.HELD, _dividend("2025-10-31", 187.20)]
        cycles, split = self._split(rows, {"NRO": [DividendEvent(date(2025, 1, 2), 0.03)]})
        (allocation,) = split[cycles[0].cycle_id]
        self.assertEqual((allocation.method, allocation.amount), (WHOLE_BY_PAYMENT_DATE, 187.20))

    def test_pre_history_shares_count_until_they_are_sold(self):
        # The wheel's history starts Dec 30; it sold 100 shares it already
        # held (no buy row, so a PRE_HISTORY lot dated the sale). The Dec 27
        # ex-date dividend, paid Jan 3 while the wheel was open, was on them.
        rows = [
            tx("2024-12-30", STO, "-PBR250117C14", -1, 0.30, 29.34),
            _dividend("2025-01-03", 46.30, "PBR"),
            tx("2025-01-17", ASSIGNED, "-PBR250117C14", 1, None, 0.0, as_of="2025-01-17"),
            tx(
                "2025-01-17",
                SELL_STOCK,
                "PBR",
                -100,
                14.0,
                1400.0,
                as_of="2025-01-17",
                action_raw="YOU SOLD ASSIGNED CALLS AS OF 01-17-25 PETROLEO BRASILEIRO (PBR) (Cash)",
            ),
        ]
        cycles, split = self._split(rows, {"PBR": [DividendEvent(date(2024, 12, 27), 0.463)]})
        (allocation,) = split[cycles[0].cycle_id]
        self.assertEqual(allocation.method, SPLIT_BY_EX_DATE)
        self.assertEqual(allocation.wheel_shares, 100)
        self.assertEqual(allocation.amount, 46.30)

    def test_ex_date_more_than_45_days_back_is_not_used(self):
        # A gap in Yahoo's history (real PBR, Feb 27 2025 payment): the only
        # earlier ex-date is Dec 27, 62 days back. The payment goes whole.
        rows = [tx("2024-12-30", BUY_STOCK, "PBR", 100, 13.0, -1300.0), _dividend("2025-02-27", 30.0, "PBR")]
        cycles, split = self._split(rows, {"PBR": [DividendEvent(date(2024, 12, 27), 0.463)]})
        (allocation,) = split[cycles[0].cycle_id]
        self.assertEqual((allocation.method, allocation.amount), (WHOLE_BY_PAYMENT_DATE, 30.0))

    def test_a_wheel_outside_the_payment_window_never_receives_it(self):
        # Shares held long before a one-day wheel: the payment date is months
        # before the wheel, so it is no wheel's, whatever the ex-date says.
        rows = [
            _dividend("2025-03-20", 120.0, "ABR"),
            tx("2025-12-09", SELL_STOCK, "ABR", -400, 11.0, 4400.0),
        ]
        cycles, split = self._split(rows, {"ABR": [DividendEvent(date(2025, 3, 7), 0.30)]})
        self.assertEqual(split, {})

    def test_trade_log_row_shows_the_wheels_part_and_the_split(self):
        rows = [
            tx("2025-06-02", BUY_STOCK, "IVV", 50, 590.0, -29500.0),
            _dividend("2025-06-20", 354.72, "IVV"),
        ]
        (wheel,) = _trade_log(rows, prices={"IVV": 600.0}, dividend_history={"IVV": [IVV_EX_JUN_2025]})["wheels"]
        (row,) = [r for r in wheel["transactions"] if r["type"] == "Dividend"]
        self.assertEqual(row["net_cash_flow"], 93.35)
        self.assertEqual(row["dividend_split"]["paid"], 354.72)
        self.assertEqual(row["dividend_split"]["ex_date"], "2025-06-16")
        self.assertEqual(row["dividend_split"]["wheel_shares"], 50)
        self.assertAlmostEqual(wheel["dividends"], 93.35, places=2)


class TestYahooDividendHistory(unittest.TestCase):
    RESPONSE = json.dumps(
        {
            "chart": {
                "result": [
                    {
                        "meta": {},
                        "events": {
                            "dividends": {
                                "1750080600": {"amount": 1.867, "date": 1750080600},
                                "1742304600": {"amount": 1.765, "date": 1742304600},
                            }
                        },
                    }
                ]
            }
        }
    )

    def test_parses_ex_dates_and_amounts_in_order(self):
        self.assertEqual(
            parse_yahoo_dividends(self.RESPONSE),
            [DividendEvent(date(2025, 3, 18), 1.765), DividendEvent(date(2025, 6, 16), 1.867)],
        )

    def test_no_dividends_is_an_empty_list(self):
        self.assertEqual(parse_yahoo_dividends(json.dumps({"chart": {"result": [{"meta": {}}]}})), [])

    def test_error_payload_raises(self):
        with self.assertRaises(MarketDataError):
            parse_yahoo_dividends(json.dumps({"chart": {"result": None, "error": {"code": "Not Found"}}}))

    def test_cached_then_refetched_when_stale(self):
        calls = []

        def fetch(ticker):
            calls.append(ticker)
            return self.RESPONSE

        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "dividends.json")
            first, warnings = get_dividend_history(["ivv"], fetch=fetch, cache_path=path, today=date(2026, 12, 1))
            again, _ = get_dividend_history(["IVV"], fetch=fetch, cache_path=path, today=date(2026, 12, 7))
            get_dividend_history(["IVV"], fetch=fetch, cache_path=path, today=date(2026, 12, 8))
        self.assertEqual(warnings, [])
        self.assertEqual(first, again)
        self.assertEqual(len(first["IVV"]), 2)
        self.assertEqual(calls, ["IVV", "IVV"])  # day 7 is stale, day 6 is not

    def test_failed_fetch_leaves_the_ticker_out_with_a_warning(self):
        def fetch(ticker):
            raise MarketDataError("offline")

        with tempfile.TemporaryDirectory() as folder:
            history, warnings = get_dividend_history(
                ["IVV"], fetch=fetch, cache_path=os.path.join(folder, "d.json"), today=date(2026, 12, 1)
            )
        self.assertEqual(history, {})
        self.assertEqual(len(warnings), 1)


if __name__ == "__main__":
    unittest.main()
