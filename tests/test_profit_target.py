"""Profit Target, minimum exit and their states (wheel/profittarget.py)."""

import os
import sys
import unittest
from datetime import date, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_resistance import CEILING, bars_through, high_of  # noqa: E402
from tests.test_trade_log import _trade_log, tx  # noqa: E402
from wheel import ccexit, pricezones  # noqa: E402
from wheel import profittarget as pt  # noqa: E402
from wheel.marketdata import PricePoint  # noqa: E402
from wheel.parser import ASSIGNED, BUY_STOCK, STO  # noqa: E402

ZONE_TOP = high_of(151)  # the ceiling fixture's highest touch: 152.81


def _after(bars):
    return bars[-1].day + timedelta(days=1)


def _ceiling_ending_at(close):
    return bars_through(CEILING[:-1] + [(260, close)])


def _target(resistance=pt.Resistance(), price=95.0, profit_now=10.0, **overrides):
    inputs = {"cost_basis": 100.0, "breakeven": 96.0, "wheel_breakeven": 94.0, "holding_shares": True, **overrides}
    return pt.calculate_profit_target(
        resistance=resistance, current_price=price, profit_now=profit_now, **inputs
    )


def _zone(high, *, low=None):
    template = pricezones.analyze(bars_through(CEILING), pricezones.RESISTANCE).zones[0]
    from dataclasses import replace

    return pt.Resistance(replace(template, low=low or high - 2, high=high), "", date(2026, 12, 18))


class TestTarget(unittest.TestCase):
    def test_resistance_above_the_costs_sets_the_target_with_one_cushion(self):
        result = _target(_zone(120.0))
        self.assertEqual((result.target, result.minimum_exit), (122.5, 102.0))  # 122.40 rounded up, 102.00
        self.assertEqual(result.source, "resistance")

    def test_resistance_below_the_costs_changes_nothing(self):
        result = _target(_zone(97.0))
        self.assertEqual((result.target, result.minimum_exit, result.source), (102.0, 102.0, "cost basis"))

    def test_no_resistance_uses_the_costs_and_says_so(self):
        result = _target(pt.Resistance(None, "Not enough daily price history to look for past resistance."))
        self.assertEqual(result.target, result.minimum_exit)
        self.assertIn("Based on your costs only. Not enough daily price history", result.explanation)

    def test_unknown_cost_has_no_target_even_with_resistance(self):
        result = _target(_zone(120.0), cost_basis=None, breakeven=None, wheel_breakeven=None)
        self.assertEqual(result.status, pt.STATUS_UNKNOWN_COST)
        self.assertIsNone(result.target)
        self.assertIn("unknown", result.explanation)

    def test_explanation_names_every_input_and_the_winner(self):
        text = _target(_zone(120.0)).explanation
        self.assertIn("Highest = max($100.00, $96.00, $94.00, $120.00) = $120.00\n= $120.00 × 1.02 = $122.50", text)
        self.assertIn("Set by: resistance", text)
        self.assertIn("Minimum exit: $102.00", text)
        self.assertIn("To go: $27.50 a share (28.95%)", text)


class TestStates(unittest.TestCase):
    def state(self, price, profit_now):
        result = _target(_zone(120.0), price=price, profit_now=profit_now)
        return result.status, result.tone

    def test_each_state(self):
        self.assertEqual(self.state(122.5, 5.0), (pt.STATUS_REACHED, pt.TONE_GOOD))
        self.assertEqual(self.state(102.0, 5.0), (pt.STATUS_PAST_MINIMUM, pt.TONE_GOOD))
        self.assertEqual(self.state(101.99, 5.0), (pt.STATUS_ON_THE_WAY, None))
        self.assertEqual(self.state(101.99, -0.01), (pt.STATUS_LOSING, pt.TONE_BAD))
        self.assertEqual(self.state(101.99, None), (pt.STATUS_ON_THE_WAY, None))
        self.assertEqual(self.state(None, None), (pt.STATUS_NO_PRICE, None))

    def test_a_losing_wheel_is_never_green(self):
        self.assertEqual(self.state(130.0, -1.0), (pt.STATUS_REACHED, None))
        self.assertEqual(self.state(110.0, -1.0), (pt.STATUS_PAST_MINIMUM, None))

    def test_no_shares(self):
        self.assertEqual(_target(holding_shares=False).status, pt.STATUS_NO_SHARES)


