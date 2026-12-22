"""Support holding-risk: testing and broken states (wheel/supportrisk.py)."""

import os
import sys
import unittest
from datetime import date, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wheel import pricezones  # noqa: E402
from wheel import supportrisk as sr  # noqa: E402
from wheel.marketdata import PricePoint  # noqa: E402

TODAY = date(2026, 12, 21)
ZONE_LOW, ZONE_HIGH = 100.64, 105.5


def _zone(low=ZONE_LOW, high=ZONE_HIGH, score=60.0):
    return pricezones.PriceZone(
        side=pricezones.SUPPORT, low=low, high=high, touch_levels=(high,), touch_days=(date(2026, 6, 30),),
        sessions_since_last_touch=120, avg_reaction_pct=5.0, breaks=0, moving_averages_near=(),
        round_level=None, volume_ratio=None, components={}, score=score,
    )


def _analysis(*zones):
    return pricezones.ZoneAnalysis(
        side=pricezones.SUPPORT, sessions_analyzed=252, atr_pct=3.9, zone_width_pct=5.9,
        moving_averages={}, zones=tuple(zones), history_confidence=1.0, limitations=(),
    )


def _bars(closes, last_day=TODAY - timedelta(days=1)):
    """Ascending daily bars ending on ``last_day`` with the given closes."""
    count = len(closes)
    return [
        PricePoint(last_day - timedelta(days=count - 1 - i), close, high=close + 0.5, low=close - 0.5, volume=1e6)
        for i, close in enumerate(closes)
    ]


def _risk(closes, *zones, bars=None):
    history = bars if bars is not None else _bars(closes)
    with mock.patch.object(sr.pricezones, "analyze", return_value=_analysis(*zones)):
        return sr.calculate_support_risk(history, TODAY)


class TestTesting(unittest.TestCase):
    def test_latest_close_inside_the_zone_is_testing(self):
        risk = _risk([108.0, 106.0, 103.0], _zone())
        self.assertEqual(risk.state, sr.STATE_TESTING)
        self.assertEqual(risk.zone.low, ZONE_LOW)

    def test_latest_close_exactly_on_the_top_still_counts_as_inside(self):
        risk = _risk([108.0, 106.0, ZONE_HIGH], _zone())
        self.assertEqual(risk.state, sr.STATE_TESTING)

    def test_approaching_from_above_is_a_warning_state(self):
        # 108.21 is 2.5% above the top, inside one zone width (5.9%): approaching.
        risk = _risk([104.0, 106.0, 108.21], _zone())
        self.assertEqual(risk.state, sr.STATE_APPROACHING)
        self.assertTrue(sr.support_risk_payload(risk)["warning"])

    def test_far_above_the_zone_is_none(self):
        risk = _risk([104.0, 106.0, 120.0], _zone())
        self.assertEqual(risk.state, sr.STATE_NONE)

    def test_a_weak_zone_is_ignored(self):
        risk = _risk([103.0, 103.0, 103.0], _zone(score=20.0))
        self.assertEqual(risk.state, sr.STATE_NONE)


class TestBroken(unittest.TestCase):
    def test_two_consecutive_closes_below_the_zone_is_broken(self):
        # Price was 107 before the run, then closed 99 and 98, both below 100.64.
        risk = _risk([106.0, 107.0, 99.0, 98.0], _zone())
        self.assertEqual(risk.state, sr.STATE_BROKEN)
        self.assertEqual(risk.zone.low, ZONE_LOW)

    def test_one_close_below_is_not_a_break(self):
        risk = _risk([106.0, 107.0, 99.0, 106.0], _zone())
        self.assertEqual(risk.state, sr.STATE_APPROACHING)  # back above the zone: not broken

    def test_the_latest_close_back_above_the_zone_ends_the_warning(self):
        # Two closes below, then back inside: testing, not broken.
        risk = _risk([106.0, 107.0, 99.0, 98.0, 102.0], _zone())
        self.assertEqual(risk.state, sr.STATE_TESTING)

    def test_a_zone_the_price_never_stood_above_cannot_break(self):
        # Price 2 sessions before the run was already below the zone: nothing was broken.
        risk = _risk([95.0, 96.0, 99.0, 98.0], _zone())
        self.assertEqual(risk.state, sr.STATE_NONE)


class TestHistory(unittest.TestCase):
    def test_todays_unfinished_bar_is_ignored(self):
        closes = [106.0, 107.0, 99.0]
        bars = _bars(closes)
        today_bar = PricePoint(TODAY, 95.0, high=96.0, low=94.0, volume=1e6)
        with_today = _risk(None, _zone(), bars=bars + [today_bar])
        without = _risk(None, _zone(), bars=bars)
        self.assertEqual(with_today.state, without.state)

    def test_too_little_history_gives_no_warning(self):
        self.assertEqual(_risk([99.0, 98.0], _zone()).state, sr.STATE_NONE)


class TestPayload(unittest.TestCase):
    def test_no_warning_still_has_a_tooltip(self):
        payload = sr.support_risk_payload(sr.SupportRisk(sr.STATE_NONE))
        self.assertFalse(payload["warning"])
        self.assertEqual(payload["text"], "No support warning.")

    def test_approaching_has_a_tooltip_and_blinks(self):
        payload = sr.support_risk_payload(sr.SupportRisk(sr.STATE_APPROACHING, _zone()))
        self.assertTrue(payload["warning"])
        self.assertEqual(payload["text"], "Approaching support: $100.64 to $105.50.")

    def test_testing_text_names_the_zone(self):
        payload = sr.support_risk_payload(sr.SupportRisk(sr.STATE_TESTING, _zone()))
        self.assertTrue(payload["warning"])
        self.assertEqual(payload["text"], "Testing support: $100.64 to $105.50.")

    def test_broken_text_names_the_level_and_the_two_closes(self):
        payload = sr.support_risk_payload(sr.SupportRisk(sr.STATE_BROKEN, _zone()))
        self.assertEqual(
            payload["text"], "Support broken: the stock closed below $100.64 on two consecutive trading days."
        )

    def test_no_dash_connectors_in_displayed_text(self):
        for state in (sr.STATE_APPROACHING, sr.STATE_TESTING, sr.STATE_BROKEN):
            text = sr.support_risk_payload(sr.SupportRisk(state, _zone()))["text"]
            self.assertNotIn("–", text)
            self.assertNotIn("—", text)


class TestAccountMerge(unittest.TestCase):
    def test_one_entry_per_ticker_first_account_wins(self):
        from wheel import accounts

        first = {"JXN": {"state": "testing", "warning": True, "text": "a", "zone": "x"}}
        second = {"JXN": {"state": "broken", "warning": True, "text": "b", "zone": "y"}, "ABC": {"warning": False}}
        merged = accounts._combine_support_risk([first, second, None])
        self.assertEqual(merged["JXN"]["text"], "a")
        self.assertIn("ABC", merged)


if __name__ == "__main__":
    unittest.main()
