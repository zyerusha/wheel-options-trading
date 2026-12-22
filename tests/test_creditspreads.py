"""Credit spreads: wheel/creditspreads.py and Dashboard.build_credit_spreads.
Pure, no network: chains are hand-built, and a strike's implied volatility is
solved here so the model delta lands where a test wants it (delta is always
derived by wheel.optionsmath, never supplied). Ledger positions come from real
Transactions run through the engine, the same path imported spreads take."""

from __future__ import annotations

import os
import sys
import unittest
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_engine import tx  # noqa: E402
from wheel import creditspreads as cs  # noqa: E402
from wheel.api import Dashboard, Filters  # noqa: E402
from wheel.engine import build_cycles  # noqa: E402
from wheel.marketdata import OptionChainSnapshot, OptionContractQuote, PricePoint  # noqa: E402
from wheel.optionsmath import CALL, PUT, black_scholes_greeks, probability_finish_above  # noqa: E402
from wheel.parser import ASSIGNED, BTC, BTO, EXPIRED, STC, STO  # noqa: E402

RATE = 0.045
FEE = 0.65
TODAY = date(2026, 10, 27)
NOW = datetime(2026, 10, 27, 15, 0, tzinfo=timezone.utc)
EXPIRY = TODAY + timedelta(days=35)
SPOT = 100.0
DEFAULTS = cs.SpreadSettings()


def iv_for_delta(spot: float, strike: float, days: int, target: float, right: str) -> float:
    """The implied volatility at which an out-of-the-money option's model delta is ``target``."""
    low, high = 0.01, 3.0
    for _ in range(100):
        mid = (low + high) / 2
        delta = abs(
            black_scholes_greeks(
                spot=spot, strike=strike, days_to_expiry=days, implied_volatility=mid, right=right, risk_free_rate=RATE
            ).delta
        )
        low, high = (mid, high) if delta < target else (low, mid)
    return (low + high) / 2


def chain(puts=(), calls=(), *, spot=SPOT, expiry=EXPIRY, as_of=NOW) -> cs.ChainQuotes:
    return cs.ChainQuotes("ABC", expiry, spot, cs.QuoteTiming(as_of, as_of), tuple(puts), tuple(calls))


def uptrend(ticker="ABC") -> cs.MarketContext:
    return cs.market_context(ticker, [80 + i * 0.2 for i in range(60)])


def downtrend(ticker="ABC") -> cs.MarketContext:
    return cs.market_context(ticker, [120 - i * 0.2 for i in range(60)])


def qualifying_put_chain(short_bid=1.70, short_ask=1.80, long_bid=0.10, long_ask=0.15, delta=0.165):
    """Short 90 put at the requested delta, long 85 put: executable credit
    1.70 - 0.15 = 1.55, 31% of the $5 width."""
    days = (EXPIRY - TODAY).days
    return chain(
        puts=(
            cs.LegQuote(90.0, short_bid, short_ask, iv_for_delta(SPOT, 90.0, days, delta, PUT), 500),
            cs.LegQuote(85.0, long_bid, long_ask, 0.45, 500),
        )
    )


def evaluate(c=None, *, strategy=cs.BULL_PUT, short=90.0, long=85.0, settings=DEFAULTS, context=None, equity=100_000.0):
    return cs.evaluate_spread(
        ticker="ABC",
        strategy=strategy,
        chain=c or qualifying_put_chain(),
        short_strike=short,
        long_strike=long,
        today=TODAY,
        settings=settings,
        context=context or uptrend(),
        account_equity=equity,
        risk_free_rate=RATE,
        fee_per_contract=FEE,
    )


# ---------------------------------------------------------------- ledger fixtures
#
# Every leg pays a $0.65 commission; the Amount is net of it, as the broker reports.


def opened_put_spread(day="2026-09-01", ticker="SPY", exp="261016", short=500, long=495, n=1, short_px=1.50, long_px=0.50):
    return [
        tx(day, STO, f"-{ticker}{exp}P{short}", -n, short_px, short_px * 100 * n - FEE * n, commission=FEE * n),
        tx(day, BTO, f"-{ticker}{exp}P{long}", n, long_px, -long_px * 100 * n - FEE * n, commission=FEE * n),
    ]


def closed_legs(day, ticker, exp, right, short, long, short_px, long_px, n=1):
    return [
        tx(day, BTC, f"-{ticker}{exp}{right}{short}", n, short_px, -short_px * 100 * n - FEE * n, commission=FEE * n),
        tx(day, STC, f"-{ticker}{exp}{right}{long}", -n, long_px, long_px * 100 * n - FEE * n, commission=FEE * n),
    ]


def positions_from(transactions, **kwargs):
    cycles, _ = build_cycles(transactions)
    legs = {leg.leg_id: leg for cycle in cycles for leg in cycle.legs}
    spreads = [spread for cycle in cycles for spread in cycle.spreads]
    return cs.credit_spread_positions(spreads, legs, **kwargs)


# A: bull put 500/495, credit 1.00, closed for 0.30 on 9/15 (target 0.50).
WIN = opened_put_spread() + closed_legs("2026-09-15", "SPY", "261016", "P", 500, 495, 0.40, 0.10)
# B: bear call 600/605, credit 1.00, closed for 2.20 on 9/20 (loss trigger 2.00).
LOSS = [
    tx("2026-09-01", STO, "-SPY261016C600", -1, 1.20, 120 - FEE, commission=FEE),
    tx("2026-09-01", BTO, "-SPY261016C605", 1, 0.20, -20 - FEE, commission=FEE),
] + closed_legs("2026-09-20", "SPY", "261016", "C", 600, 605, 3.00, 0.80)
# C: bull put on QQQ, credit 1.00, both legs expired worthless on 10/16.
EXPIRES = opened_put_spread("2026-09-02", "QQQ", "261016", 400, 395) + [
    tx("2026-10-19", EXPIRED, "-QQQ261016P400", 1, None, 0.0, as_of="2026-10-16"),
    tx("2026-10-19", EXPIRED, "-QQQ261016P395", 1, None, 0.0, as_of="2026-10-16"),
]


def by_ticker_strategy(positions):
    return {(p.ticker, p.strategy): p for p in positions}


# ---------------------------------------------------------------- tests


class TestSpreadMath(unittest.TestCase):
    def test_bull_put_profit_loss_breakeven(self):
        self.assertAlmostEqual(cs.max_profit_per_contract(1.50), 150.0)
        self.assertAlmostEqual(cs.max_loss_per_contract(5.0, 1.50), 350.0)
        self.assertAlmostEqual(cs.breakeven(cs.BULL_PUT, 500.0, 1.50), 498.50)

    def test_bear_call_breakeven_is_above_the_short_strike(self):
        self.assertAlmostEqual(cs.breakeven(cs.BEAR_CALL, 600.0, 1.25), 601.25)

    def test_other_widths_and_credits(self):
        for width, credit in ((1.0, 0.30), (2.5, 0.80), (10.0, 3.10)):
            with self.subTest(width=width, credit=credit):
                self.assertAlmostEqual(cs.max_loss_per_contract(width, credit) + cs.max_profit_per_contract(credit), width * 100)

    def test_targets_follow_the_spec_examples(self):
        # $1.50 credit, 50% target -> close at $0.75 for $75; 2x loss trigger at $3.00, about $150 lost.
        self.assertAlmostEqual(cs.target_closing_debit(1.50, 50), 0.75)
        self.assertAlmostEqual(cs.loss_trigger_debit(1.50, 2.0), 3.00)
        self.assertAlmostEqual((1.50 - cs.target_closing_debit(1.50, 50)) * 100, 75.0)
        self.assertAlmostEqual((cs.loss_trigger_debit(1.50, 2.0) - 1.50) * 100, 150.0)

    def test_executable_prices_cross_the_spread_and_mid_is_separate(self):
        short, long = cs.LegQuote(90, 1.70, 1.80, 0.3), cs.LegQuote(85, 0.10, 0.15, 0.3)
        self.assertAlmostEqual(cs.executable_open_credit(short, long), 1.55)
        self.assertAlmostEqual(cs.mid_credit(short, long), 1.625)
        self.assertAlmostEqual(cs.executable_close_debit(short, long), 1.70)

    def test_missing_or_crossed_quote_is_none_never_zero(self):
        good = cs.LegQuote(85, 0.10, 0.15, 0.3)
        for bad in (cs.LegQuote(90, None, 1.8, 0.3), cs.LegQuote(90, 1.9, 1.8, 0.3), cs.LegQuote(90, 0.0, 0.0, 0.3)):
            with self.subTest(bad=bad):
                self.assertIsNone(cs.executable_open_credit(bad, good))
                self.assertIsNone(cs.executable_close_debit(bad, good))
        self.assertIsNone(cs.executable_close_debit(None, good))

    def test_sizing_floors_and_needs_an_account_value(self):
        self.assertEqual(cs.suggested_contracts(100_000, 1.0, 346.30), 2)  # $1,000 / $346.30
        self.assertEqual(cs.suggested_contracts(100_000, 1.0, 1_000.0), 1)  # exactly fits
        self.assertEqual(cs.suggested_contracts(10_000, 1.0, 346.30), 0)
        self.assertIsNone(cs.suggested_contracts(None, 1.0, 346.30))

    def test_probability_of_profit_uses_breakeven(self):
        pop = cs.probability_of_profit(strategy=cs.BULL_PUT, spot=100, breakeven_price=88.45, days=35, iv=0.3, risk_free_rate=RATE)
        expected = probability_finish_above(spot=100, level=88.45, days_to_expiry=35, implied_volatility=0.3, risk_free_rate=RATE)
        self.assertAlmostEqual(pop, expected)
        call_pop = cs.probability_of_profit(strategy=cs.BEAR_CALL, spot=100, breakeven_price=111.5, days=35, iv=0.3, risk_free_rate=RATE)
        self.assertAlmostEqual(
            call_pop,
            1 - probability_finish_above(spot=100, level=111.5, days_to_expiry=35, implied_volatility=0.3, risk_free_rate=RATE),
        )
        self.assertIsNone(cs.probability_of_profit(strategy=cs.BULL_PUT, spot=100, breakeven_price=88, days=35, iv=None, risk_free_rate=RATE))


