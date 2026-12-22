"""Wheel-open days: the PPD and annualized-figure denominator.

Definition under test: a calendar day counts once if at least one wheel cycle
was open on it, with the first and last day both counted. Days with no wheel
open are left out, so a range that starts before the first wheel does not
dilute the rate.
"""

from __future__ import annotations

import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_engine import tx  # noqa: E402
from wheel.engine import build_cycles  # noqa: E402
from wheel.metrics import (  # noqa: E402
    merge_day_intervals,
    open_day_count,
    portfolio_metrics,
    wheel_open_intervals,
)
from wheel.parser import BTO, EXPIRED, STO  # noqa: E402


def _csp_cycle(opened: str, expired: str, symbol: str = "-AVAV261016P30"):
    cycles, _ = build_cycles(
        [
            tx(opened, STO, symbol, -1, 1.0, 100.0, row_id=1),
            tx(expired, EXPIRED, symbol, 1, None, 0.0, row_id=2, as_of=expired),
        ]
    )
    return cycles


class TestMergeDayIntervals(unittest.TestCase):
    def test_overlapping_spans_count_each_day_once(self):
        merged = merge_day_intervals([(date(2026, 9, 1), date(2026, 9, 10)), (date(2026, 9, 5), date(2026, 9, 20))])
        self.assertEqual(merged, [(date(2026, 9, 1), date(2026, 9, 20))])
        self.assertEqual(open_day_count(merged), 20)

    def test_adjacent_spans_merge_without_double_counting_a_day(self):
        # 10 Sep and 11 Sep are consecutive days: one run, 2 + 2 = 4 days, no gap.
        merged = merge_day_intervals([(date(2026, 9, 10), date(2026, 9, 11)), (date(2026, 9, 12), date(2026, 9, 13))])
        self.assertEqual(merged, [(date(2026, 9, 10), date(2026, 9, 13))])
        self.assertEqual(open_day_count(merged), 4)

    def test_a_one_day_gap_is_not_merged(self):
        merged = merge_day_intervals([(date(2026, 9, 1), date(2026, 9, 2)), (date(2026, 9, 4), date(2026, 9, 5))])
        self.assertEqual(len(merged), 2)
        self.assertEqual(open_day_count(merged), 4)

    def test_unsorted_input_is_sorted_first(self):
        merged = merge_day_intervals([(date(2026, 9, 20), date(2026, 9, 22)), (date(2026, 9, 1), date(2026, 9, 2))])
        self.assertEqual(merged, [(date(2026, 9, 1), date(2026, 9, 2)), (date(2026, 9, 20), date(2026, 9, 22))])

    def test_empty_input_is_zero_days(self):
        self.assertEqual(open_day_count(merge_day_intervals([])), 0)

    def test_a_single_day_is_one_day(self):
        self.assertEqual(open_day_count([(date(2026, 9, 14), date(2026, 9, 14))]), 1)


class TestWheelOpenIntervals(unittest.TestCase):
    def test_closed_wheel_counts_both_end_days(self):
        cycles = _csp_cycle("2026-08-25", "2026-09-11")
        intervals = wheel_open_intervals(cycles, date(2026, 12, 21))
        self.assertEqual(intervals, [(date(2026, 8, 25), date(2026, 9, 11))])
        self.assertEqual(open_day_count(intervals), 18)

    def test_open_wheel_runs_to_through(self):
        cycles, _ = build_cycles([tx("2026-09-14", STO, "-AVAV261016P30", -1, 1.0, 100.0, row_id=1)])
        self.assertEqual(
            wheel_open_intervals(cycles, date(2026, 12, 16)),
            [(date(2026, 9, 14), date(2026, 12, 16))],
        )

    def test_since_crops_a_wheel_that_started_before_the_range(self):
        cycles = _csp_cycle("2026-08-25", "2026-09-11")
        intervals = wheel_open_intervals(cycles, date(2026, 12, 21), since=date(2026, 9, 1))
        self.assertEqual(intervals, [(date(2026, 9, 1), date(2026, 9, 11))])
        self.assertEqual(open_day_count(intervals), 11)

    def test_a_range_with_no_wheel_activity_has_no_open_days(self):
        cycles = _csp_cycle("2026-08-25", "2026-09-11")
        self.assertEqual(wheel_open_intervals(cycles, date(2026, 12, 21), since=date(2027, 1, 1)), [])

    def test_through_crops_a_wheel_that_closed_later(self):
        cycles = _csp_cycle("2026-08-25", "2026-09-11")
        self.assertEqual(
            wheel_open_intervals(cycles, date(2026, 9, 5)),
            [(date(2026, 8, 25), date(2026, 9, 5))],
        )

    def test_a_wheel_that_opens_after_through_is_left_out(self):
        cycles, _ = build_cycles([tx("2026-12-01", STO, "-AVAV261218P30", -1, 1.0, 100.0, row_id=1)])
        self.assertEqual(wheel_open_intervals(cycles, date(2026, 11, 30)), [])

    def test_a_lone_directional_trade_is_not_a_wheel(self):
        cycles, _ = build_cycles([tx("2026-09-01", BTO, "-AVAV261016C40", 1, 2.0, -200.0, row_id=1)])
        self.assertEqual(wheel_open_intervals(cycles, date(2026, 9, 30)), [])


class TestPortfolioOpenDays(unittest.TestCase):
    def test_ppd_divides_by_open_days_not_the_calendar_span(self):
        cycles = _csp_cycle("2026-08-25", "2026-09-11")
        result = portfolio_metrics(cycles, date(2026, 12, 21))
        self.assertEqual(result.open_days, 18)
        self.assertEqual(result.days_span, 118)
        self.assertAlmostEqual(result.profit_per_day, 100.0 / 18, places=6)

    def test_ytd_style_range_counts_only_wheel_days_inside_it(self):
        # A wheel open 25 Aug - 11 Sep, viewed as a 1 Sep - 21 Dec range: the 1 Sep
        # to 11 Sep days, not the whole calendar year from the range start.
        cycles = _csp_cycle("2026-08-25", "2026-09-11")
        result = portfolio_metrics(cycles, date(2026, 12, 21), since=date(2026, 9, 1))
        self.assertEqual(result.open_days, 11)
        self.assertAlmostEqual(result.profit_per_day, 100.0 / 11, places=6)

    def test_no_wheel_day_gives_no_ppd_rather_than_zero(self):
        cycles = _csp_cycle("2026-08-25", "2026-09-11")
        result = portfolio_metrics(cycles, date(2026, 12, 21), since=date(2027, 1, 1))
        self.assertEqual(result.open_days, 0)
        self.assertIsNone(result.profit_per_day)
        self.assertIsNone(result.annualized_wheel_roc_pct)

    def test_two_overlapping_wheels_count_shared_days_once(self):
        first = _csp_cycle("2026-09-01", "2026-09-10", symbol="-AVAV260917P30")
        second = _csp_cycle("2026-09-05", "2026-09-20", symbol="-SPCX260925P30")
        result = portfolio_metrics(first + second, date(2026, 9, 30))
        # 1 Sep - 20 Sep, both wheels together: 20 days, not 10 + 16.
        self.assertEqual(result.open_days, 20)


if __name__ == "__main__":
    unittest.main(verbosity=2)
