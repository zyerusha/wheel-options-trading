"""CC TO EXIT: wheel/ccexit.py's ``calculate_cc_to_exit`` / ``pick_expiration``
/ ``tooltip_card``. Pure, no network: every chain is hand-built. A strike's
implied volatility is solved here so the model delta lands on the value a
test wants, since delta itself is always derived (wheel.optionsmath), never
supplied."""

from __future__ import annotations

import os
import sys
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wheel import ccexit, pricezones  # noqa: E402
from wheel.ccexit import CallQuote, FeeModel, ShareBlock, calculate_cc_to_exit, pick_expiration, tooltip_card  # noqa: E402
from wheel.tooltipcard import card_text  # noqa: E402
from wheel.optionsmath import black_scholes_greeks  # noqa: E402


def explain(result):
    """The CC TO EXIT tooltip as the reader sees it, flattened to text."""
    return card_text(tooltip_card(result))


TODAY = date(2026, 10, 17)
EXPIRY = date(2026, 11, 20)  # 34 days out
DTE = (EXPIRY - TODAY).days
SPOT = 130.58
RATE = 0.045


def _iv_for_delta(strike: float, delta: float, spot: float = SPOT) -> float:
    """Bisection on implied volatility: a call's delta rises monotonically
    with IV when it's out of the money."""
    low, high = 0.01, 5.0
    for _ in range(200):
        mid = (low + high) / 2
        got = black_scholes_greeks(
            spot=spot, strike=strike, days_to_expiry=DTE, implied_volatility=mid, right="C", risk_free_rate=RATE
        ).delta
        if got < delta:
            low = mid
        else:
            high = mid
    return (low + high) / 2


def _call(strike: float, delta: float, *, bid: float = 2.0, ask: float = 2.2, spot: float = SPOT) -> CallQuote:
    return CallQuote(strike, bid, ask, _iv_for_delta(strike, delta, spot))


# The IRA's JXN today: 300 old shares at the broker's $58.12, 100 just
# assigned at $135, 3 open calls covering 300.
JXN_BLOCKS = [ShareBlock(300, 58.12), ShareBlock(100, 135.0)]


def wheel_breakeven_of(blocks) -> float:
    """The Wheel Breakeven of shares that are the whole wheel: their cost less the
    option cash they earned, averaged over every share. For one lot this is the
    lot's own breakeven, so single-lot tests read the same as before."""
    costed = [block for block in blocks if block.cost_per_share is not None]
    shares = sum(block.shares for block in costed)
    if shares == 0:
        return None
    return sum(block.shares * (block.cost_per_share - block.prior_credit_per_share) for block in costed) / shares


def _run(
    blocks=JXN_BLOCKS,
    covered=300,
    calls=(),
    *,
    price=SPOT,
    expiry=EXPIRY,
    chain_reason=None,
    chain=True,
    fees=FeeModel(),
    position_breakeven="wheel",
    resistance=None,
):
    """``position_breakeven``: the whole wheel's Wheel Breakeven, which sets every
    call's strike floor and decides "underwater". Defaults to the Wheel Breakeven of
    ``blocks`` (the wheel is just these shares); pass None for an unknown one."""
    if position_breakeven == "wheel":
        position_breakeven = wheel_breakeven_of(blocks)
    return calculate_cc_to_exit(
        fees=fees,
        share_blocks=blocks,
        covered_shares=covered,
        current_price=price,
        expiry=expiry,
        today=TODAY,
        calls=tuple(calls) if chain else None,
        chain_unavailable_reason=chain_reason,
        risk_free_rate=RATE,
        position_breakeven=position_breakeven,
        resistance=resistance,
    )


# Above breakeven but below the minimum exit: a $128 lot (breakeven $128, minimum
# exit $131.00) with the stock at $129.50. Strikes are kept above the price so the
# delta solver (which assumes out-of-the-money calls) stays valid.
ABOVE_SPOT = 129.5
ABOVE_LOT = [ShareBlock(100, 128.0)]
ABOVE_JXN = [ShareBlock(300, 58.12), ShareBlock(100, 128.0)]


def _above(strike: float, delta: float, **kwargs) -> CallQuote:
    return _call(strike, delta, spot=ABOVE_SPOT, **kwargs)


def _run_above(calls, blocks=ABOVE_LOT, covered=0, **kwargs):
    return _run(blocks, covered=covered, calls=calls, price=ABOVE_SPOT, **kwargs)


# A $128 lot that has already lost $6 a share on earlier calls: breakeven $134,
# minimum exit $131.00. With the stock at $140 it is above breakeven, so the
# minimum exit rule applies, and strikes between $131 and $134 would lose money
# if assigned. Quotes carry an explicit implied volatility.
LOSS_SPOT = 140.0
LOSS_LOT = [ShareBlock(100, 128.0, prior_credit_per_share=-6.0)]


def _quote(strike: float, bid: float = 2.0, ask: float = 2.2, iv: float | None = 0.35) -> CallQuote:
    return CallQuote(strike, bid, ask, iv)


def _run_loss(calls, blocks=LOSS_LOT, **kwargs):
    return _run(blocks, covered=0, calls=calls, price=LOSS_SPOT, **kwargs)