class TestSettings(unittest.TestCase):
    def test_defaults_match_the_spec(self):
        s, warnings = cs.SpreadSettings.from_query({})
        self.assertEqual(warnings, [])
        self.assertEqual(s.underlyings, ("SPY", "QQQ"))
        self.assertEqual((s.entry_dte_min, s.entry_dte_max), (30, 45))
        self.assertEqual((s.short_delta_min, s.short_delta_max), (0.15, 0.18))
        self.assertEqual(s.min_credit_pct_of_width, 30.0)
        self.assertEqual(s.profit_target_pct, 50.0)
        self.assertEqual(s.loss_multiple, 2.0)
        self.assertEqual(s.time_exit_dte, 21)
        self.assertEqual(s.max_risk_pct_of_equity, 1.0)

    def test_values_parse_and_round_trip(self):
        s, warnings = cs.SpreadSettings.from_query(
            {"underlyings": ["iwm, spy"], "delta_min": ["20"], "delta_max": ["25"], "widths": ["10,2.5"],
             "require_trend": ["off"], "min_iv_pct": ["15"], "max_open": ["3"]}
        )
        self.assertEqual(warnings, [])
        self.assertEqual(s.underlyings, ("IWM", "SPY"))
        self.assertEqual((s.short_delta_min, s.short_delta_max), (0.20, 0.25))
        self.assertEqual(s.widths, (2.5, 10.0))
        self.assertFalse(s.require_trend)
        self.assertEqual(s.min_short_iv_pct, 15.0)
        again, _ = cs.SpreadSettings.from_query({k: [",".join(map(str, v)) if isinstance(v, list) else str(v)] for k, v in s.as_dict().items() if v is not None})
        self.assertEqual(again, s)

    def test_invalid_values_keep_the_default_and_warn(self):
        s, warnings = cs.SpreadSettings.from_query(
            {"delta_min": ["abc"], "dte_min": ["50"], "dte_max": ["40"], "widths": ["-5"], "loss_multiple": ["1"]}
        )
        self.assertEqual(s.short_delta_min, 0.15)
        self.assertEqual((s.entry_dte_min, s.entry_dte_max), (30, 45))
        self.assertEqual(s.widths, (5.0,))
        self.assertEqual(s.loss_multiple, 2.0)
        self.assertEqual(len(warnings), 4)

    def test_invalid_min_iv_says_no_filter_not_nan(self):
        s, warnings = cs.SpreadSettings.from_query({"min_iv_pct": ["abc"], "loss_multiple": ["1"]})
        self.assertIsNone(s.min_short_iv_pct)
        self.assertIn("min_iv_pct must be a number from 0 to 500; no volatility filter used.", warnings)
        self.assertIn("loss_multiple must be a number from 1.01 to 10; using 2.", warnings)
        self.assertFalse(any("nan" in w for w in warnings))

    def test_time_exit_must_be_below_entry_dte(self):
        s, warnings = cs.SpreadSettings.from_query({"dte_min": ["20"], "dte_max": ["30"], "time_exit_dte": ["21"]})
        self.assertEqual(s.time_exit_dte, 19)
        self.assertTrue(any("time_exit_dte" in w for w in warnings))


class TestEntryEvaluation(unittest.TestCase):
    def test_a_spread_that_passes_every_rule_qualifies(self):
        c = evaluate()
        self.assertEqual(c.status, cs.QUALIFIES, [k for k in c.checks if not k.passed])
        self.assertAlmostEqual(c.credit, 1.55)
        self.assertAlmostEqual(c.max_profit, 155.0)
        self.assertAlmostEqual(c.max_loss, 345.0)
        self.assertAlmostEqual(c.breakeven, 88.45)
        self.assertAlmostEqual(c.credit_pct_of_width, 31.0)
        self.assertAlmostEqual(c.return_on_risk_pct, 1.55 / 3.45 * 100)
        self.assertAlmostEqual(c.short_delta, 0.165, places=4)
        self.assertAlmostEqual(c.risk_per_contract, 346.30)
        self.assertEqual(c.contracts, 2)
        self.assertAlmostEqual(c.min_credit, 1.50)

    def test_low_credit_fails_with_the_reason(self):
        c = evaluate(qualifying_put_chain(long_ask=0.25, long_bid=0.20))  # 1.45 = 29%
        self.assertEqual(c.status, cs.FAILS)
        failed = [k for k in c.checks if k.passed is False]
        self.assertEqual([k.key for k in failed], ["credit"])
        self.assertIn("29.0%", failed[0].detail)

    def test_delta_outside_range_fails(self):
        c = evaluate(qualifying_put_chain(delta=0.25))
        self.assertIn("delta", [k.key for k in c.checks if k.passed is False])

    def test_against_the_trend_fails_only_when_required(self):
        self.assertIn("trend", [k.key for k in evaluate(context=downtrend()).checks if k.passed is False])
        relaxed = cs.SpreadSettings(require_trend=False)
        c = evaluate(context=downtrend(), settings=relaxed)
        self.assertEqual(c.status, cs.QUALIFIES)
        self.assertTrue(any("against the 50-day trend" in r for r in cs.candidate_risks(c, NOW)))

    def test_missing_data_is_unverified_not_a_pass(self):
        days = (EXPIRY - TODAY).days
        no_iv = chain(puts=(cs.LegQuote(90.0, 1.70, 1.80, None), cs.LegQuote(85.0, 0.10, 0.15, None)))
        self.assertEqual(evaluate(no_iv).status, cs.UNVERIFIED)
        no_long = chain(puts=(cs.LegQuote(90.0, 1.70, 1.80, iv_for_delta(SPOT, 90, days, 0.165, PUT)),))
        c = evaluate(no_long)
        self.assertEqual(c.status, cs.UNVERIFIED)
        self.assertIsNone(c.credit)
        self.assertIsNone(c.max_loss)
        self.assertIn("85 is not listed", c.checks[0].detail)
        self.assertEqual(evaluate(context=cs.market_context("ABC", [100.0] * 10)).status, cs.UNVERIFIED)

    def test_no_account_value_means_no_size_but_no_fail(self):
        c = evaluate(equity=None)
        self.assertIsNone(c.contracts)
        self.assertNotIn("size", [k.key for k in c.checks])
        self.assertEqual(c.status, cs.QUALIFIES)

    def test_a_small_account_cannot_fit_one_spread(self):
        c = evaluate(equity=20_000.0)  # 1% = $200 < $346.30
        self.assertEqual(c.contracts, 0)
        self.assertIn("size", [k.key for k in c.checks if k.passed is False])

    def test_minimum_iv_filter(self):
        self.assertIn("iv", [k.key for k in evaluate(settings=cs.SpreadSettings(min_short_iv_pct=500)).checks if k.passed is False])

    def test_wrong_strike_order_is_rejected(self):
        with self.assertRaises(ValueError):
            evaluate(short=85.0, long=90.0)
        with self.assertRaises(ValueError):
            evaluate(strategy=cs.BEAR_CALL, short=110.0, long=105.0)

    def test_bear_call(self):
        days = (EXPIRY - TODAY).days
        calls = chain(calls=(
            cs.LegQuote(110.0, 1.70, 1.80, iv_for_delta(SPOT, 110, days, 0.16, CALL)),
            cs.LegQuote(115.0, 0.10, 0.15, 0.4),
        ))
        c = evaluate(calls, strategy=cs.BEAR_CALL, short=110.0, long=115.0, context=downtrend())
        self.assertEqual(c.status, cs.QUALIFIES)
        self.assertAlmostEqual(c.breakeven, 111.55)

    def test_stale_quotes_are_labeled(self):
        timing = cs.QuoteTiming(NOW - timedelta(hours=18), NOW)
        self.assertEqual(timing.status(NOW)[0], "STALE")
        self.assertIn("Stale", timing.payload(NOW)["label"])
        self.assertEqual(cs.QuoteTiming(None, NOW).status(NOW)[0], "UNKNOWN")
        c = evaluate(chain(qualifying_put_chain().puts, as_of=NOW - timedelta(hours=18)))
        self.assertTrue(any("not current" in r for r in cs.candidate_risks(c, NOW)))

    def test_freshness_is_judged_on_the_option_prices_not_the_live_stock_price(self):
        """A live stock price must not make delayed option prices look current."""
        stale_options = cs.QuoteTiming(NOW - timedelta(minutes=25), NOW, underlying_as_of=NOW)
        self.assertEqual(stale_options.status(NOW), ("STALE", 25.0))

    def test_label_warns_when_the_stock_price_is_newer_than_the_option_prices(self):
        timing = cs.QuoteTiming(NOW - timedelta(minutes=15), NOW, underlying_as_of=NOW)
        payload = timing.payload(NOW)
        self.assertEqual(payload["status"], "FRESH")
        self.assertEqual(payload["age_minutes"], 15.0)
        self.assertEqual(payload["price_lead_minutes"], 15.0)
        self.assertIn("Option prices about 15 min old", payload["label"])
        self.assertIn("stock price is 15 min newer", payload["label"])

    def test_no_lag_note_when_the_clocks_agree(self):
        payload = cs.QuoteTiming(NOW, NOW, underlying_as_of=NOW).payload(NOW)
        self.assertIsNone(payload["price_lead_minutes"])
        self.assertNotIn("newer", payload["label"])
        self.assertNotIn("newer", cs.QuoteTiming(NOW, NOW).payload(NOW)["label"])

    def test_chain_quotes_take_the_option_time_and_keep_the_stock_time(self):
        from wheel.marketdata import OptionChainSnapshot, OptionContractQuote

        traded = NOW - timedelta(minutes=15)
        contract = OptionContractQuote("ABC P90", 90.0, "P", 1.0, 1.1, 1.05, traded, 0.3, False, 10, 4)
        quiet = OptionContractQuote("ABC P85", 85.0, "P", 0.1, 0.2, None, None, 0.3, False, 10, None)
        snapshot = OptionChainSnapshot("ABC", date(2026, 11, 20), 100.0, NOW, (contract, quiet))
        timing = cs.chain_quotes_from_snapshot(snapshot, NOW).timing
        self.assertEqual((timing.as_of, timing.underlying_as_of, timing.fetched_at), (traded, NOW, NOW))