class TestNearestResistance(unittest.TestCase):
    def test_the_ceiling_overhead_is_found(self):
        bars = bars_through(CEILING)
        found = pt.nearest_resistance(bars, _after(bars))
        self.assertAlmostEqual(found.zone.high, ZONE_TOP)
        self.assertEqual(found.last_close_day, bars[-1].day)

    def test_a_close_just_over_the_top_is_not_yet_a_break(self):
        cleared_at = pt.with_cushion(ZONE_TOP)  # 156.00
        still = _ceiling_ending_at(cleared_at - 0.5)
        self.assertAlmostEqual(pt.nearest_resistance(still, _after(still)).zone.high, ZONE_TOP)
        broken = _ceiling_ending_at(cleared_at)
        self.assertIsNone(pt.nearest_resistance(broken, _after(broken)).zone)

    def test_the_nearest_zone_wins_over_a_stronger_one_further_up(self):
        # One stall near 160, then three near 150 lower down.
        anchors = [(0, 140), (25, 175), (50, 130), (80, 150), (100, 131), (130, 151), (150, 133), (260, 140)]
        bars = bars_through(anchors)
        self.assertAlmostEqual(pt.nearest_resistance(bars, _after(bars)).zone.high, ZONE_TOP)

    def test_todays_unfinished_bar_is_ignored(self):
        bars = bars_through(CEILING)
        today = _after(bars)
        spike = PricePoint(today, 200.0, high=210.0, low=190.0, volume=1e6)
        self.assertEqual(pt.nearest_resistance(bars + [spike], today), pt.nearest_resistance(bars, today))

    def test_a_distant_zone_is_the_target_with_no_distance_limit(self):
        bars = bars_through(CEILING)
        self.assertAlmostEqual(pt.nearest_resistance(bars, _after(bars)).zone.high, ZONE_TOP)

    def test_missing_or_short_history_gives_a_reason(self):
        self.assertIn("No daily price history", pt.nearest_resistance([], date(2026, 12, 20)).reason)
        few = bars_through([(0, 100), (20, 110)])
        self.assertIn("Not enough daily price history", pt.nearest_resistance(few, _after(few)).reason)


class TestUnderwater(unittest.TestCase):
    """Below the Wheel Breakeven the target is the minimum exit: resistance is ignored.

    Using the minimum exit (not the breakeven) keeps the target from dropping when the
    price clears breakeven and the normal rule takes over."""

    def test_underwater_target_is_the_minimum_exit(self):
        result = _target(_zone(120.0), price=90.0, wheel_breakeven=93.2)
        self.assertEqual(result.target, 102.0)  # cost 100 x 1.02; no resistance
        self.assertEqual(result.minimum_exit, 102.0)
        self.assertEqual(result.source, pt.UNDERWATER_SOURCE)
        self.assertIsNone(result.resistance)

    def test_target_does_not_drop_when_price_clears_breakeven(self):
        underwater = _target(_zone(120.0), price=93.0, wheel_breakeven=93.2)
        above = _target(_zone(120.0), price=93.3, wheel_breakeven=93.2)
        self.assertGreaterEqual(above.target, underwater.target)

    def test_underwater_explanation_says_resistance_is_ignored(self):
        result = _target(_zone(120.0), price=90.0, wheel_breakeven=93.2)
        self.assertIn("Profit Target = minimum exit while underwater", result.explanation)
        self.assertIn("resistance is ignored", result.explanation)
        self.assertNotIn("Resistance zone", result.explanation)

    def test_at_or_above_breakeven_the_normal_rule_applies(self):
        result = _target(_zone(120.0), price=95.0, wheel_breakeven=93.2)
        self.assertEqual(result.target, 122.5)  # resistance 120 x 1.02, rounded up
        self.assertEqual(result.resistance, _zone(120.0).zone)

    def test_unknown_wheel_breakeven_keeps_the_normal_rule(self):
        result = _target(_zone(120.0), price=90.0, wheel_breakeven=None)
        self.assertEqual(result.target, 122.5)

    def test_underwater_never_reports_reached(self):
        result = _target(price=90.0, wheel_breakeven=93.2)
        self.assertNotEqual(result.status, pt.STATUS_REACHED)



class TestPastMinimumExitTooltip(unittest.TestCase):
    def test_past_minimum_is_in_the_tooltip_not_the_status_line(self):
        result = _target(_zone(120.0), price=110.0)  # minimum exit 102.00, target 122.50
        self.assertEqual(result.status, pt.STATUS_PAST_MINIMUM)
        self.assertIn("Past minimum exit: $102.00", result.explanation)

    def test_below_the_minimum_exit_the_tooltip_has_no_past_line(self):
        result = _target(price=95.0)
        self.assertNotIn("Past minimum exit", result.explanation)


