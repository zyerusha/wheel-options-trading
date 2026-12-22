"""Support holding-risk: is the stock testing a support zone, or has it broken one.

A warning only. It never changes the minimum exit, the profit target or any
strike: those stay cost-based and market-based as before. It flags the Last
Price cell so the holder can see the stock is at a level it has held before.

Rules (completed daily closes only; today's bar is ignored):
- Testing: the latest close is inside a meaningful support zone (low to high).
- Broken: the last ``BREAK_CONFIRM_CLOSES`` closes are all below the zone's low.
  The zone is the nearest meaningful zone whose top was below the close just
  before that run, so one close below a level doesn't count as a break.
- Approaching: the latest close is above a zone, within one zone width of its
  top.
- Otherwise none: no support warning.
Approaching, testing and broken are warnings: they blink the Last Price. Broken
is shown in red.

This is the one implementation. ``wheel/api.py`` runs it once per ticker and
the frontend only displays the result.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Sequence

from wheel import pricezones
from wheel import tooltipcard as tc
from wheel.marketdata import PricePoint

# The same bar as a meaningful resistance zone (ccexit.MIN_RESISTANCE_SCORE).
MEANINGFUL_SUPPORT_SCORE = 40.0
# One close below a level can be a temporary break; two in a row is a break.
BREAK_CONFIRM_CLOSES = 2

STATE_NONE = "none"
STATE_APPROACHING = "approaching"
STATE_TESTING = "testing"
STATE_BROKEN = "broken"
WARNING_STATES = (STATE_APPROACHING, STATE_TESTING, STATE_BROKEN)


@dataclass(frozen=True)
class SupportRisk:
    state: str
    zone: pricezones.PriceZone | None = None


def calculate_support_risk(bars: Sequence[PricePoint], today: date) -> SupportRisk:
    """The support warning for one ticker from its daily history."""
    finished = [bar for bar in bars if bar.day < today]
    if len(finished) < BREAK_CONFIRM_CLOSES + 1:
        return SupportRisk(STATE_NONE)
    analysis = pricezones.analyze(finished, pricezones.SUPPORT)
    zones = [zone for zone in analysis.zones if zone.score >= MEANINGFUL_SUPPORT_SCORE]
    latest_close = finished[-1].close
    run_start = finished[-(BREAK_CONFIRM_CLOSES + 1)].close
    run_closes = [bar.close for bar in finished[-BREAK_CONFIRM_CLOSES:]]

    above_before_run = [zone for zone in zones if zone.high < run_start]
    if above_before_run:
        zone = max(above_before_run, key=lambda item: item.high)
        if all(close < zone.low for close in run_closes):
            return SupportRisk(STATE_BROKEN, zone)

    inside = [zone for zone in zones if zone.low <= latest_close <= zone.high]
    if inside:
        return SupportRisk(STATE_TESTING, max(inside, key=lambda item: item.score))

    width_pct = analysis.zone_width_pct
    below_price = [zone for zone in zones if zone.high < latest_close]
    if below_price and width_pct is not None:
        zone = max(below_price, key=lambda item: item.high)
        distance_pct = 100.0 * (latest_close - zone.high) / latest_close
        if distance_pct <= width_pct:
            return SupportRisk(STATE_APPROACHING, zone)
    return SupportRisk(STATE_NONE)


def support_risk_payload(risk: SupportRisk) -> dict[str, Any]:
    """What the Last Price cell shows: whether it blinks (``warning``), and the
    words for its tooltip. Every ticker gets a tooltip, including "no warning".
    Formatted here so the frontend only displays it."""
    if risk.state == STATE_NONE or risk.zone is None:
        return {"state": STATE_NONE, "warning": False, "text": "No support warning.", "zone": None}
    zone_text = tc.price_range(risk.zone.low, risk.zone.high)
    if risk.state == STATE_BROKEN:
        text = f"Support broken: the stock closed below {tc.money(risk.zone.low)} on two consecutive trading days."
    elif risk.state == STATE_TESTING:
        text = f"Testing support: {zone_text}."
    else:
        text = f"Approaching support: {zone_text}."
    return {
        "state": risk.state,
        "warning": risk.state in WARNING_STATES,
        "text": text,
        "zone": zone_text,
    }