class TestUnderwaterFloor(unittest.TestCase):
    """Price below the lot's breakeven: the floor is the breakeven (no 2%), the
    pick is the lowest qualifying strike at or above it, and resistance is not used."""

    def test_floor_is_the_wheel_breakeven_rounded_up_with_no_cushion(self):
        blocks = [ShareBlock(100, 135.0, prior_credit_per_share=3.39)]  # lot breakeven 131.61, not used for the floor
        result = _run(blocks, covered=0, calls=[_call(135, 0.40), _call(140, 0.27)], position_breakeven=140.0)
        self.assertTrue(result.primary.underwater)
        self.assertEqual(result.primary.floor, 140.0)  # the Wheel Breakeven as given, rounded up to $0.50

    def test_pick_is_the_lowest_qualifying_strike_at_or_above_breakeven(self):
        result = _run(calls=[_call(135, 0.40), _call(140, 0.27), _call(145, 0.17)], position_breakeven=135.0)
        self.assertEqual(result.primary.pick_rule, ccexit.PICK_BY_BREAKEVEN)
        self.assertEqual(result.strike, 135.0)  # not the 0.30-delta strike, and not resistance

    def test_underwater_pick_is_the_lowest_strike_at_or_above_the_wheel_breakeven(self):
        # Stock $138, Wheel Breakeven $141.70. The $140 and $141 calls qualify and sit above the
        # stock, but they are below the Wheel Breakeven, so the pick is $142.
        result = _run(
            calls=[_call(135, 0.45), _call(140, 0.35), _call(141, 0.32), _call(142, 0.28)],
            price=138.0,
            position_breakeven=141.7,
        )
        self.assertEqual(result.primary.pick_rule, ccexit.PICK_BY_BREAKEVEN)
        self.assertEqual(result.strike, 142.0)

    def test_underwater_with_no_qualifying_strike_at_or_above_the_wheel_breakeven_says_so(self):
        result = _run(calls=[_call(135, 0.45), _call(140, 0.35)], price=138.0, position_breakeven=141.7)
        self.assertEqual(result.status, ccexit.STATUS_NO_QUALIFYING)
        self.assertIn("Wheel Breakeven", result.reason)

    def test_resistance_is_not_used_when_underwater(self):
        # Cost $135, stock $130, Wheel Breakeven $140 (underwater). Resistance zone $137-$139
        # would pull the pick to $138 (nearest the zone middle); the Wheel Breakeven rule picks
        # the lowest strike at or above $140 instead, which is $145.
        result = calculate_cc_to_exit(
            fees=FeeModel(),
            share_blocks=[ShareBlock(100, 135.0)],
            covered_shares=0,
            current_price=130.0,
            position_breakeven=140.0,
            expiry=EXPIRY,
            today=TODAY,
            calls=(_call(135, 0.40, spot=130.0), _call(138, 0.30, spot=130.0), _call(145, 0.17, spot=130.0)),
            risk_free_rate=RATE,
            resistance=_analysis(_zone(137.0, 139.0)),
        )
        self.assertEqual(result.primary.pick_rule, ccexit.PICK_BY_BREAKEVEN)
        self.assertEqual(result.strike, 145.0)

    def test_no_strike_at_breakeven_is_no_qualifying_with_the_breakeven_reason(self):
        result = _run([ShareBlock(100, 135.0)], covered=0, calls=[_call(130, 0.50)])  # below the $135 Wheel Breakeven
        self.assertEqual(result.status, ccexit.STATUS_NO_QUALIFYING)
        self.assertEqual(result.reason, "Every listed call strike is below the $135.00 Wheel Breakeven.")

    def test_the_card_names_the_breakeven(self):
        card = tooltip_card(_run(calls=[_call(135, 0.40)]))
        labels = [m["label"] for m in card["metrics"]]
        self.assertIn("Breakeven strike", labels)
        self.assertIn("breakeven", card["why"][0].lower())


class TestPositionBreakevenIsDisplayAndUnderwaterOnly(unittest.TestCase):
    """The whole-wheel Wheel Breakeven is shown on the card. It decides only whether
    resistance is used (stock below it). It never sets a floor or an assignment check."""

    BLOCKS = [ShareBlock(100, 135.0, prior_credit_per_share=3.39)]

    def _calc(self, position_breakeven, price=125.0):
        return calculate_cc_to_exit(
            fees=FeeModel(),
            share_blocks=self.BLOCKS,
            covered_shares=0,
            current_price=price,
            expiry=EXPIRY,
            today=TODAY,
            calls=(_call(132, 0.40, spot=price), _call(140, 0.25, spot=price), _call(150, 0.15, spot=price)),
            risk_free_rate=RATE,
            position_breakeven=position_breakeven,
        )

    def test_the_wheel_breakeven_sets_the_floor_but_not_the_assignment_pnl(self):
        # The floor moves with the Wheel Breakeven; each strike's P&L if assigned does not.
        low = self._calc(83.87)
        high = self._calc(90.0)
        self.assertEqual((low.primary.floor, high.primary.floor), (84.0, 90.0))
        by_strike = {c.strike: c.projected_assignment_pnl for c in high.primary.candidates}
        for candidate in low.primary.candidates:
            self.assertEqual(candidate.projected_assignment_pnl, by_strike[candidate.strike])

    def test_stock_below_it_turns_off_resistance(self):
        self.assertTrue(self._calc(200.0, price=125.0).primary.underwater)
        self.assertFalse(self._calc(83.87, price=125.0).primary.underwater)

    def test_the_calculation_section_shows_both_breakevens_with_their_purpose(self):
        calc = self._calc(83.87)
        rows = dict(ccexit._calculation_section(calc, calc.primary)["rows"])
        self.assertNotIn("Assignment breakeven (covered shares)", rows)
        self.assertIn("$83.87", rows["Wheel Breakeven"])
        self.assertIn("resistance is not used", rows["Wheel Breakeven"])
        self.assertEqual(rows["Strike floor"], "Wheel Breakeven, rounded up to $84.00")


class TestWheelUnderwaterDecidesResistance(unittest.TestCase):
    """The lot breakeven sets the floor. Only the WHEEL's liquidation breakeven
    decides whether resistance is used."""

    # KEYS case: 100 shares at $361.14 with $16.87 a share earned, so the lot breakeven is
    # $344.26 (floor $344.50). The stock is $329.13. The whole wheel is not underwater.
    BLOCKS = [ShareBlock(100, 361.14, prior_credit_per_share=16.87)]

    def _zone(self):
        zone = pricezones.PriceZone(
            side=pricezones.RESISTANCE, low=370.17, high=389.93, touch_levels=(389.93,),
            touch_days=(date(2026, 10, 6),), sessions_since_last_touch=50, avg_reaction_pct=5.0,
            breaks=0, moving_averages_near=(), round_level=None, volume_ratio=None, components={}, score=63.0,
        )
        return pricezones.ZoneAnalysis(
            side=pricezones.RESISTANCE, sessions_analyzed=252, atr_pct=3.0, zone_width_pct=5.0,
            moving_averages={}, zones=(zone,), history_confidence=1.0, limitations=(),
        )

    def _calls(self):
        # Spot 329.13: 380 sits inside the zone and qualifies; 350 is the lowest qualifying strike.
        return [_call(k, d, spot=329.13) for k, d in [(340, 0.41), (350, 0.32), (380, 0.12)]]

    def test_wheel_breakeven_sets_the_floor_and_decides_resistance(self):
        result = _run(self.BLOCKS, covered=0, calls=self._calls(), price=329.13,
                      position_breakeven=212.64, resistance=self._zone())
        primary = result.primary
        self.assertEqual(primary.floor, 213.0)  # the Wheel Breakeven $212.64, rounded up
        self.assertFalse(primary.underwater)
        self.assertEqual(primary.pick_rule, ccexit.PICK_BY_RESISTANCE)
        self.assertEqual(primary.strike, 380.0)

    def test_wheel_underwater_ignores_resistance(self):
        result = _run(self.BLOCKS, covered=0, calls=self._calls(), price=329.13,
                      position_breakeven=340.0, resistance=self._zone())
        self.assertTrue(result.primary.underwater)
        self.assertEqual(result.primary.pick_rule, ccexit.PICK_BY_BREAKEVEN)
        self.assertEqual(result.strike, 350.0)