class TestScanAndRecommend(unittest.TestCase):
    def scan(self, c, settings=DEFAULTS):
        return cs.scan_chain(chain=c, today=TODAY, settings=settings, context=uptrend(), account_equity=100_000.0,
                             risk_free_rate=RATE, fee_per_contract=FEE)

    def test_only_shorts_inside_the_delta_range_are_candidates(self):
        days = (EXPIRY - TODAY).days
        c = chain(puts=(
            cs.LegQuote(95.0, 3.0, 3.1, iv_for_delta(SPOT, 95, days, 0.30, PUT)),
            cs.LegQuote(90.0, 1.70, 1.80, iv_for_delta(SPOT, 90, days, 0.165, PUT)),
            cs.LegQuote(85.0, 0.10, 0.15, iv_for_delta(SPOT, 85, days, 0.05, PUT)),
        ))
        found, notes = self.scan(c)
        self.assertEqual([(x.short_strike, x.long_strike) for x in found], [(90.0, 85.0)])
        self.assertTrue(any("Bear call" in n and "no short strike" in n for n in notes))

    def test_unlisted_long_strike_is_noted(self):
        found, notes = self.scan(qualifying_put_chain(), cs.SpreadSettings(widths=(3.0,)))
        self.assertEqual(found, [])
        self.assertTrue(any("not listed" in n for n in notes))

    def test_recommendation_picks_the_best_credit_and_never_forces_one(self):
        good = evaluate()
        better = evaluate(qualifying_put_chain(short_bid=1.80, short_ask=1.85))
        failing = evaluate(qualifying_put_chain(long_ask=0.25, long_bid=0.20))
        rec = cs.recommend("ABC", [good, failing, better], open_spread_count=0, settings=DEFAULTS, now=NOW)
        self.assertEqual(rec.status, "RECOMMENDED")
        self.assertIs(rec.pick, better)
        none = cs.recommend("ABC", [failing], open_spread_count=0, settings=DEFAULTS, now=NOW)
        self.assertEqual(none.status, "NO QUALIFYING SPREADS")
        self.assertIsNone(none.pick)
        self.assertIn("Credit / width", none.reasons[0])
        empty = cs.recommend("ABC", [], open_spread_count=0, settings=DEFAULTS, now=NOW, unavailable_reason="No chain.")
        self.assertEqual(empty.reasons, ("No chain.",))

    def test_position_limit_is_stated(self):
        rec = cs.recommend("ABC", [evaluate()], open_spread_count=5, settings=DEFAULTS, now=NOW)
        self.assertEqual(rec.status, "AT POSITION LIMIT")
        self.assertIn("limit is 5", rec.reasons[0])

    def test_scan_expirations_stays_in_the_window(self):
        listed = [TODAY + timedelta(days=d) for d in (7, 29, 30, 33, 37, 38, 40, 45, 46)]
        picked = cs.scan_expirations(listed, TODAY, DEFAULTS)
        self.assertEqual(len(picked), cs.MAX_SCAN_EXPIRATIONS)
        self.assertTrue(all(30 <= (d - TODAY).days <= 45 for d in picked))
        self.assertEqual([(d - TODAY).days for d in picked], [33, 37, 38, 40])


class TestLedgerPositions(unittest.TestCase):
    def test_imported_credit_spreads_with_fees_separate(self):
        positions = by_ticker_strategy(positions_from(WIN + LOSS + EXPIRES))
        win = positions[("SPY", cs.BULL_PUT)]
        self.assertAlmostEqual(win.credit, 1.00)
        self.assertAlmostEqual(win.open_fees, 1.30)
        self.assertAlmostEqual(win.max_profit, 100.0)
        self.assertAlmostEqual(win.max_loss, 400.0)
        self.assertTrue(win.is_closed)
        self.assertAlmostEqual(win.closing_debit, 0.30)
        self.assertAlmostEqual(win.realized_net, 67.40)  # (1.00 - 0.30) x 100 - 4 x $0.65
        self.assertAlmostEqual(win.realized_fees, 2.60)
        self.assertEqual(cs.classify_exit(win, DEFAULTS), cs.EXIT_PROFIT_TARGET)

        loss = positions[("SPY", cs.BEAR_CALL)]
        self.assertAlmostEqual(loss.closing_debit, 2.20)
        self.assertAlmostEqual(loss.realized_net, -122.60)
        self.assertEqual(cs.classify_exit(loss, DEFAULTS), cs.EXIT_LOSS_THRESHOLD)

        expired = positions[("QQQ", cs.BULL_PUT)]
        self.assertAlmostEqual(expired.realized_net, 98.70)
        self.assertEqual(cs.classify_exit(expired, DEFAULTS), cs.EXIT_EXPIRED)

    def test_debit_pairs_are_not_credit_spreads(self):
        hedge = [
            tx("2026-09-01", STO, "-SPY261016P495", -1, 0.50, 50 - FEE, commission=FEE),
            tx("2026-09-01", BTO, "-SPY261016P500", 1, 1.50, -150 - FEE, commission=FEE),
        ]
        self.assertEqual(positions_from(hedge), [])

    def test_partial_close(self):
        txs = opened_put_spread(n=2) + closed_legs("2026-09-15", "SPY", "261016", "P", 500, 495, 0.40, 0.10, n=1)
        (p,) = positions_from(txs)
        self.assertEqual(p.contracts, 2)
        self.assertEqual(p.contracts_open, 1)
        self.assertFalse(p.is_closed)
        self.assertFalse(p.is_broken)
        self.assertAlmostEqual(p.realized_net, 67.40)  # one contract's round trip
        self.assertIsNone(cs.classify_exit(p, DEFAULTS))

    def test_one_leg_closed_is_broken(self):
        txs = opened_put_spread() + [tx("2026-09-15", BTC, "-SPY261016P500", 1, 0.40, -40 - FEE, commission=FEE)]
        (p,) = positions_from(txs)
        self.assertTrue(p.is_broken)
        g = cs.manage_spread(p, today=date(2026, 9, 16), chain=None, settings=DEFAULTS, risk_free_rate=RATE, now=NOW)
        self.assertEqual(g.action_label, "REVIEW: ONE LEG OPEN")

    def test_time_exit_and_other_closes(self):
        opened = opened_put_spread("2026-10-01", "SPY", "261120")
        late = positions_from(opened + closed_legs("2026-11-10", "SPY", "261120", "P", 500, 495, 0.85, 0.05))[0]
        early = positions_from(opened + closed_legs("2026-10-05", "SPY", "261120", "P", 500, 495, 0.85, 0.05))[0]
        self.assertAlmostEqual(late.closing_debit, 0.80)
        self.assertEqual(cs.classify_exit(late, DEFAULTS), cs.EXIT_TIME)
        self.assertEqual(cs.classify_exit(early, DEFAULTS), cs.EXIT_OTHER)

    def test_real_qqq_bull_put_net_collected_and_breakeven(self):
        """The IRA's 2026-10-30 trade, fills as the broker reported them:
        sold 3 QQQ Nov 30 660 puts @ 8.38 (Amount $2,511.95, fees $2.05),
        bought 3 655 puts @ 7.48 (Amount -$2,245.99, fees $1.99)."""
        (p,) = positions_from([
            tx("2026-10-30", STO, "-QQQ261130P660", -3, 8.38, 2511.95, commission=1.95, fees=0.10),
            tx("2026-10-30", BTO, "-QQQ261130P655", 3, 7.48, -2245.99, commission=1.95, fees=0.04),
        ])
        self.assertEqual(p.strategy, cs.BULL_PUT)
        self.assertEqual(p.contracts, 3)
        self.assertAlmostEqual(p.credit, 0.90)  # 8.38 - 7.48
        self.assertAlmostEqual(p.premium_collected, 270.0)
        self.assertAlmostEqual(p.net_premium_collected, 265.96)  # 2,511.95 - 2,245.99
        self.assertAlmostEqual(p.open_fees, 4.04)
        self.assertAlmostEqual(p.max_loss, 1230.0)  # (5 - 0.90) x 100 x 3
        payload = cs.position_payload(p, DEFAULTS)
        self.assertEqual(payload["breakeven"], 659.10)
        self.assertEqual(payload["net_premium_collected"], 265.96)
        self.assertEqual([t["price"] for t in payload["trades"]], [8.38, 7.48])
        self.assertIn("= $659.10", payload["breakeven_tip"])
        self.assertIn("= $265.96", payload["net_collected_tip"])

    def test_closing_fills_are_listed_with_their_price(self):
        (p,) = positions_from(WIN)
        trades = cs.position_payload(p, DEFAULTS)["trades"]
        self.assertEqual([t["action"] for t in trades], ["Sold to open", "Bought to open", "Bought to close", "Sold to close"])
        self.assertEqual([t["price"] for t in trades], [1.50, 0.50, 0.40, 0.10])

    def test_combined_ids_are_account_scoped(self):
        (a,) = positions_from(opened_put_spread(), account_id="ira", account_label="IRA")
        self.assertTrue(a.spread_id.startswith("ira:"))
        self.assertEqual(a.account_label, "IRA")


