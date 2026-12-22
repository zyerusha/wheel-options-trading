"""Profit Target: the share price where selling the shares is worth it.

    profit target = round_up_$0.50(max(costs, resistance top) x 1.02)
    minimum exit  = the same without resistance

``costs`` are the cost basis, the breakeven and the wheel breakeven, all
covering the same shares. Resistance is the nearest past price zone where the
stock kept turning down (``pricezones``, through ``ccexit.resistance_context``)
that a daily close hasn't cleared yet. The 2% is applied once, to the highest
of them.

This is the one implementation. ``wheel/api.py`` runs it once per wheel and
every table, card and tooltip copies its result. Using resistance as an input
is specific to Profit Target: for CC TO EXIT it stays context only.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Sequence

from wheel import ccexit, pricezones
from wheel.marketdata import PricePoint

# The same cushion that clears a resistance zone (ccexit.ZONE_CLEARED_CUSHION_PCT).
PROFIT_TARGET_CUSHION_PCT = ccexit.ZONE_CLEARED_CUSHION_PCT



RESISTANCE_LABEL = "resistance"

STATUS_NO_SHARES = "no_shares"
STATUS_UNKNOWN_COST = "unknown_cost"
STATUS_NO_PRICE = "no_price"
STATUS_REACHED = "reached"
UNDERWATER_SOURCE = "minimum exit"
STATUS_PAST_MINIMUM = "past_minimum"
STATUS_LOSING = "losing"
STATUS_ON_THE_WAY = "on_the_way"

TONE_GOOD, TONE_BAD = "good", "bad"

UNKNOWN_COST_EXPLANATION = (
    "No profit target: these shares were bought before your oldest loaded "
    "history file, so what you paid for them is unknown."
)


def with_cushion(price: float) -> float:
    """``price`` plus the 2% cushion, rounded up to the next $0.50."""
    return ccexit.cushioned_price(price, PROFIT_TARGET_CUSHION_PCT)


def cost_inputs(
    cost_basis: float | None, breakeven: float | None, wheel_breakeven: float | None
) -> list[tuple[str, float]]:
    """The known cost figures, labeled as the tables label them."""
    candidates = [("cost basis", cost_basis), ("breakeven", breakeven), ("wheel breakeven", wheel_breakeven)]
    return [(label, price) for label, price in candidates if price is not None]


def minimum_exit(
    cost_basis: float | None, breakeven: float | None, wheel_breakeven: float | None
) -> float | None:
    """The price that clears every known cost by the cushion."""
    inputs = cost_inputs(cost_basis, breakeven, wheel_breakeven)
    floor = max((price for _, price in inputs), default=None)
    return with_cushion(floor) if floor is not None and floor > 0 else None


def breakeven_over_same_shares(
    tracked_breakeven: float | None,
    tracked_shares: float,
    untracked_shares: float,
    untracked_cost: float | None,
    untracked_credit: float,
) -> float | None:
    """The breakeven spread over the shares the cost basis covers.

    ``tracked_breakeven`` covers only shares a loaded file shows being bought.
    The cost basis also counts older shares once the broker's average cost is
    known, so comparing the two raw would let a few tracked shares set the
    target for the whole position. The older shares join at that average cost
    less the option cash they earned."""
    if untracked_shares <= 1e-9 or untracked_cost is None:
        return tracked_breakeven
    tracked = tracked_shares if tracked_breakeven is not None else 0.0
    total = (tracked_breakeven or 0.0) * tracked + (untracked_cost - untracked_credit) * untracked_shares
    return total / (tracked + untracked_shares)


@dataclass(frozen=True)
class Resistance:
    """The past resistance zone still ahead of the price, or why there is none."""

    zone: pricezones.PriceZone | None = None
    reason: str = "No daily price history was available to look for past resistance."
    last_close_day: date | None = None
    # The next meaningful zone above ``zone`` (or above the close when there is
    # no ``zone``), however far away. Information only: it never sets the target.
    next_zone: pricezones.PriceZone | None = None


def nearest_resistance(bars: Sequence[PricePoint], today: date) -> Resistance:
    """The nearest meaningful resistance zone above the price, or why none.

    Only days before ``today`` count: a day still trading would move the
    target around while the market is open. A zone counts until a daily close
    reaches the zone's own target (its top plus the cushion); a close a few
    cents over the top is not yet a break. Distance is measured from the close
    to the zone's bottom edge; a zone the close is inside is distance 0. Among
    zones at the same distance, the strongest wins. No distance limit: once
    the close clears a zone, the next one up becomes the target, so the
    target rises with the stock.
    """
    finished = [bar for bar in bars if bar.day < today]
    if not finished:
        return Resistance()
    last = finished[-1]
    analysis = pricezones.analyze(finished, pricezones.RESISTANCE)
    if analysis.sessions_analyzed < pricezones.MIN_BARS:
        return Resistance(None, "Not enough daily price history to look for past resistance.", last.day)
    ahead = ccexit.zones_ahead(analysis.zones, last.close)
    if not ahead:
        return Resistance(None, "No clear past resistance above the price.", last.day)
    zone = ahead[0][2]
    beyond = [item for item in ahead if item[2].low > zone.high]
    return Resistance(zone, "", last.day, beyond[0][2] if beyond else None)


@dataclass(frozen=True)
class ProfitTarget:
    status: str
    explanation: str | None = None
    target: float | None = None
    minimum_exit: float | None = None
    source: str | None = None  # the input that set the target
    resistance: pricezones.PriceZone | None = None
    tone: str | None = None
    next_step: str | None = None


def calculate_profit_target(
    *,
    holding_shares: bool,
    cost_basis: float | None,
    breakeven: float | None,
    wheel_breakeven: float | None,
    resistance: Resistance,
    current_price: float | None,
    profit_now: float | None,
    cc_exit: ccexit.CcExit | None = None,
    open_call_strikes: Sequence[float] = (),
    breakeven_covers_older_shares: bool = False,
) -> ProfitTarget:
    """``profit_now``: the wheel's P/L at today's prices (``mark_to_market_pl``).
    Below the Wheel Breakeven the wheel is underwater: the target is only the
    minimum exit and resistance is ignored."""
    if not holding_shares:
        return ProfitTarget(STATUS_NO_SHARES)
    costs = cost_inputs(cost_basis, breakeven, wheel_breakeven)
    minimum = minimum_exit(cost_basis, breakeven, wheel_breakeven)
    if minimum is None:
        # Resistance alone can't say what is profitable.
        return ProfitTarget(STATUS_UNKNOWN_COST, UNKNOWN_COST_EXPLANATION)

    if underwater(current_price, wheel_breakeven):
        return _underwater_target(
            minimum, current_price, profit_now, cc_exit, open_call_strikes
        )

    zone = resistance.zone
    inputs = costs + ([(RESISTANCE_LABEL, zone.high)] if zone else [])
    source, highest = max(inputs, key=lambda item: item[1])
    target = with_cushion(highest)
    status, tone = _status(current_price, target, minimum, profit_now)
    next_step = (
        _next_step(cc_exit, open_call_strikes) if status in (STATUS_REACHED, STATUS_PAST_MINIMUM) else None
    )
    explanation = _explanation(
        inputs, source, highest, target, minimum, resistance, current_price, next_step, breakeven_covers_older_shares
    )
    return ProfitTarget(status, explanation, target, minimum, source, zone, tone, next_step)


def underwater(price: float | None, wheel_breakeven: float | None) -> bool:
    """Below the Wheel Breakeven (see wheel/api.py _wheel_breakeven)."""
    return ccexit.price_below_breakeven(price, wheel_breakeven)


def _underwater_target(
    minimum: float,
    price: float | None,
    profit_now: float | None,
    cc_exit: ccexit.CcExit | None,
    open_call_strikes: Sequence[float],
) -> ProfitTarget:
    """The target is the minimum exit, not the breakeven. The normal rule switches to
    a target at or above the minimum exit as soon as the price clears breakeven, so a
    lower breakeven target would move the goal down-then-up at that point. Resistance
    isn't used while underwater."""
    target = minimum
    status, tone = _status(price, target, minimum, profit_now)
    next_step = (
        _next_step(cc_exit, open_call_strikes) if status in (STATUS_REACHED, STATUS_PAST_MINIMUM) else None
    )
    explanation = _underwater_explanation(target, minimum, price, next_step)
    return ProfitTarget(status, explanation, target, minimum, UNDERWATER_SOURCE, None, tone, next_step)