class TestPerCallAllocation(unittest.TestCase):
    """One call per full 100 uncovered shares, FIFO. Each call has its own floor,
    assignment check and strike, so a loss on one lot can't hide behind another."""

    # Lots A $120, B $135, C $145 (300 uncovered shares, nothing covered).
    BLOCKS = [ShareBlock(100, 120.0), ShareBlock(100, 135.0), ShareBlock(100, 145.0)]

    def _run_three_lots(self, calls, price=150.0):
        return _run(self.BLOCKS, covered=0, calls=calls, price=price)

    def test_each_call_is_checked_on_its_own_lot(self):
        # $137 clears lot A's $120 and lot B's $135 breakeven, but assigning lot C ($145) at
        # $137 loses $800. That call must be rejected on its own shares.
        result = self._run_three_lots([_call(137, 0.35, spot=150.0), _call(150, 0.25, spot=150.0)])
        first, second, third = result.calls
        self.assertEqual([c.lot_cost for c in result.calls], [120.0, 135.0, 145.0])
        self.assertEqual([c.floor for c in result.calls], [133.5, 133.5, 133.5])  # one Wheel Breakeven for every call
        by_strike = {c.strike: c for c in third.candidates}
        self.assertIn("lose", by_strike[137.0].rejected_reason)  # lot C's own P&L check
        self.assertTrue(first.qualifies)
        self.assertIn(137.0, [c.strike for c in first.candidates if c.qualifies])
        # Lot C can still qualify at $150, but never at $137.
        self.assertTrue(third.qualifies)
        self.assertNotEqual(third.strike, 137.0)

    def test_the_blended_cost_does_not_decide_any_call(self):
        # Blended cost of all three lots is $133.33, so $137 would pass that test. Per lot
        # it only passes for lots A and B.
        result = self._run_three_lots([_call(137, 0.35, spot=150.0)])
        self.assertEqual([c.qualifies for c in result.calls], [True, True, False])

    def test_the_primary_call_is_the_first_qualifying_one(self):
        result = self._run_three_lots([_call(137, 0.35, spot=150.0), _call(150, 0.25, spot=150.0)])
        self.assertEqual(result.primary.number, 1)
        self.assertEqual(result.strike, result.primary.strike)

    def test_leftover_shares_under_100_get_no_call(self):
        blocks = [ShareBlock(250, 120.0)]
        result = _run(blocks, covered=0, calls=[_call(150, 0.30, spot=150.0)], price=150.0)
        self.assertEqual(len(result.calls), 2)
        self.assertEqual(result.unallocated_shares, 50)

    def test_card_lists_every_call(self):
        result = self._run_three_lots([_call(137, 0.35, spot=150.0)])
        card = tooltip_card(result, "TEST")
        titles = [section["title"] for section in card["sections"]]
        self.assertEqual(titles[0], "Every call")
        rows = card["sections"][0]["table"]["rows"]
        self.assertEqual(len(rows), 3)
        self.assertIn("2 of 3 calls qualify", card["summary"])

    def test_payload_has_one_entry_per_call(self):
        from wheel.api import _cc_exit_payload

        result = self._run_three_lots([_call(137, 0.35, spot=150.0)])
        payload = _cc_exit_payload(result, "TEST")
        self.assertEqual(payload["cc_to_exit_calls_qualifying"], 2)
        calls = payload["cc_to_exit_detail"]["calls"]
        self.assertEqual([c["number"] for c in calls], [1, 2, 3])
        self.assertEqual([c["strike_floor"] for c in calls], [133.5, 133.5, 133.5])
        self.assertIsNone(calls[2]["strike"])  # lot C: no qualifying strike
        self.assertEqual(payload["cc_to_exit_detail"]["primary_call"], 1)


class TestJxnScenario(unittest.TestCase):
    """Test 1: 400 shares, 3 open calls, 100 uncovered at $135."""

    def setUp(self):
        # The wheel (not just this lot) is underwater here: its liquidation breakeven is above the stock.
        self.result = _run(calls=[_call(135, 0.40), _call(140, 0.27), _call(145, 0.17)], position_breakeven=135.0)

    def test_uncovered_shares_are_the_newest_lot(self):
        self.assertEqual(self.result.shares_held, 400)
        self.assertEqual(self.result.covered_shares, 300)
        self.assertEqual(self.result.uncovered_shares, 100)
        self.assertEqual(len(self.result.calls), 1)
        # Not the $77.34 blended cost of all 400 shares.
        self.assertAlmostEqual(self.result.primary.lot_cost, 135.0)

    def test_underwater_floor_is_the_breakeven_of_135(self):
        # The stock ($130.58) is below the $135 breakeven of these shares. The floor
        # is that breakeven; there is no separate minimum exit any more. See TestUnderwater.
        self.assertTrue(self.result.primary.underwater)
        self.assertEqual(self.result.primary.floor, 135.0)  # the Wheel Breakeven, rounded up

    def test_recommendation_is_the_lowest_strike_at_or_above_breakeven(self):
        self.assertEqual(self.result.status, ccexit.STATUS_RECOMMENDED)
        self.assertEqual(self.result.primary.pick_rule, ccexit.PICK_BY_BREAKEVEN)
        self.assertEqual(self.result.strike, 135.0)

    def test_never_falls_back_to_the_stock_price(self):
        self.assertNotEqual(self.result.strike, 131.0)