class TestManagement(unittest.TestCase):
    """Open bull put 500/495 at a $1.00 credit, expiring 2026-10-16."""

    def setUp(self):
        (self.position,) = positions_from(opened_put_spread())
        self.expiry = date(2026, 10, 16)

    def manage(self, short_ask, long_bid, *, days_left=30, spot=520.0, iv=0.20, as_of=NOW, settings=DEFAULTS):
        today = self.expiry - timedelta(days=days_left)
        c = cs.ChainQuotes(
            "SPY", self.expiry, spot, cs.QuoteTiming(as_of, as_of),
            (cs.LegQuote(500.0, max(short_ask - 0.05, 0.0), short_ask, iv), cs.LegQuote(495.0, long_bid, long_bid + 0.05, iv)),
            (),
        )
        return cs.manage_spread(self.position, today=today, chain=c, settings=settings, risk_free_rate=RATE, now=NOW)

    def test_profit_target(self):
        g = self.manage(0.45, 0.05)
        self.assertEqual(g.action_label, "CLOSE: PROFIT TARGET REACHED")
        self.assertAlmostEqual(g.closing_debit, 0.40)
        self.assertAlmostEqual(g.target_debit, 0.50)
        self.assertAlmostEqual(g.unrealized_pl, 60.0)
        self.assertAlmostEqual(g.pct_of_max_profit, 60.0)

    def test_profit_target_beats_time_exit(self):
        self.assertEqual(self.manage(0.45, 0.05, days_left=10).action_label, "CLOSE: PROFIT TARGET REACHED")

    def test_loss_threshold_is_a_prompt_with_the_numbers(self):
        g = self.manage(2.60, 0.50)
        self.assertEqual(g.action_label, "LOSS THRESHOLD REACHED: REVIEW TO CLOSE")
        self.assertAlmostEqual(g.loss_trigger, 2.00)
        self.assertIn("$110.00", g.reason)  # (2.10 - 1.00) x 100
        self.assertIn("$290.00 more", g.reason)  # (5 - 2.10) x 100

    def test_time_exit_losing_shows_loss_and_remaining_risk(self):
        g = self.manage(1.45, 0.05, days_left=15)
        self.assertEqual(g.action_label, "CLOSE: TIME EXIT (15 DTE)")
        self.assertIn("Losing about $40.00", g.reason)
        self.assertIn("$360.00 more at risk", g.reason)

    def test_time_exit_winning(self):
        g = self.manage(0.75, 0.05, days_left=21)
        self.assertEqual(g.action_label, "CLOSE: TIME EXIT (21 DTE)")
        self.assertIn("keeps about $30.00", g.reason)
        self.assertEqual(g.time_exit_date, date(2026, 9, 25))

    def test_time_exit_label_shows_the_spreads_own_dte_on_expiration_day(self):
        """SPY 745/740 opened at 1 DTE: on expiration day the label read
        "21 DTE" (the rule's threshold) for a 0-DTE trade."""
        g = self.manage(0.75, 0.05, days_left=0)
        self.assertEqual(g.action_label, "CLOSE: TIME EXIT (0 DTE)")
        self.assertIn("21-DTE exit", g.reason)

    def test_breached_short_strike_is_reviewed_not_closed(self):
        g = self.manage(1.55, 0.05, spot=498.0)
        self.assertEqual(g.action_label, "REVIEW: SHORT STRIKE UNDER PRESSURE")
        self.assertLess(g.distance_to_short_pct, 0)
        self.assertTrue(any("crossed the short strike" in f for f in g.flags))

    def test_hold_names_the_targets(self):
        g = self.manage(1.05, 0.05, spot=540.0)
        self.assertEqual(g.action, cs.ACTION_HOLD)
        self.assertIn("$0.50", g.reason)
        self.assertGreater(g.distance_to_short_pct, 0)

    def test_no_quote_is_unverified_and_time_exit_still_applies(self):
        g = cs.manage_spread(self.position, today=self.expiry - timedelta(days=30), chain=None, settings=DEFAULTS,
                             risk_free_rate=RATE, now=NOW, chain_unavailable_reason="Option prices couldn't be loaded.")
        self.assertEqual(g.action, cs.ACTION_UNVERIFIED)
        self.assertIsNone(g.unrealized_pl)
        late = cs.manage_spread(self.position, today=self.expiry - timedelta(days=5), chain=None, settings=DEFAULTS,
                                risk_free_rate=RATE, now=NOW)
        self.assertEqual(late.action_label, "CLOSE: TIME EXIT (5 DTE)")
        self.assertIn("P/L is unknown", late.reason)

    def test_past_expiration_in_the_ledger(self):
        g = cs.manage_spread(self.position, today=self.expiry + timedelta(days=2), chain=None, settings=DEFAULTS,
                             risk_free_rate=RATE, now=NOW)
        self.assertEqual(g.action_label, "CHECK BROKER: PAST EXPIRATION")

    def test_stale_and_unreliable_quotes_are_flagged(self):
        g = self.manage(6.00, 0.50, as_of=NOW - timedelta(days=1))
        self.assertTrue(any("not current" in f for f in g.flags))
        self.assertTrue(any("above the spread width" in f for f in g.flags))


class TestPerformance(unittest.TestCase):
    def setUp(self):
        self.positions = positions_from(WIN + LOSS + EXPIRES)

    def test_metrics(self):
        perf = cs.performance(self.positions, {}, DEFAULTS)
        self.assertEqual(perf["closed_count"], 3)
        self.assertAlmostEqual(perf["premium_collected_opened_in_range"], 300.0)
        self.assertAlmostEqual(perf["realized_net"], 43.50)  # 67.40 - 122.60 + 98.70
        self.assertAlmostEqual(perf["realized_fees"], 6.50)
        self.assertAlmostEqual(perf["realized_gross"], 50.0)
        self.assertEqual(perf["win_rate_pct"], 66.7)
        self.assertAlmostEqual(perf["avg_net_per_closed"], 14.50)
        self.assertAlmostEqual(perf["avg_win"], 83.05)
        self.assertAlmostEqual(perf["avg_loss"], -122.60)
        self.assertAlmostEqual(perf["largest_loss"], -122.60)
        self.assertAlmostEqual(perf["profit_factor"], round(166.10 / 122.60, 2))
        self.assertAlmostEqual(perf["return_on_max_risk_pct"], round(43.5 / 1200 * 100, 1))
        self.assertAlmostEqual(perf["max_drawdown"], 122.60)  # +67.40 peak, then -122.60
        counts = {row["key"]: row["count"] for row in perf["exit_counts"]}
        self.assertEqual((counts["PROFIT_TARGET"], counts["LOSS_THRESHOLD"], counts["EXPIRED"]), (1, 1, 1))

    def test_date_range_uses_each_figures_own_date(self):
        perf = cs.performance(self.positions, {}, DEFAULTS, start=date(2026, 9, 16))
        self.assertEqual(perf["closed_count"], 2)  # the 9/15 win is out
        self.assertEqual(perf["spreads_opened_in_range"], 0)
        self.assertAlmostEqual(perf["realized_net"], -122.60 + 98.70)

    def test_partial_close_counts_toward_realized_but_not_trades(self):
        txs = opened_put_spread(n=2) + closed_legs("2026-09-15", "SPY", "261016", "P", 500, 495, 0.40, 0.10, n=1)
        perf = cs.performance(positions_from(txs), {}, DEFAULTS)
        self.assertAlmostEqual(perf["realized_net"], 67.40)
        self.assertEqual(perf["closed_count"], 0)
        self.assertEqual(perf["unrealized_unpriced_count"], 1)

    def test_no_closed_spreads(self):
        perf = cs.performance([], {}, DEFAULTS)
        self.assertIsNone(perf["win_rate_pct"])
        self.assertIsNone(perf["profit_factor"])
        self.assertEqual(perf["max_drawdown"], 0.0)