class TestNextResistance(unittest.TestCase):
    def test_the_next_zone_above_the_target_zone_is_reported(self):
        near, far = _zone(150.0, low=148.0).zone, _zone(170.0, low=165.0).zone
        analysis = pricezones.ZoneAnalysis(
            side=pricezones.RESISTANCE, sessions_analyzed=252, atr_pct=3.9, zone_width_pct=4.0,
            moving_averages={}, zones=(far, near), history_confidence=1.0, limitations=(),
        )
        bars = bars_through(CEILING)
        with mock.patch.object(pt.pricezones, "analyze", return_value=analysis):
            found = pt.nearest_resistance(bars, _after(bars))
        self.assertEqual(found.zone, near)  # the nearest zone is the target
        self.assertEqual(found.next_zone, far)

    def test_the_next_line_never_moves_the_target(self):
        upper = _zone(160.0).zone
        plain = _target(pt.Resistance())
        with_next = _target(pt.Resistance(None, "No clear past resistance", date(2026, 12, 18), upper))
        self.assertEqual(with_next.target, plain.target)
        self.assertIn("Next resistance: $", with_next.explanation)
        self.assertNotIn("Next resistance", plain.explanation)

    def test_the_next_line_gives_the_distance_from_the_price(self):
        upper = _zone(160.0, low=150.0).zone
        result = _target(pt.Resistance(None, "x", date(2026, 12, 18), upper), price=100.0)
        self.assertIn("Next resistance: $150.00 to $160.00, 50.0% above the price", result.explanation)


class TestBreakevenCoversTheSameShares(unittest.TestCase):
    def test_a_few_tracked_shares_do_not_speak_for_the_position(self):
        # 10 tracked shares at 130, 90 older ones at 90 less $2 of option cash.
        self.assertAlmostEqual(pt.breakeven_over_same_shares(130.0, 10, 90, 90.0, 2.0), 92.2)

    def test_unchanged_without_older_shares_or_their_cost(self):
        self.assertEqual(pt.breakeven_over_same_shares(130.0, 10, 0, None, 0.0), 130.0)
        self.assertEqual(pt.breakeven_over_same_shares(130.0, 10, 90, None, 0.0), 130.0)

    def test_older_shares_alone(self):
        self.assertAlmostEqual(pt.breakeven_over_same_shares(None, 0, 90, 90.0, 2.0), 88.0)


class TestTradeLogWiring(unittest.TestCase):
    ROWS = [
        tx("2025-01-02", STO, "-MU250117P100", -1, 3.0, 300.0, row_id=1),
        tx("2025-01-17", ASSIGNED, "-MU250117P100", 1, None, 0.0, row_id=2, as_of="2025-01-17"),
        tx("2025-01-20", STO, "-MU250221C105", -1, 1.5, 150.0, row_id=3),
    ]

    def wheel(self, resistance=None, rows=None, price=104.0):
        (wheel,) = _trade_log(rows or self.ROWS, prices={"MU": price}, resistance=resistance)["wheels"]
        return wheel

    def test_only_profit_target_reads_the_resistance(self):
        plain, with_zone = self.wheel(), self.wheel({"MU": _zone(120.0)})
        self.assertEqual((plain["profit_target"], with_zone["profit_target"]), (102.0, 122.5))
        for key in plain:
            if key.startswith("cc_to_exit") and key != "cc_to_exit_detail":
                self.assertEqual(plain[key], with_zone[key])
        self.assertEqual(
            [row["running_minimum_exit"] for row in plain["transactions"]],
            [row["running_minimum_exit"] for row in with_zone["transactions"]],
        )
        self.assertEqual(with_zone["transactions"][-1]["running_minimum_exit"], with_zone["minimum_exit"])

    def test_the_next_step_is_cc_to_exits_own(self):
        wheel = self.wheel({"MU": _zone(120.0)})
        self.assertEqual(wheel["cc_to_exit_status"], ccexit.STATUS_ALL_COVERED)
        self.assertEqual(wheel["profit_target_next_step"], "Next step: none, calls already sold at $105.00")

    def test_a_plain_holding_under_100_shares_follows_the_same_rule(self):
        rows = [tx("2025-07-18", BUY_STOCK, "MU", 20, 100.0, -2000.0, row_id=1)]
        self.assertEqual(self.wheel({"MU": _zone(120.0)}, rows)["profit_target"], 122.5)


if __name__ == "__main__":
    unittest.main()