class TestDeltaSelection(unittest.TestCase):
    def test_030_delta_strike_wins_when_it_qualifies(self):
        # $140 is 0.30 delta and above the $131 minimum exit.
        result = _run_above(calls=[_above(135, 0.40), _above(140, 0.30), _above(145, 0.20)])
        self.assertEqual(result.strike, 140.0)
        self.assertAlmostEqual(result.primary.pick.delta, 0.30, places=3)

    def test_strike_between_breakeven_and_the_old_minimum_exit_now_qualifies(self):
        # Lot cost $128, stock $125 (underwater, so the lowest qualifying strike at or above
        # the $128 breakeven is picked). $130 sits below the old 2% minimum exit of $131,
        # which no longer applies: the old rule would have picked $135.
        blocks = [ShareBlock(100, 128.0)]
        calls = [_call(130, 0.45, spot=125.0), _call(135, 0.30, spot=125.0), _call(140, 0.20, spot=125.0)]
        result = _run(blocks, covered=0, calls=calls, price=125.0, position_breakeven=128.0)
        self.assertEqual(result.primary.floor, 128.0)
        self.assertEqual(result.strike, 130.0)

    def test_strike_below_the_breakeven_is_rejected_and_the_next_one_taken(self):
        # Lot cost $128 with $6 a share of earlier losses: breakeven $134. $130 is below
        # it, so the lowest qualifying strike at or above $134 wins: $135.
        blocks = [ShareBlock(100, 128.0, prior_credit_per_share=-6.0)]
        calls = [_call(130, 0.40, spot=129.5), _call(135, 0.30, spot=129.5), _call(140, 0.20, spot=129.5)]
        result = _run(blocks, covered=0, calls=calls, price=129.5)
        self.assertEqual(result.strike, 135.0)
        rejected = {c.strike: c.rejected_reason for c in result.primary.candidates}
        self.assertIn("Wheel Breakeven", rejected[130.0])

    def test_closest_to_030_among_qualifying_strikes_when_price_is_far_above_cost(self):
        # Cost $100 (minimum $102) with the stock at $130: every strike from
        # $105 qualifies, so the pick is simply the one nearest 0.30 delta.
        blocks = [ShareBlock(100, 100.0)]
        calls = [_call(k, d, spot=130.0) for k, d in [(105, 0.95), (125, 0.65), (135, 0.33), (140, 0.24)]]
        result = _run(blocks, covered=0, calls=calls, price=130.0)
        self.assertEqual(result.strike, 135.0)

    def test_outside_the_preferred_range_is_explained(self):
        result = _run_above(calls=[_above(140, 0.22), _above(145, 0.15)])
        self.assertIn("no qualifying strike lands inside the preferred 0.25 to 0.35 range", explain(result))

    def test_tie_goes_to_the_lower_strike(self):
        result = _run(calls=[_call(140, 0.33), _call(145, 0.27)])
        self.assertEqual(result.strike, 140.0)


class TestProfitability(unittest.TestCase):
    def test_a_loss_on_assignment_is_rejected_even_at_the_breakeven(self):
        # Breakeven $134. At $134 the stock gain and earlier losses net to zero, so only
        # the new call's premium can make assignment profitable. A premium of $0.005
        # ($0.50 a contract) is below the $0.65 option fee: assignment loses $0.15.
        result = _run_loss(calls=[_quote(134, 0.0, 0.01), _quote(135)])
        by_strike = {c.strike: c for c in result.primary.candidates}
        self.assertIn("would lose", by_strike[134.0].rejected_reason)
        self.assertLess(by_strike[134.0].projected_assignment_pnl, 0)
        self.assertEqual(result.strike, 135.0)
        self.assertGreater(result.primary.pick.projected_assignment_pnl, 0)

    def test_assignment_pnl_is_stock_plus_net_premium_plus_prior_credit(self):
        blocks = [ShareBlock(100, 135.0, prior_credit_per_share=3.39)]
        result = _run(blocks, covered=0, calls=[_call(140, 0.30, bid=3.70, ask=3.80)])
        pick = result.primary.pick
        self.assertAlmostEqual(pick.mid_premium, 3.75)
        self.assertAlmostEqual(pick.net_premium, 375.0 - 0.65)
        self.assertAlmostEqual(pick.stock_pnl, 500.0)
        self.assertAlmostEqual(pick.projected_assignment_pnl, 500.0 + 374.35 + 339.0, places=6)

    def test_each_call_is_one_contract_and_its_premium_is_per_contract(self):
        # 250 shares at $50: two calls of 100 shares each; 50 shares get no call.
        blocks = [ShareBlock(250, 50.0)]
        result = _run(blocks, covered=0, calls=[_call(55, 0.30, spot=52.0, bid=1.0, ask=1.0)], price=52.0)
        self.assertEqual(len(result.calls), 2)
        self.assertEqual(result.unallocated_shares, 50)
        self.assertAlmostEqual(result.primary.pick.net_premium, 100.0 - 0.65)
        self.assertAlmostEqual(result.primary.pick.stock_pnl, 5.0 * 100)

class TestProfitabilityInvariant(unittest.TestCase):
    """Whatever the inputs, a recommended strike is at or above the minimum
    exit AND its P&L if assigned (stock + premium after the per-contract fee
    - the fee on selling the shares + these shares' earlier option cash) is
    positive and adds up exactly.
    Earlier option cash can be negative, which is the case the $0.50-rounded
    minimum exit alone cannot catch."""

    def test_every_recommendation_is_profitable(self):
        import random

        rng = random.Random(20261017)
        recommended = 0
        for _ in range(3000):
            cost = rng.uniform(5, 500)
            spot = cost * rng.uniform(0.6, 1.5)
            shares = rng.choice([100, 200, 300, 450])
            covered = rng.choice([0, 100]) if shares > 100 else 0
            prior = rng.uniform(-0.25, 0.10) * cost  # per share, often a loss
            fees = FeeModel(rng.uniform(0.0, 1.0), "test", rng.uniform(0.0, 5e-5), "test")
            blocks = [ShareBlock(shares, cost, prior)]
            calls = []
            for strike in sorted({round(spot * f, 1) for f in (0.9, 1.0, 1.02, 1.05, 1.1, 1.2, 1.35)}):
                bid = max(rng.uniform(-0.2, 0.15) * spot, 0.0)
                calls.append(CallQuote(strike, bid, bid + rng.uniform(0.0, 0.5), rng.uniform(0.15, 1.2)))
            result = calculate_cc_to_exit(
                share_blocks=blocks,
                covered_shares=covered,
                current_price=spot,
                expiry=EXPIRY,
                today=TODAY,
                calls=calls,
                risk_free_rate=RATE,
                fees=fees,
                position_breakeven=wheel_breakeven_of(blocks),
            )
            for call in result.recommended_calls:
                recommended += 1
                pick = call.pick
                # One contract over its own 100 shares, at that call's own cost.
                self.assertGreaterEqual(pick.strike, call.floor)
                self.assertGreater(pick.projected_assignment_pnl, 0)
                self.assertAlmostEqual(
                    pick.projected_assignment_pnl,
                    (pick.strike - call.lot_cost) * 100
                    + (pick.mid_premium * 100 - fees.option_fee_per_contract)
                    - pick.strike * 100 * fees.sale_fee_rate
                    + call.prior_credit,
                    places=6,
                )
                self.assertIsNone(pick.rejected_reason)
        self.assertGreater(recommended, 500)  # the sweep really exercised the path