class TestEarningsRisk(unittest.TestCase):
    """Only a report between today and expiration is a risk to the trade."""

    def risks(self, earnings_date):
        context = cs.MarketContext("ABC", last_close=110.0, sma=100.0, earnings_date=earnings_date)
        return [r for r in cs.candidate_risks(evaluate(context=context), NOW) if "Earnings" in r]

    def test_past_earnings_date_is_not_a_risk(self):
        self.assertEqual(self.risks(TODAY - timedelta(days=2)), [])

    def test_upcoming_earnings_inside_expiry_is_a_risk(self):
        self.assertEqual(len(self.risks(TODAY + timedelta(days=10))), 1)
        self.assertEqual(len(self.risks(TODAY)), 1)
        self.assertEqual(len(self.risks(EXPIRY)), 1)

    def test_earnings_after_expiry_is_not_a_risk(self):
        self.assertEqual(self.risks(EXPIRY + timedelta(days=1)), [])

    def test_market_context_drops_a_past_date(self):
        closes = [80 + i * 0.2 for i in range(60)]
        self.assertIsNone(cs.market_context("ABC", closes, TODAY - timedelta(days=1), today=TODAY).earnings_date)
        self.assertIsNone(cs.market_context("ABC", closes[:5], TODAY - timedelta(days=1), today=TODAY).earnings_date)
        upcoming = TODAY + timedelta(days=3)
        payload = cs.market_context("ABC", closes, upcoming, today=TODAY).payload()
        self.assertEqual(payload["earnings_date"], upcoming.isoformat())


# Bull put 500/495 x1, credit 1.00 (net $98.70 after two $0.65 fees), both
# legs assigned/exercised at expiration. The option rows carry $0; the share
# rows (bought at 500, sold at 495) settle the width against the trader.
BOTH_ASSIGNED = opened_put_spread() + [
    tx("2026-10-19", ASSIGNED, "-SPY261016P500", 1, None, 0.0, as_of="2026-10-16"),
    tx("2026-10-19", ASSIGNED, "-SPY261016P495", 1, None, 0.0, as_of="2026-10-16"),
]
# The same spread with only the short assigned; the long expired worthless.
SHORT_ONLY_ASSIGNED = opened_put_spread() + [
    tx("2026-10-19", ASSIGNED, "-SPY261016P500", 1, None, 0.0, as_of="2026-10-16"),
    tx("2026-10-19", EXPIRED, "-SPY261016P495", 1, None, 0.0, as_of="2026-10-16"),
]


class TestAssignment(unittest.TestCase):
    def test_both_legs_assigned_is_the_exact_max_loss(self):
        (p,) = positions_from(BOTH_ASSIGNED)
        self.assertTrue(p.is_closed)
        self.assertTrue(p.result_settled)
        self.assertAlmostEqual(p.realized_net, 98.70 - 500.0)  # -(max loss $400) - $1.30 opening fees
        self.assertAlmostEqual(p.realized_net, -p.max_loss - p.open_fees)
        self.assertAlmostEqual(p.realized_fees, 1.30)
        self.assertAlmostEqual(p.closing_debit, 5.00)  # the full width
        self.assertEqual(cs.classify_exit(p, DEFAULTS), cs.EXIT_ASSIGNED)
        ((day, net, fees),) = p.realized_events()
        self.assertEqual(day, date(2026, 10, 16))
        self.assertAlmostEqual(net, -401.30)
        self.assertAlmostEqual(fees, 1.30)

        payload = cs.position_payload(p, DEFAULTS)
        self.assertEqual(payload["realized_net"], -401.30)
        self.assertEqual(payload["realized_gross"], -400.00)
        self.assertTrue(payload["result_settled"])
        self.assertIsNone(payload["result_note"])
        settled = [t for t in payload["trades"] if t["action"] == "Assignment settled"]
        self.assertEqual([t["net_cash"] for t in settled], [-500.0])
        self.assertAlmostEqual(sum(t["net_cash"] for t in payload["trades"]), payload["realized_net"])

        perf = cs.performance([p], {}, DEFAULTS)
        self.assertEqual((perf["win_count"], perf["loss_count"], perf["closed_count"]), (0, 1, 1))
        self.assertEqual(perf["win_rate_pct"], 0.0)
        self.assertAlmostEqual(perf["realized_net"], -401.30)
        self.assertAlmostEqual(perf["max_drawdown"], 401.30)
        self.assertEqual(perf["unsettled_closed_count"], 0)

    def test_bear_call_both_assigned_settles_the_width_too(self):
        txs = [
            tx("2026-09-01", STO, "-SPY261016C600", -2, 1.20, 240 - 2 * FEE, commission=2 * FEE),
            tx("2026-09-01", BTO, "-SPY261016C605", 2, 0.20, -40 - 2 * FEE, commission=2 * FEE),
            tx("2026-10-19", ASSIGNED, "-SPY261016C600", 2, None, 0.0, as_of="2026-10-16"),
            tx("2026-10-19", ASSIGNED, "-SPY261016C605", 2, None, 0.0, as_of="2026-10-16"),
        ]
        (p,) = positions_from(txs)
        self.assertEqual(p.strategy, cs.BEAR_CALL)
        self.assertAlmostEqual(p.realized_net, (240 - 2 * FEE) + (-40 - 2 * FEE) - 1000.0)

    def test_short_only_assigned_is_flagged_and_left_out_of_every_pl_figure(self):
        (p,) = positions_from(SHORT_ONLY_ASSIGNED)
        self.assertTrue(p.is_closed)
        self.assertFalse(p.result_settled)
        self.assertIsNone(p.realized_net)
        self.assertIsNone(p.closing_debit)
        self.assertEqual(p.realized_events(), [])
        self.assertEqual(cs.classify_exit(p, DEFAULTS), cs.EXIT_ASSIGNED)
        payload = cs.position_payload(p, DEFAULTS)
        self.assertIsNone(payload["realized_net"])
        self.assertIsNone(payload["realized_gross"])
        self.assertFalse(payload["result_settled"])
        self.assertIn("depends on the share trade", payload["result_note"])
        self.assertIn("Wheel tab", payload["result_note"])

        alone = cs.performance([p], {}, DEFAULTS)
        self.assertEqual((alone["closed_count"], alone["unsettled_closed_count"]), (0, 1))
        self.assertIsNone(alone["win_rate_pct"])
        self.assertEqual(alone["realized_net"], 0.0)

        # Added to the three settled spreads, it changes none of their figures.
        mixed = cs.performance(positions_from(WIN + LOSS + EXPIRES) + [p], {}, DEFAULTS)
        self.assertEqual(mixed["closed_count"], 3)
        self.assertEqual(mixed["unsettled_closed_count"], 1)
        self.assertEqual((mixed["win_count"], mixed["loss_count"]), (2, 1))
        self.assertEqual(mixed["win_rate_pct"], 66.7)
        self.assertAlmostEqual(mixed["realized_net"], 43.50)
        self.assertAlmostEqual(mixed["avg_net_per_closed"], 14.50)
        self.assertAlmostEqual(mixed["profit_factor"], round(166.10 / 122.60, 2))
        self.assertAlmostEqual(mixed["return_on_max_risk_pct"], round(43.5 / 1200 * 100, 1))
        self.assertAlmostEqual(mixed["max_drawdown"], 122.60)
        counts = {row["key"]: row["count"] for row in mixed["exit_counts"]}
        self.assertEqual(counts["ASSIGNED"], 1)


class TestUnequalLegSizes(unittest.TestCase):
    """Sell 1 600 put, buy 2 595 puts the same day: one spread of 1 contract
    plus one unpaired long put. Closes go to the unpaired put first."""

    OPEN = [
        tx("2026-08-10", STO, "-SPY260918P600", -1, 2.00, 200 - FEE, commission=FEE),
        tx("2026-08-10", BTO, "-SPY260918P595", 2, 0.50, -100 - 2 * FEE, commission=2 * FEE),
    ]

    def assert_whole(self, p):
        for fill in p.short.closes + p.long.closes:
            self.assertEqual(fill.contracts, int(fill.contracts))

    def test_closing_the_extra_long_leaves_the_spread_whole(self):
        txs = self.OPEN + [tx("2026-08-20", STC, "-SPY260918P595", -1, 0.40, 40 - FEE, commission=FEE)]
        (p,) = positions_from(txs)
        self.assertEqual(p.contracts, 1)
        self.assertEqual((p.short.remaining, p.long.remaining), (1, 1))
        self.assertEqual(p.contracts_open, 1)
        self.assertFalse(p.is_broken)
        self.assertEqual(p.long.closes, ())
        self.assertAlmostEqual(p.long.open_cash, -50 - FEE)  # half the 2-lot's cost: opening is pro rata
        g = cs.manage_spread(p, today=date(2026, 8, 21), chain=None, settings=DEFAULTS, risk_free_rate=RATE, now=NOW)
        self.assertNotEqual(g.action_label, "REVIEW: ONE LEG OPEN")

    def test_a_fill_spanning_both_parts_is_split_in_whole_contracts(self):
        txs = self.OPEN + [
            tx("2026-08-25", BTC, "-SPY260918P600", 1, 0.80, -80 - FEE, commission=FEE),
            tx("2026-08-25", STC, "-SPY260918P595", -2, 0.20, 40 - 2 * FEE, commission=2 * FEE),
        ]
        (p,) = positions_from(txs)
        self.assert_whole(p)
        self.assertTrue(p.is_closed)
        (long_fill,) = p.long.closes
        self.assertEqual(long_fill.contracts, 1)
        self.assertAlmostEqual(long_fill.cash, 20 - FEE)
        self.assertAlmostEqual(long_fill.fees, FEE)
        # Credit 2.00 - 0.50 = 1.50; closed for 0.80 - 0.20 = 0.60; 4 x $0.65 fees.
        self.assertAlmostEqual(p.closing_debit, 0.60)
        self.assertAlmostEqual(p.realized_net, 90 - 4 * FEE)

    def test_closing_more_than_the_extra_breaks_the_spread_by_a_whole_contract(self):
        txs = self.OPEN + [tx("2026-08-20", STC, "-SPY260918P595", -2, 0.40, 80 - 2 * FEE, commission=2 * FEE)]
        (p,) = positions_from(txs)
        self.assert_whole(p)
        self.assertEqual((p.short.remaining, p.long.remaining), (1, 0))
        self.assertTrue(p.is_broken)