def _status(
    price: float | None, target: float, minimum: float, profit_now: float | None
) -> tuple[str, str | None]:
    """Green only past a cost-clearing price, red only for money actually
    being lost: a target set above today's price is not bad news by itself."""
    losing = profit_now is not None and profit_now < 0
    if price is None:
        return STATUS_NO_PRICE, None
    if price >= minimum:
        return STATUS_REACHED if price >= target else STATUS_PAST_MINIMUM, None if losing else TONE_GOOD
    return (STATUS_LOSING, TONE_BAD) if losing else (STATUS_ON_THE_WAY, None)


def _next_step(cc_exit: ccexit.CcExit | None, open_call_strikes: Sequence[float]) -> str | None:
    """What CC TO EXIT already says to do, in one line; nothing is recomputed."""
    if cc_exit is None:
        return None
    if cc_exit.status == ccexit.STATUS_RECOMMENDED:
        return f"Next step: sell the ${cc_exit.strike:,.2f} call (CC TO EXIT)"
    if cc_exit.status == ccexit.STATUS_ALL_COVERED:
        strikes = ", ".join(f"${strike:,.2f}" for strike in sorted(set(open_call_strikes)))
        return f"Next step: none, calls already sold at {strikes}" if strikes else None
    if cc_exit.status == ccexit.STATUS_NO_QUALIFYING:
        return f"Next step: no call to sell. {cc_exit.reason}"
    return None