def _zone(low: float, high: float, score: float = 80.0) -> pricezones.PriceZone:
    """A resistance zone with just the fields the strike rule reads."""
    touch = date(2026, 11, 2)
    return pricezones.PriceZone(
        side=pricezones.RESISTANCE, low=low, high=high, touch_levels=(high,), touch_days=(touch,),
        sessions_since_last_touch=30, avg_reaction_pct=5.0, breaks=0, moving_averages_near=(),
        round_level=None, volume_ratio=None, components={}, score=score,
    )


def _analysis(*zones: pricezones.PriceZone) -> pricezones.ZoneAnalysis:
    return pricezones.ZoneAnalysis(
        side=pricezones.RESISTANCE, sessions_analyzed=252, atr_pct=3.9, zone_width_pct=4.0,
        moving_averages={}, zones=tuple(zones), history_confidence=1.0, limitations=(),
    )


# A $80 cost basis with the stock at $105: the minimum exit is $82, so every
# strike below is qualifying on the minimum-exit and P&L checks.
RULE_PRICE = 105.0
RULE_BLOCKS = [ShareBlock(100, 80.0)]


def _run_rule(calls, zones, price=RULE_PRICE):
    return calculate_cc_to_exit(
        fees=FeeModel(),
        share_blocks=RULE_BLOCKS,
        position_breakeven=wheel_breakeven_of(RULE_BLOCKS),
        covered_shares=0,
        current_price=price,
        expiry=EXPIRY,
        today=TODAY,
        calls=tuple(calls),
        risk_free_rate=RATE,
        resistance=_analysis(*zones) if zones is not None else None,
    )


class TestResistanceStrikeRule(unittest.TestCase):
    def test_the_qualifying_strike_nearest_the_zone_middle_is_picked_over_delta(self):
        # Zone 110-120, middle 115. 116 is 1 away, 112 and 118 are 3 away.
        # Delta alone would pick 112 (0.30).
        calls = [_call(112, 0.30, spot=RULE_PRICE), _call(116, 0.10, spot=RULE_PRICE), _call(118, 0.05, spot=RULE_PRICE)]
        result = _run_rule(calls, [_zone(110.0, 120.0)])
        self.assertEqual(result.primary.pick.strike, 116.0)
        self.assertEqual(result.primary.pick_rule, ccexit.PICK_BY_RESISTANCE)
        self.assertIsNone(result.primary.resistance_fallback)

    def test_a_tie_on_the_middle_goes_to_the_lower_strike(self):
        # Zone 110-120, middle 115: 114 and 116 are both 1 away.
        calls = [_call(114, 0.20, spot=RULE_PRICE), _call(116, 0.20, spot=RULE_PRICE)]
        self.assertEqual(_run_rule(calls, [_zone(110.0, 120.0)]).primary.pick.strike, 114.0)

    def test_no_qualifying_strike_inside_the_zone_falls_back_to_delta_and_says_so(self):
        calls = [_call(125, 0.30, spot=RULE_PRICE), _call(130, 0.20, spot=RULE_PRICE)]
        result = _run_rule(calls, [_zone(110.0, 120.0)])
        self.assertEqual(result.primary.pick.strike, 125.0)
        self.assertEqual(result.primary.pick_rule, ccexit.PICK_BY_DELTA)
        self.assertIn("No qualifying strike sits inside the $110.00 to $120.00 resistance zone", result.primary.resistance_fallback)
        self.assertIn("closest to the 0.30 delta target", explain(result))

    def test_without_a_zone_above_the_price_the_delta_rule_applies_silently(self):
        calls = [_call(112, 0.30, spot=RULE_PRICE), _call(116, 0.10, spot=RULE_PRICE)]
        for zones in ([], None):
            result = _run_rule(calls, zones)
            self.assertEqual((result.primary.pick.strike, result.primary.pick_rule, result.primary.resistance_fallback), (112.0, "delta", None))

    def test_a_zone_the_price_has_cleared_is_ignored(self):
        # Top 100 cushioned is 102.00 <= 105, so the zone is cleared.
        calls = [_call(112, 0.30, spot=RULE_PRICE), _call(116, 0.10, spot=RULE_PRICE)]
        self.assertEqual(_run_rule(calls, [_zone(95.0, 100.0)]).primary.pick_rule, ccexit.PICK_BY_DELTA)

    def test_the_zone_is_used_however_far_away_it_is(self):
        # Unlike Profit Target's reach limit, CC TO EXIT takes the nearest zone above the price.
        calls = [_call(155, 0.30, spot=RULE_PRICE), _call(160, 0.10, spot=RULE_PRICE)]
        result = _run_rule(calls, [_zone(150.0, 160.0)])
        self.assertEqual((result.primary.pick.strike, result.primary.pick_rule), (155.0, ccexit.PICK_BY_RESISTANCE))

    def test_the_card_says_which_rule_chose_the_strike(self):
        calls = [_call(112, 0.30, spot=RULE_PRICE), _call(116, 0.10, spot=RULE_PRICE)]
        text = card_text(tooltip_card(_run_rule(calls, [_zone(110.0, 120.0)])))
        self.assertIn("closest to the resistance zone middle", text)
        self.assertIn("middle of the $110.00 to $120.00 resistance zone", text)
        self.assertNotIn("closest to 0.30 delta", text)