# ---------------------------------------------------------------- dashboard integration


def _contract(ticker, strike, right, bid, ask, iv):
    return OptionContractQuote(f"{ticker}{right}{strike}", strike, right, bid, ask, None, None, iv, False, 500, 10)


def _stub_dashboard(transactions, snapshots, expirations, equity=100_000.0):
    dashboard = Dashboard.__new__(Dashboard)
    dashboard.all_cycles, _ = build_cycles(transactions)
    dashboard._price_warnings = ["an existing dashboard warning"]
    dashboard._net_worth = {"available": True, "total_value": equity, "as_of": "2026-10-26T00:00:00"}
    dashboard._option_expirations = lambda tickers: {t: expirations.get(t, []) for t in tickers}
    dashboard._option_chains = lambda pairs: {
        p: (snapshots[p], None) if p in snapshots else (None, f"could not fetch {p[0]}") for p in pairs
    }
    dashboard._option_chain_fetched_at = {}
    dashboard._daily_bars = lambda tickers: {
        t: [PricePoint(TODAY - timedelta(days=60 - i), 80 + i * 0.4) for i in range(60)] for t in tickers
    }
    dashboard._fundamentals = lambda tickers: {t: {"earnings_date": None} for t in tickers}
    return dashboard


class TestDashboardPayload(unittest.TestCase):
    def setUp(self):
        days = (EXPIRY - TODAY).days
        scan_chain = OptionChainSnapshot("ABC", EXPIRY, SPOT, NOW, (
            _contract("ABC", 90.0, "P", 1.70, 1.80, iv_for_delta(SPOT, 90, days, 0.165, PUT)),
            _contract("ABC", 85.0, "P", 0.10, 0.15, 0.45),
        ))
        open_expiry = date(2026, 11, 20)
        open_chain = OptionChainSnapshot("SPY", open_expiry, 520.0, NOW, (
            _contract("SPY", 500.0, "P", 0.40, 0.45, 0.2),
            _contract("SPY", 495.0, "P", 0.05, 0.10, 0.2),
        ))
        self.ledger = opened_put_spread("2026-10-20", "SPY", "261120") + WIN
        self.dashboard = _stub_dashboard(
            self.ledger,
            {("ABC", EXPIRY): scan_chain, ("SPY", open_expiry): open_chain},
            {"ABC": [EXPIRY]},
        )
        self.settings = cs.SpreadSettings(underlyings=("ABC", "NOPE"))
        self.payload = self.dashboard.build_credit_spreads(self.settings, today=TODAY, now=NOW)

    def test_recommendation_is_the_same_object_as_its_table_row(self):
        (abc_rec, nope_rec) = self.payload["recommendations"]
        self.assertEqual(abc_rec["status"], "RECOMMENDED")
        row = next(c for c in self.payload["scan"][0]["candidates"] if c["id"] == abc_rec["pick"]["id"])
        self.assertEqual(row, abc_rec["pick"])
        self.assertEqual(row["credit"], 1.55)
        self.assertIn(f"= ${row['max_loss']:,.2f}", row["tip"])
        self.assertEqual(nope_rec["status"], "NO QUALIFYING SPREADS")
        self.assertIn("NOPE", nope_rec["reasons"][0])

    def test_open_spread_guidance_and_closed_history(self):
        (row,) = self.payload["open_spreads"]
        self.assertEqual(row["action_label"], "CLOSE: PROFIT TARGET REACHED")
        self.assertEqual(row["closing_debit_now"], 0.40)
        self.assertEqual(row["target_debit"], 0.50)
        self.assertEqual(row["unrealized_pl"], 60.0)
        self.assertEqual(row["time_exit_date"], "2026-10-30")
        self.assertIn("= $0.40", row["tip"])
        (closed,) = self.payload["closed_spreads"]
        self.assertEqual(closed["exit"], cs.EXIT_PROFIT_TARGET)
        self.assertEqual(self.payload["performance"]["unrealized"], 60.0)
        self.assertEqual(self.payload["open_spread_count"], 1)

    def test_date_range_filters_closed_spreads_like_the_performance_figures(self):
        # The closed WIN spread closed 2026-09-15; the open SPY spread opened 2026-10-20.
        after = self.dashboard.build_credit_spreads(
            self.settings, filters=Filters(start=date(2026, 10, 1)), today=TODAY, now=NOW
        )
        self.assertEqual(after["closed_spreads"], [])
        self.assertEqual(after["performance"]["closed_count"], 0)
        self.assertEqual(len(after["open_spreads"]), 1)  # open positions ignore the range

        around = self.dashboard.build_credit_spreads(
            self.settings, filters=Filters(start=date(2026, 9, 15), end=date(2026, 9, 15)), today=TODAY, now=NOW
        )
        self.assertEqual([r["close_date"] for r in around["closed_spreads"]], ["2026-09-15"])  # inclusive
        self.assertEqual(around["performance"]["closed_count"], len(around["closed_spreads"]))

        before = self.dashboard.build_credit_spreads(
            self.settings, filters=Filters(end=date(2026, 9, 14)), today=TODAY, now=NOW
        )
        self.assertEqual(before["closed_spreads"], [])

    def test_api_version_matches_the_page(self):
        import re

        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "wheel", "static", "spreads.js")
        with open(path, encoding="utf-8") as handle:
            page_version = int(re.search(r"SPREADS_API_VERSION = (\d+);", handle.read()).group(1))
        self.assertEqual(self.payload["api_version"], page_version)

    def test_fetch_warnings_stay_out_of_the_wheel_dashboard(self):
        self.assertEqual(self.dashboard._price_warnings, ["an existing dashboard warning"])

    def test_check_uses_the_same_rules(self):
        check, error = cs.SpreadCheck.from_query({
            "check_ticker": ["abc"], "check_expiry": [EXPIRY.isoformat()], "check_strategy": ["BULL_PUT"],
            "check_short": ["90"], "check_long": ["85"],
        })
        self.assertIsNone(error)
        payload = self.dashboard.build_credit_spreads(self.settings, check=check, today=TODAY, now=NOW)
        scanned = next(c for c in payload["scan"][0]["candidates"] if c["id"] == payload["check"]["candidate"]["id"])
        self.assertEqual(payload["check"]["candidate"], scanned)

        bad, _ = cs.SpreadCheck.from_query({
            "check_ticker": ["ABC"], "check_expiry": [EXPIRY.isoformat()], "check_strategy": ["BULL_PUT"],
            "check_short": ["85"], "check_long": ["90"],
        })
        payload = self.dashboard.build_credit_spreads(self.settings, check=bad, today=TODAY, now=NOW)
        self.assertIn("higher strike", payload["check"]["error"])

    def test_check_request_validation(self):
        self.assertEqual(cs.SpreadCheck.from_query({}), (None, None))
        self.assertIsNotNone(cs.SpreadCheck.from_query({"check_ticker": ["SPY"]})[1])
        self.assertIsNotNone(cs.SpreadCheck.from_query({
            "check_ticker": ["SPY"], "check_expiry": ["2026-12-04"], "check_strategy": ["IRON_CONDOR"],
            "check_short": ["1"], "check_long": ["2"],
        })[1])

    def test_combined_view_lists_every_account_and_sums_equity(self):
        from wheel.accounts import AccountRegistry

        other = _stub_dashboard(LOSS, {}, {}, equity=50_000.0)
        registry = AccountRegistry.__new__(AccountRegistry)
        registry._accounts = {"ira": self.dashboard, "roth": other}
        registry.list_accounts = lambda: [{"id": "ira", "label": "IRA"}, {"id": "roth", "label": "Roth"}]
        payload = registry.build_credit_spreads("combined", self.settings, Filters())
        self.assertEqual(payload["account_equity"]["value"], 150_000.0)
        labels = sorted(row["account_label"] for row in payload["closed_spreads"])
        self.assertEqual(labels, ["IRA", "Roth"])
        self.assertEqual(payload["performance"]["closed_count"], 2)



# ---------------------------------------------------------------- closing-quote reliability and conditions