def _underwater_explanation(target: float, minimum: float, price: float | None, next_step: str | None) -> str:
    """The hover text when underwater, in the line convention of ``static/tiplayout.js``."""
    lines = [
        "Profit Target = minimum exit while underwater",
        "",
    ]
    if price is not None:
        price = round(price, 2)
        gap = target - price
        lines.append(f"To go: ${gap:,.2f} a share ({gap / price:.2%})")
    lines.append(f"Minimum exit: ${minimum:,.2f}")
    lines.append("")
    if next_step:
        lines.append(next_step)
    lines.append("Underwater: the stock is below the wheel's breakeven, so resistance is ignored.")
    return "\n".join(lines)


def _explanation(
    inputs: Sequence[tuple[str, float]],
    source: str,
    highest: float,
    target: float,
    minimum: float,
    resistance: Resistance,
    price: float | None,
    next_step: str | None,
    breakeven_covers_older_shares: bool,
) -> str:
    """The hover text, in the line convention of ``static/tiplayout.js``."""
    multiplier = 1 + PROFIT_TARGET_CUSHION_PCT / 100
    lines = [
        f"Profit Target = max({', '.join(label for label, _ in inputs)}) × {multiplier:.2f}, rounded up to $0.50",
        f"Highest = max({', '.join(f'${amount:,.2f}' for _, amount in inputs)}) = ${highest:,.2f}",
        f"= ${highest:,.2f} × {multiplier:.2f} = ${target:,.2f}",
        "",
        f"Set by: {source}",
        f"Minimum exit: ${minimum:,.2f}",
    ]
    if price is not None:
        # From the price as displayed, so this matches the Gap to Target cell.
        price = round(price, 2)
        gap = target - price
        lines.append(
            f"{'To go' if gap > 0 else 'Past target by'}: ${abs(gap):,.2f} a share ({abs(gap) / price:.2%})"
        )
        if price >= minimum:
            # Past the minimum exit: the sale clears cost plus the 2% cushion.
            lines.append(f"Past minimum exit: ${minimum:,.2f}, so a sale now is profitable")
    zone = resistance.zone
    if zone is not None:
        last_touch = f"{zone.touch_days[-1]:%b} {zone.touch_days[-1].day}, {zone.touch_days[-1].year}"
        touches = f"{zone.touches} touch{'' if zone.touches == 1 else 'es'}"
        low, high = f"${zone.low:,.2f}", f"${zone.high:,.2f}"
        span = high if low == high else f"{low} to {high}"
        lines.append(f"Resistance zone: {span}, {touches}, last {last_touch}")
    next_zone = resistance.next_zone
    if next_zone is not None:
        # Shown for information only; the target above is unaffected.
        next_span = (
            f"${next_zone.high:,.2f}"
            if next_zone.low == next_zone.high
            else f"${next_zone.low:,.2f} to ${next_zone.high:,.2f}"
        )
        if price is not None and price > 0:
            distance = max(0.0, 100.0 * (next_zone.low - round(price, 2)) / round(price, 2))
            lines.append(f"Next resistance: {next_span}, {distance:.1f}% above the price")
        else:
            lines.append(f"Next resistance: {next_span}")
    lines.append("")
    if next_step:
        lines.append(next_step)
    if zone is None:
        lines.append(f"Based on your costs only. {resistance.reason}")
    if breakeven_covers_older_shares:
        lines.append("Breakeven here also counts the shares bought before your loaded history.")
    lines.append("Minimum exit is the same math without resistance.")
    if zone is not None:
        lines.append("Updates daily. Past resistance doesn't guarantee the price will stop there.")
    return "\n".join(lines)