class TestFees(unittest.TestCase):
    MEASURED = FeeModel(0.667, "your average over 189 call contracts sold", 20.60e-6, "your latest sale")

    def test_premium_uses_the_measured_per_contract_fee(self):
        blocks = [ShareBlock(100, 135.0)]
        result = _run(blocks, covered=0, calls=[_call(140, 0.30, bid=3.70, ask=3.80)], fees=self.MEASURED)
        self.assertAlmostEqual(result.primary.pick.net_premium, 375.0 - 0.667)

    def test_sale_fee_is_charged_on_the_assignment_proceeds(self):
        blocks = [ShareBlock(100, 135.0)]
        result = _run(blocks, covered=0, calls=[_call(140, 0.30, bid=3.70, ask=3.80)], fees=self.MEASURED)
        pick = result.primary.pick
        self.assertAlmostEqual(pick.sale_fee, 140.0 * 100 * 20.60e-6)  # $0.29
        self.assertAlmostEqual(pick.projected_assignment_pnl, 500.0 + (375.0 - 0.667) - pick.sale_fee)

    def test_a_strike_only_the_sale_fee_pushes_into_a_loss_is_rejected(self):
        # Breakeven $140 (cost $128, $12 a share earned). At $140 the stock gain and
        # earlier cash net to zero, so the call's own net premium decides. Mid $0.0075:
        # $0.75 - $0.667 = +$0.083 before the sale fee. The measured sale fee
        # ($20.60 per $1M on $14,000 of proceeds, $0.288) takes it to -$0.205.
        blocks = [ShareBlock(100, 128.0, prior_credit_per_share=12.0)]
        blocks = [ShareBlock(100, 128.0, prior_credit_per_share=-12.0)]
        call = CallQuote(140.0, 0.0075, 0.0075, 0.30)
        without = _run(blocks, covered=0, calls=[call], price=145.0, fees=FeeModel(0.667, "x", 0.0, "x"))
        with_fee = _run(blocks, covered=0, calls=[call], price=145.0, fees=self.MEASURED)
        self.assertEqual(without.strike, 140.0)
        self.assertEqual(with_fee.status, ccexit.STATUS_NO_QUALIFYING)
        self.assertIn("would lose", with_fee.primary.candidates[0].rejected_reason)

    def test_tooltip_names_both_fees_and_where_they_came_from(self):
        text = explain(_run(calls=[_call(140, 0.30)], fees=self.MEASURED))
        self.assertIn("less $0.67 per contract (your average over 189 call contracts sold)", text)
        self.assertIn("$20.60 per $1M sold (your latest sale)", text)
        self.assertIn("Sale fee if assigned: - $0.29", text)


class TestStatuses(unittest.TestCase):
    def test_all_shares_covered(self):
        # Test 4: 400 shares, 4 open calls.
        result = _run(covered=400, calls=[_call(140, 0.30)])
        self.assertEqual(result.status, ccexit.STATUS_ALL_COVERED)
        self.assertIsNone(result.strike)
        self.assertEqual(ccexit.STATUS_LABELS[result.status], "ALL SHARES COVERED")

    def test_no_qualifying_strike(self):
        # Every listed strike is under the $128 breakeven.
        result = _run_above(calls=[_above(125, 0.50)])
        self.assertEqual(result.status, ccexit.STATUS_NO_QUALIFYING)
        self.assertIsNone(result.strike)
        self.assertEqual(ccexit.STATUS_LABELS[result.status], "NO QUALIFYING CC")
        card = tooltip_card(result)
        self.assertEqual(card["status_label"], "DOES NOT QUALIFY")
        self.assertEqual(card["summary"], result.reason)

    def test_no_shares(self):
        result = _run([], covered=0)
        self.assertEqual(result.status, ccexit.STATUS_NO_SHARES)
        self.assertNotIn(result.status, ccexit.STATUS_LABELS)

    def test_fewer_than_100_uncovered(self):
        result = _run([ShareBlock(150, 50.0)], covered=100)
        self.assertEqual(result.status, ccexit.STATUS_NO_QUALIFYING)
        self.assertIn("one call needs 100", result.reason)

    def test_unknown_cost_of_the_uncovered_shares(self):
        result = _run([ShareBlock(100, 50.0), ShareBlock(100, None)], covered=100, calls=[_call(140, 0.30)])
        self.assertEqual(result.status, ccexit.STATUS_NO_QUALIFYING)
        self.assertIn("isn't on file", result.reason)

    def test_unknown_cost_on_shares_already_covered_does_not_matter(self):
        result = _run([ShareBlock(300, None), ShareBlock(100, 135.0)], calls=[_call(140, 0.30)])
        self.assertEqual(result.strike, 140.0)

    def test_chain_unavailable_says_why(self):
        result = _run(chain=False, chain_reason="Option prices for JXN 2026-11-20 couldn't be loaded.")
        self.assertEqual(result.status, ccexit.STATUS_NO_QUALIFYING)
        self.assertIn("couldn't be loaded", result.reason)
        self.assertEqual(result.primary.floor, 77.5)  # the Wheel Breakeven of the JXN shares, $77.09 rounded up

    def test_no_current_price(self):
        result = _run(calls=[_call(140, 0.30)], price=None)
        self.assertEqual(result.status, ccexit.STATUS_NO_QUALIFYING)
        self.assertIn("No current stock price", result.reason)

    def test_missing_quote_or_iv_is_rejected_not_guessed(self):
        calls = [
            CallQuote(140.0, None, None, 0.3),
            CallQuote(145.0, 1.0, 1.2, None),
        ]
        result = _run(calls=calls)
        self.assertEqual(result.status, ccexit.STATUS_NO_QUALIFYING)
        reasons = {c.strike: c.rejected_reason for c in result.primary.candidates}
        self.assertIn("bid/ask", reasons[140.0])
        self.assertIn("delta", reasons[145.0])


class TestFifoCoverage(unittest.TestCase):
    def test_open_calls_cover_the_oldest_shares_first(self):
        # 100 @ $50 (oldest, covered), 100 @ $60, 100 @ $70: the 200 uncovered shares make
        # two calls, oldest uncovered first: call 1 takes the $60 lot, call 2 the $70 lot.
        blocks = [ShareBlock(100, 50.0), ShareBlock(100, 60.0), ShareBlock(100, 70.0)]
        result = _run(blocks, covered=100, calls=[_call(65, 0.30, spot=62.0)], price=62.0)
        self.assertEqual([call.lot_cost for call in result.calls], [60.0, 70.0])

    def test_a_partially_covered_lot_is_split(self):
        blocks = [ShareBlock(150, 50.0), ShareBlock(100, 80.0)]
        result = _run(blocks, covered=100, calls=[_call(85, 0.30, spot=80.0)], price=80.0)
        # 150 uncovered: 50 @ $50 + 100 @ $80. Call 1 takes the oldest 100: 50 @ $50 + 50 @ $80.
        self.assertEqual(len(result.calls), 1)
        self.assertEqual(result.unallocated_shares, 50)
        self.assertAlmostEqual(result.primary.lot_cost, (50 * 50 + 50 * 80) / 100)