QQQ_TRADE = [
    # The IRA's real 2026-10-30 fills (see test_real_qqq_bull_put_net_collected_and_breakeven).
    tx("2026-10-30", STO, "-QQQ261130P660", -3, 8.38, 2511.95, commission=1.95, fees=0.10),
    tx("2026-10-30", BTO, "-QQQ261130P655", 3, 7.48, -2245.99, commission=1.95, fees=0.04),
]
QQQ_EXPIRY = date(2026, 11, 30)
QQQ_TODAY = date(2026, 11, 22)
QQQ_NOW = datetime(2026, 11, 22, 15, 0, tzinfo=timezone.utc)


def qqq_chain_snapshot(as_of=QQQ_NOW):
    """Short 660 ask 8.38, long 655 bid 1.94: a $6.44 closing cost on a $5 spread."""
    def contract(strike, bid, ask):
        # A last trade at as_of makes the option prices current (options_as_of).
        return OptionContractQuote(f"QQQP{strike}", strike, "P", bid, ask, None, as_of, 0.20, True, 500, 10)

    return OptionChainSnapshot("QQQ", QQQ_EXPIRY, 608.45, as_of, (contract(660.0, 8.10, 8.38), contract(655.0, 1.94, 2.20)))


class TestCloseQuoteCheck(unittest.TestCase):
    """cs.check_close_quote on a $5-wide spread."""

    def check(self, short, long, *, width=5.0, as_of=NOW):
        return cs.check_close_quote(short, long, width, cs.QuoteTiming(as_of, as_of), NOW)

    def test_a_consistent_current_quote_is_valid(self):
        result = self.check(cs.LegQuote(500, 0.90, 0.95, 0.2), cs.LegQuote(495, 0.20, 0.25, 0.2))
        self.assertEqual((result.status, result.warning), (cs.QUOTE_VALID, None))
        self.assertTrue(result.pl_valid)

    def test_missing_leg_or_side_is_missing(self):
        good = cs.LegQuote(495, 0.20, 0.25, 0.2)
        self.assertEqual(self.check(None, good).status, cs.QUOTE_MISSING)
        self.assertEqual(self.check(cs.LegQuote(500, None, 0.95, 0.2), good).status, cs.QUOTE_MISSING)
        self.assertEqual(self.check(cs.LegQuote(500, 0.90, None, 0.2), good).status, cs.QUOTE_MISSING)
        self.assertEqual(self.check(cs.LegQuote(500, 0.0, 0.0, 0.2), good).status, cs.QUOTE_MISSING)
        self.assertFalse(self.check(None, good).pl_valid)

    def test_negative_or_crossed_leg_is_unreliable(self):
        good = cs.LegQuote(495, 0.20, 0.25, 0.2)
        negative = self.check(cs.LegQuote(500, -0.10, 0.95, 0.2), good)
        self.assertEqual(negative.status, cs.QUOTE_UNRELIABLE)
        self.assertIn("negative", negative.warning)
        crossed = self.check(cs.LegQuote(500, 1.10, 0.95, 0.2), good)
        self.assertEqual(crossed.status, cs.QUOTE_UNRELIABLE)
        self.assertIn("above its ask", crossed.warning)

    def test_closing_cost_above_width_or_below_zero_is_unreliable(self):
        above = self.check(cs.LegQuote(660, 8.10, 8.38, 0.2), cs.LegQuote(655, 1.94, 2.20, 0.2))
        self.assertEqual(above.status, cs.QUOTE_UNRELIABLE)
        self.assertIn("above the spread width", above.warning)
        self.assertIn("$6.44", above.warning)
        below = self.check(cs.LegQuote(500, 0.10, 0.15, 0.2), cs.LegQuote(495, 0.40, 0.45, 0.2))
        self.assertEqual(below.status, cs.QUOTE_UNRELIABLE)
        self.assertIn("below $0", below.warning)

    def test_exactly_the_width_and_exactly_zero_pass(self):
        self.assertEqual(self.check(cs.LegQuote(500, 5.0, 5.20, 0.2), cs.LegQuote(495, 0.20, 0.25, 0.2)).status, cs.QUOTE_VALID)
        self.assertEqual(self.check(cs.LegQuote(500, 0.0, 0.05, 0.2), cs.LegQuote(495, 0.05, 0.10, 0.2)).status, cs.QUOTE_VALID)

    def test_old_prices_are_stale_but_still_usable_for_pl(self):
        result = self.check(cs.LegQuote(500, 0.90, 0.95, 0.2), cs.LegQuote(495, 0.20, 0.25, 0.2), as_of=NOW - timedelta(minutes=21))
        self.assertEqual(result.status, cs.QUOTE_STALE)
        self.assertTrue(result.pl_valid)
        at_limit = self.check(cs.LegQuote(500, 0.90, 0.95, 0.2), cs.LegQuote(495, 0.20, 0.25, 0.2), as_of=NOW - timedelta(minutes=20))
        self.assertEqual(at_limit.status, cs.QUOTE_VALID)
        unknown = cs.check_close_quote(cs.LegQuote(500, 0.90, 0.95, 0.2), cs.LegQuote(495, 0.20, 0.25, 0.2), 5.0,
                                       cs.QuoteTiming(None, None), NOW)
        self.assertEqual(unknown.status, cs.QUOTE_STALE)

    def test_inconsistent_prices_outrank_age(self):
        result = self.check(cs.LegQuote(660, 8.10, 8.38, 0.2), cs.LegQuote(655, 1.94, 2.20, 0.2), as_of=NOW - timedelta(days=1))
        self.assertEqual(result.status, cs.QUOTE_UNRELIABLE)


class TestQuoteReliabilityInGuidance(unittest.TestCase):
    """manage_spread / guidance_payload with good and bad closing quotes."""

    def setUp(self):
        (self.position,) = positions_from(opened_put_spread())  # SPY 500/495, $1.00 credit, 1 contract
        self.expiry = date(2026, 10, 16)

    def manage(self, short, long, *, days_left=30, spot=520.0, as_of=NOW, settings=DEFAULTS, position=None):
        c = cs.ChainQuotes("SPY", self.expiry, spot, cs.QuoteTiming(as_of, as_of), (short, long), ())
        return cs.manage_spread(position or self.position, today=self.expiry - timedelta(days=days_left), chain=c,
                                settings=settings, risk_free_rate=RATE, now=NOW)

    def codes(self, g):
        return [c.code for c in g.conditions]

    def test_valid_quote_gives_close_debit_and_pl(self):
        g = self.manage(cs.LegQuote(500.0, 0.70, 0.75, 0.2), cs.LegQuote(495.0, 0.05, 0.10, 0.2))
        self.assertAlmostEqual(g.closing_debit, 0.70)
        self.assertAlmostEqual(g.unrealized_pl, 30.0)  # (1.00 - 0.70) x 100 x 1
        payload = cs.guidance_payload(g, DEFAULTS, NOW)
        self.assertEqual(payload["quote_status"], "valid")
        self.assertTrue(payload["unrealized_pl_valid"])
        self.assertIsNone(payload["quote_warning"])
        self.assertEqual(payload["unrealized_pl"], 30.0)
        self.assertEqual(payload["conditions"], [])
        self.assertEqual(g.action, cs.ACTION_HOLD)

    def test_above_width_keeps_the_raw_debit_but_drops_pl_and_extra_risk(self):
        g = self.manage(cs.LegQuote(500.0, 6.00, 6.20, 0.2), cs.LegQuote(495.0, 0.10, 0.15, 0.2))
        self.assertAlmostEqual(g.closing_debit, 6.10)  # not clamped to the $5 width
        self.assertIsNone(g.unrealized_pl)
        self.assertIsNone(g.pct_of_max_profit)
        self.assertEqual(g.action_label, "LOSS THRESHOLD REACHED: REVIEW TO CLOSE")  # the rule still fires
        self.assertNotIn("more", g.reason)  # no "holding risks up to $X more" from a bad quote
        self.assertNotIn("loses about", g.reason)
        self.assertIn("unreliable", g.reason)
        payload = cs.guidance_payload(g, DEFAULTS, NOW)
        self.assertEqual(payload["quote_status"], "unreliable")
        self.assertFalse(payload["unrealized_pl_valid"])
        self.assertIsNone(payload["unrealized_pl"])
        self.assertEqual(payload["closing_debit_now"], 6.10)
        self.assertEqual(payload["max_loss_open"], 400.0)  # contractual, unaffected
        self.assertIn("Short 500 bid / ask: $6.00 / $6.20", payload["tip"])  # raw quote kept

    def test_missing_quote_has_no_pl_and_no_quote_based_conditions(self):
        g = self.manage(cs.LegQuote(500.0, None, 0.75, 0.2), cs.LegQuote(495.0, 0.05, 0.10, 0.2))
        self.assertIsNone(g.closing_debit)
        self.assertIsNone(g.unrealized_pl)
        self.assertEqual(g.quote_check.status, cs.QUOTE_MISSING)
        self.assertEqual(self.codes(g), ["quote_missing"])
        self.assertEqual(g.action, cs.ACTION_UNVERIFIED)

    def test_no_chain_is_missing_with_the_fetch_reason(self):
        g = cs.manage_spread(self.position, today=self.expiry - timedelta(days=30), chain=None, settings=DEFAULTS,
                             risk_free_rate=RATE, now=NOW, chain_unavailable_reason="Option prices couldn't be loaded.")
        payload = cs.guidance_payload(g, DEFAULTS, NOW)
        self.assertEqual(payload["quote_status"], "missing")
        self.assertEqual(payload["quote_warning"], "Option prices couldn't be loaded.")
        # No price, delta or quote: nothing quote-based is counted as triggered.
        self.assertEqual([c["code"] for c in payload["conditions"]], ["quote_missing"])

    def test_stale_quote_keeps_pl_and_the_rule_it_triggers(self):
        g = self.manage(cs.LegQuote(500.0, 2.50, 2.60, 0.2), cs.LegQuote(495.0, 0.50, 0.55, 0.2), as_of=NOW - timedelta(hours=3))
        self.assertEqual(g.quote_check.status, cs.QUOTE_STALE)
        self.assertAlmostEqual(g.unrealized_pl, -110.0)
        self.assertEqual(g.action_label, "LOSS THRESHOLD REACHED: REVIEW TO CLOSE")
        self.assertIn("$290.00 more", g.reason)
        self.assertEqual(self.codes(g), ["loss_trigger", "quote_stale"])

    def test_negative_closing_cost_is_unreliable_and_priority_is_unchanged(self):
        g = self.manage(cs.LegQuote(500.0, 0.05, 0.10, 0.2), cs.LegQuote(495.0, 0.30, 0.35, 0.2))
        self.assertEqual(g.action_label, "CLOSE: PROFIT TARGET REACHED")
        self.assertIsNone(g.unrealized_pl)
        self.assertNotIn("Locks in", g.reason)
        self.assertEqual(self.codes(g), ["profit_target", "quote_unreliable"])

    def test_every_triggered_condition_is_listed_whichever_action_wins(self):
        # Loss trigger wins; time exit, breached strike and high delta all apply too.
        g = self.manage(cs.LegQuote(500.0, 3.00, 3.10, 0.3), cs.LegQuote(495.0, 0.80, 0.85, 0.3), days_left=10, spot=497.0)
        self.assertEqual(g.action_label, "LOSS THRESHOLD REACHED: REVIEW TO CLOSE")
        self.assertEqual(self.codes(g), ["loss_trigger", "time_exit", "strike_breached", "high_delta"])
        self.assertEqual([c.severity for c in g.conditions], ["alert", "warning", "alert", "warning"])
        # The old warning line is still the same subset, in the same order.
        self.assertEqual(len(g.flags), 2)
        self.assertIn("crossed the short strike", g.flags[0])

    def test_a_warning_never_changes_the_primary_action(self):
        g = self.manage(cs.LegQuote(500.0, 1.00, 1.05, 0.2), cs.LegQuote(495.0, 0.05, 0.10, 0.2), spot=540.0,
                        as_of=NOW - timedelta(days=1))
        self.assertEqual(g.action, cs.ACTION_HOLD)
        self.assertEqual(self.codes(g), ["quote_stale"])

    def test_price_newer_than_option_prices_is_a_note(self):
        c = cs.ChainQuotes("SPY", self.expiry, 540.0, cs.QuoteTiming(NOW - timedelta(minutes=15), NOW, NOW),
                           (cs.LegQuote(500.0, 1.00, 1.05, 0.2), cs.LegQuote(495.0, 0.05, 0.10, 0.2)), ())
        g = cs.manage_spread(self.position, today=self.expiry - timedelta(days=30), chain=c, settings=DEFAULTS,
                             risk_free_rate=RATE, now=NOW)
        (note,) = g.conditions
        self.assertEqual((note.code, note.severity), ("price_newer_than_quotes", "info"))
        self.assertEqual(g.action, cs.ACTION_HOLD)

    def test_strategy_settings_drive_all_three_exit_rules(self):
        settings = cs.SpreadSettings(profit_target_pct=60.0, loss_multiple=3.0, time_exit_dte=14)
        g = self.manage(cs.LegQuote(500.0, 1.00, 1.05, 0.2), cs.LegQuote(495.0, 0.05, 0.10, 0.2), days_left=15,
                        spot=540.0, settings=settings)
        self.assertAlmostEqual(g.target_debit, 0.40)  # 1.00 x (1 - 60%)
        self.assertAlmostEqual(g.loss_trigger, 3.00)  # 1.00 x 3
        self.assertEqual(g.time_exit_date, self.expiry - timedelta(days=14))
        self.assertEqual(g.action, cs.ACTION_HOLD)  # 15 DTE is outside a 14-DTE rule
        at_rule = self.manage(cs.LegQuote(500.0, 1.00, 1.05, 0.2), cs.LegQuote(495.0, 0.05, 0.10, 0.2), days_left=14,
                              spot=540.0, settings=settings)
        self.assertEqual(self.codes(at_rule), ["time_exit"])
        self.assertIn("is today", at_rule.conditions[0].label)

    def test_dte_is_counted_from_today(self):
        g = self.manage(cs.LegQuote(500.0, 1.00, 1.05, 0.2), cs.LegQuote(495.0, 0.05, 0.10, 0.2), days_left=17, spot=540.0)
        self.assertEqual(g.dte, 17)
        self.assertEqual(g.today, self.expiry - timedelta(days=17))

    def test_width_and_contracts_scale_max_loss_for_open_contracts_only(self):
        # 10-wide, 2 contracts at a $2.00 credit; one closed, one still open.
        txs = opened_put_spread(short=500, long=490, n=2, short_px=2.50, long_px=0.50) + closed_legs(
            "2026-09-15", "SPY", "261016", "P", 500, 490, 0.40, 0.10, n=1
        )
        (p,) = positions_from(txs)
        g = self.manage(cs.LegQuote(500.0, 1.00, 1.05, 0.2), cs.LegQuote(490.0, 0.05, 0.10, 0.2), spot=540.0, position=p)
        self.assertAlmostEqual(p.max_loss, 1600.0)  # (10 - 2) x 100 x 2, every contract opened
        self.assertAlmostEqual(g.max_loss_open, 800.0)  # (10 - 2) x 100 x 1 still open
        self.assertAlmostEqual(g.max_profit_open, 200.0)
        self.assertAlmostEqual(g.unrealized_pl, 100.0)  # (2.00 - (1.05 - 0.05)) x 100 x 1


class TestQqqRegression(unittest.TestCase):
    """QQQ 660/655 bull put, 3 contracts at $0.90, price $608.45, short ask
    $8.38 and long bid $1.94 ($6.44 to close a $5 spread), 8 DTE on
    2026-11-22, through the whole Dashboard path."""

    def setUp(self):
        dashboard = _stub_dashboard(QQQ_TRADE, {("QQQ", QQQ_EXPIRY): qqq_chain_snapshot()}, {})
        payload = dashboard.build_credit_spreads(cs.SpreadSettings(underlyings=()), today=QQQ_TODAY, now=QQQ_NOW)
        (self.row,) = payload["open_spreads"]
        self.performance = payload["performance"]

    def test_action_is_the_loss_threshold_review(self):
        self.assertEqual(self.row["action"], cs.ACTION_CLOSE)
        self.assertEqual(self.row["action_label"], "LOSS THRESHOLD REACHED: REVIEW TO CLOSE")

    def test_quote_is_unreliable_and_pl_is_not_shown(self):
        self.assertEqual(self.row["closing_debit_now"], 6.44)
        self.assertEqual(self.row["width"], 5.0)
        self.assertEqual(self.row["quote_status"], "unreliable")
        self.assertIn("above the spread width", self.row["quote_warning"])
        self.assertIsNone(self.row["unrealized_pl"])
        self.assertFalse(self.row["unrealized_pl_valid"])
        self.assertIsNone(self.row["pct_of_max_profit"])
        self.assertNotIn("more", self.row["reason"])
        self.assertEqual(self.performance["unrealized"], 0.0)  # not summed into the tab's total
        self.assertEqual(self.performance["unrealized_unpriced_count"], 1)

    def test_contractual_figures_still_show(self):
        self.assertEqual(self.row["max_loss_open"], 1230.0)  # (5.00 - 0.90) x 100 x 3
        self.assertEqual(self.row["max_loss"], 1230.0)
        self.assertEqual(self.row["credit"], 0.9)
        self.assertEqual(self.row["target_debit"], 0.45)
        self.assertEqual(self.row["loss_trigger"], 1.8)
        self.assertEqual(self.row["breakeven"], 659.10)

    def test_dates_follow_the_configured_time_exit(self):
        self.assertEqual(self.row["dte"], 8)
        self.assertEqual(self.row["time_exit_date"], "2026-11-09")  # Nov 30 - 21 days, already past

    def test_every_applicable_condition_is_listed(self):
        codes = [c["code"] for c in self.row["conditions"]]
        self.assertEqual(codes, ["loss_trigger", "time_exit", "strike_breached", "high_delta", "quote_unreliable"])
        self.assertGreaterEqual(self.row["short_delta"], 99.0)  # deep in the money: delta about 1.00
        time_exit = next(c for c in self.row["conditions"] if c["code"] == "time_exit")
        self.assertIn("Nov 9, 2026 has passed", time_exit["label"])
        for condition in self.row["conditions"]:
            self.assertNotIn("—", condition["label"])
            self.assertNotIn("−", condition["label"])


if __name__ == "__main__":
    unittest.main()