class TestPickExpiration(unittest.TestCase):
    def _dates(self, *days):
        return [TODAY + timedelta(days=d) for d in days]

    def test_closest_to_35_inside_the_window(self):
        self.assertEqual(pick_expiration(self._dates(7, 28, 34, 41, 63), TODAY), TODAY + timedelta(days=34))

    def test_window_beats_a_closer_date_outside_it(self):
        self.assertEqual(pick_expiration(self._dates(29, 45), TODAY), TODAY + timedelta(days=45))

    def test_nearest_to_35_when_nothing_is_in_the_window(self):
        self.assertEqual(pick_expiration(self._dates(7, 14, 63), TODAY), TODAY + timedelta(days=14))

    def test_none_without_a_future_date(self):
        self.assertIsNone(pick_expiration(self._dates(-3, 0), TODAY))


class TestExplanation(unittest.TestCase):
    def test_shows_the_live_math(self):
        # Lot: 100 shares at $128 with no earned premium, so the breakeven is $128.
        text = explain(
            _run_above(
                calls=[CallQuote(130, 2.0, 2.2, 0.35), _above(135, 0.22), _above(140, 0.15)],
                blocks=ABOVE_JXN,
                covered=300,
            )
        )
        for expected in (
            "Shares held: 400",
            "Covered by open calls: 300",
            "Uncovered: 100",
            "Cost of those shares: $128.00 a share",
            "Wheel Breakeven, rounded up to $76.00",
            "Strike floor",
            "Target 0.30",
            "$130.00 |",
            "Recommended call\n$135.00",
        ):
            self.assertIn(expected, text)

    def test_follows_the_ui_punctuation_rules(self):
        text = explain(_run(calls=[_call(135, 0.30), _call(140, 0.22)]))
        for banned in ("—", "--", "−"):
            self.assertNotIn(banned, text)


class TestLotLevelAssignmentPnl(unittest.TestCase):
    """The one lot-level formula: (strike - raw cost) x shares + earlier
    option cash on those shares + new call net premium - sale fee. Earlier
    premium is counted once: as ``prior_credit``, never also netted into
    the cost the stock P&L and minimum exit are measured from."""

    def test_earlier_premium_is_counted_once_against_the_raw_cost(self):
        blocks = [ShareBlock(100, 135.0, prior_credit_per_share=5.0)]
        result = _run(blocks, covered=0, calls=[_call(140, 0.30, bid=3.70, ask=3.80)])
        pick = result.primary.pick
        # Raw cost for stock P&L; the breakeven floor nets the $5 earned back: 135 - 5 = 130.
        self.assertAlmostEqual(result.primary.lot_cost, 135.0)
        self.assertEqual(result.primary.floor, 130.0)
        self.assertAlmostEqual(pick.stock_pnl, 500.0)
        self.assertAlmostEqual(result.primary.prior_credit, 500.0)
        self.assertAlmostEqual(pick.projected_assignment_pnl, 500.0 + 500.0 + (375.0 - 0.65), places=6)

    def test_prior_credit_follows_the_fifo_shares_the_call_covers(self):
        # 200 covered (the two oldest blocks). The 150 uncovered shares make one call,
        # which takes 100 of them: all at $70, earning $2/share = $200.
        blocks = [
            ShareBlock(100, 50.0, prior_credit_per_share=9.0),
            ShareBlock(100, 60.0, prior_credit_per_share=7.0),
            ShareBlock(150, 70.0, prior_credit_per_share=2.0),
        ]
        result = _run(blocks, covered=200, calls=[_call(75, 0.30, spot=72.0)], price=72.0)
        self.assertEqual((result.uncovered_shares, len(result.calls)), (150, 1))
        self.assertAlmostEqual(result.primary.lot_cost, 70.0)
        self.assertAlmostEqual(result.primary.prior_credit, 200.0)

    def test_a_call_spanning_two_blocks_uses_the_combined_cost_and_credit_of_its_100_shares(self):
        blocks = [ShareBlock(150, 40.0, prior_credit_per_share=1.0), ShareBlock(150, 50.0, prior_credit_per_share=3.0)]
        result = _run(blocks, covered=100, calls=[_call(55, 0.30, spot=52.0)], price=52.0)
        # Uncovered: 50 @ $40 and 150 @ $50. Call 1 takes 50 @ $40 + 50 @ $50; call 2 takes 100 @ $50.
        self.assertEqual(len(result.calls), 2)
        first, second = result.calls
        self.assertAlmostEqual(first.lot_cost, (50 * 40 + 50 * 50) / 100)
        self.assertAlmostEqual(first.prior_credit, 50 * 1.0 + 50 * 3.0)
        self.assertAlmostEqual(second.lot_cost, 50.0)
        self.assertAlmostEqual(second.prior_credit, 100 * 3.0)

    def test_fractional_shares_size_whole_calls_only(self):
        result = _run([ShareBlock(151.806, 50.0)], covered=0, calls=[_call(55, 0.30, spot=52.0)], price=52.0)
        self.assertAlmostEqual(result.uncovered_shares, 151.806)
        self.assertEqual(len(result.calls), 1)
        self.assertAlmostEqual(result.unallocated_shares, 51.806)
        self.assertAlmostEqual(result.primary.pick.stock_pnl, 5.0 * 100)

class TestRejectionReasonsMatchTheFilter(unittest.TestCase):
    def test_every_strike_below_the_breakeven(self):
        result = _run_above(calls=[_above(125, 0.55)])
        self.assertEqual(result.status, ccexit.STATUS_NO_QUALIFYING)
        self.assertEqual(result.reason, "Every listed call strike is below the $128.00 Wheel Breakeven.")

    def test_losses_at_the_breakeven_are_named_as_losses(self):
        # Breakeven $134; the $0.005 mid is worth $0.50 a contract, under the $0.65 fee.
        result = _run_loss(calls=[_quote(134, 0.0, 0.01)])
        self.assertEqual(result.status, ccexit.STATUS_NO_QUALIFYING)
        self.assertIn("1 would lose money if assigned", result.reason)

    def test_mixed_rejections_are_counted_separately(self):
        losing = _quote(134, 0.0, 0.01)
        no_iv = CallQuote(135, 2.0, 2.2, None)  # profitable, so the delta check is what fails
        no_quote = CallQuote(150, None, None, 0.4)
        result = _run_loss(calls=[losing, no_iv, no_quote])
        self.assertIn("1 would lose money if assigned", result.reason)
        self.assertIn("1 no bid/ask quote", result.reason)
        self.assertIn("1 no implied volatility, so no delta", result.reason)

    def test_no_strikes_on_the_chain(self):
        result = _run([ShareBlock(100, 135.0)], covered=0, calls=[])
        self.assertEqual(result.reason, "The option chain lists no call strikes.")


class TestTooltipCard(unittest.TestCase):
    def test_statuses(self):
        self.assertEqual(tooltip_card(_run(calls=[_call(140, 0.30)]))["status_label"], "QUALIFIES")
        covered = tooltip_card(_run(covered=400, calls=[_call(140, 0.30)]))
        self.assertEqual((covered["status"], covered["status_label"]), ("info", "ALL SHARES COVERED"))
        self.assertIsNone(tooltip_card(_run([], covered=0)))
        # Missing inputs can't be checked: UNVERIFIED, not a rule failure.
        self.assertEqual(tooltip_card(_run(calls=[_call(140, 0.30)], price=None))["status_label"], "UNVERIFIED")
        self.assertEqual(tooltip_card(_run(chain=False, chain_reason="down"))["status_label"], "UNVERIFIED")
        unknown_cost = _run([ShareBlock(100, 50.0), ShareBlock(100, None)], covered=100, calls=[_call(140, 0.30)])
        self.assertEqual(tooltip_card(unknown_cost)["status_label"], "UNVERIFIED")
        # Fewer than 100 uncovered shares is a rule outcome, not missing data.
        self.assertEqual(tooltip_card(_run([ShareBlock(150, 50.0)], covered=100))["status_label"], "DOES NOT QUALIFY")

    def test_key_numbers_match_the_result(self):
        fees = FeeModel(0.667, "measured", 20.60e-6, "latest sale")
        result = _run([ShareBlock(200, 135.0)], covered=0, calls=[_call(140, 0.30, bid=3.70, ask=3.80)], fees=fees)
        card = tooltip_card(result, "JXN")
        metrics = {m["label"]: m["value"] for m in card["metrics"]}
        # Per contract = mid x 100 - fee = 375 - 0.667. Each call is one contract.
        self.assertAlmostEqual(result.primary.pick.net_premium, 3.75 * 100 - 0.667)
        self.assertEqual(metrics["Net premium / contract"], "$374.33")
        self.assertEqual(metrics["P&L if assigned"], f"${result.primary.pick.projected_assignment_pnl:,.2f}")
        self.assertEqual(metrics["Breakeven strike"], "$135.00")  # underwater: breakeven floor
        self.assertEqual(card["headline"]["value"], "$140.00")
        self.assertEqual(card["headline"]["label"], "Call 1 of 2")
        self.assertEqual(card["ticker"], "JXN")
        self.assertLessEqual(len(card["why"]), 3)

    def test_risk_section_says_the_breakeven_is_a_floor_not_advice(self):
        text = explain(_run(calls=[_call(140, 0.30)]))
        self.assertIn("is a floor on the strike, not advice that selling there is the best move", text)
        self.assertIn("The 100 shares of call 1 are sold at $140.00", text)

class TestExpirationWindowIsVisible(unittest.TestCase):
    def test_outside_the_window_is_flagged(self):
        far = TODAY + timedelta(days=60)
        result = _run([ShareBlock(100, 135.0)], covered=0, calls=[], expiry=far)
        self.assertIs(result.expiry_in_window, False)
        self.assertIn("none listed 30 to 45 days out", explain(result))

    def test_inside_the_window(self):
        self.assertIs(_run(calls=[_call(140, 0.30)]).expiry_in_window, True)


class TestPayloadKeepsTheThreePnlFiguresApart(unittest.TestCase):
    def test_detail_fields(self):
        from wheel.api import _cc_exit_payload

        blocks = [ShareBlock(100, 135.0, prior_credit_per_share=3.39)]
        fees = FeeModel(0.667, "measured", 20.60e-6, "latest sale")
        detail = _cc_exit_payload(_run(blocks, covered=0, calls=[_call(140, 0.30, bid=3.70, ask=3.80)], fees=fees))[
            "cc_to_exit_detail"
        ]
        self.assertEqual(detail["stock_pnl_if_assigned"], 500.0)
        self.assertEqual(detail["prior_option_credit"], 339.0)
        self.assertEqual(detail["sale_fee_if_assigned"], round(140 * 100 * 20.60e-6, 2))
        self.assertEqual(
            detail["projected_assignment_pnl"], round(500.0 + 339.0 + (375.0 - 0.667) - 140 * 100 * 20.60e-6, 2)
        )
        self.assertEqual((detail["option_fee_per_contract"], detail["sale_fee_rate_per_million"]), (0.667, 20.6))
        self.assertIs(detail["expiry_in_window"], True)


class TestMeasuredFeeModel(unittest.TestCase):
    def _fees(self, transactions):
        from wheel.api import Dashboard

        dashboard = Dashboard.__new__(Dashboard)
        dashboard.transactions = transactions
        return Dashboard._cc_exit_fee_model(dashboard)

    def test_latest_sale_rate_and_average_call_fee(self):
        from tests.test_engine import tx
        from wheel.parser import SELL_STOCK, STO

        fees = self._fees(
            [
                tx("2026-01-05", STO, "-XYZ260220C55", -2, 1.00, 198.66, commission=1.30, fees=0.04),
                tx("2026-03-02", SELL_STOCK, "XYZ", -100, 50.0, 4999.0, fees=0.20),
                tx("2026-06-01", SELL_STOCK, "XYZ", -100, 60.0, 5999.0, fees=0.12),
            ]
        )
        self.assertAlmostEqual(fees.option_fee_per_contract, 1.34 / 2)
        self.assertAlmostEqual(fees.sale_fee_rate, 0.12 / 6000.0)
        self.assertIn("Jun 1, 2026", fees.sale_fee_source)

    def test_a_zero_fee_sale_is_stated_not_silent(self):
        from tests.test_engine import tx
        from wheel.parser import SELL_STOCK

        fees = self._fees([tx("2026-06-01", SELL_STOCK, "XYZ", -100, 60.0, 6000.0)])
        self.assertEqual(fees.sale_fee_rate, 0.0)
        self.assertIn("showed no fee, so none is counted", fees.sale_fee_source)

    def test_no_history_uses_the_named_fallbacks(self):
        fees = self._fees([])
        self.assertEqual(fees.option_fee_per_contract, ccexit.OPTION_FEE_PER_CONTRACT)
        self.assertEqual(fees.sale_fee_rate, ccexit.SALE_FEE_RATE_FALLBACK)
        self.assertEqual(fees.sale_fee_source, ccexit.SALE_FEE_FALLBACK_SOURCE)


if __name__ == "__main__":
    unittest.main()
