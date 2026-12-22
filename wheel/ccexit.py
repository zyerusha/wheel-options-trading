"""CC TO EXIT: the covered calls to write against the shares no open call
covers yet. The one implementation every table, card and tooltip reads (via
the Trade Log wheel's ``cc_to_exit`` fields in ``wheel/api.py``); nothing else
computes it.

Pure: no network, no clock. The caller supplies the option chain for one
expiration (``pick_expiration``) and today's date.

Selection, in order:

1. Shares covered = 100 x open short covered-call contracts. Uncovered =
   shares held - covered. None uncovered -> ALL SHARES COVERED.
2. Which shares are uncovered follows the engine's FIFO lot order: open
   calls cover the oldest shares first, so the uncovered ones are the newest.
3. Each full 100 uncovered shares is one call. Call 1 takes the oldest
   uncovered 100 shares, call 2 the next 100, and so on (FIFO, so one call
   can span several lots). Shares left over under 100 get no call.
4. Each call's floor is its breakeven: the cost of its own shares minus the
   option cash those same shares already earned, rounded up to the next $0.50.
   No extra cushion is added.
5. Every call strike on the chain is priced at the mid of bid/ask, less the
   per-contract fee (``FeeModel``), with a Black-Scholes delta from its
   implied volatility (``wheel.optionsmath``; Yahoo carries no Greeks).
6. Rejected for that call: strikes below its breakeven, and strikes whose P&L
   if assigned (stock gain/loss on its 100 shares + net premium - the fee on
   selling them + option cash those same shares already earned) is not positive.
7. Each call's strike is chosen among its qualifying strikes:
   - Underwater (the price is below the WHOLE wheel's Wheel Breakeven): the
     lowest qualifying strike. Resistance is not used. The call's own floor
     (step 4) applies either way.
   - Otherwise, resistance rule (when a meaningful zone sits above the price):
     the qualifying strike closest to the middle of the nearest such zone, if
     one falls inside the zone. The stock must then reach the zone before the
     shares are called, and the middle keeps the zone's upper part as upside.
   - Otherwise, the delta rule: the one with delta closest to 0.30 wins
     (lower strike on a tie). The reason is stated on the card.
   None left -> that call is NO QUALIFYING CC, with the reason. Never a
   fallback to the stock price.
8. Historical resistance (``resistance_context``) is then related to the
   strike already chosen, for the reader. It doesn't select the strike.
9. The whole-position Wheel Breakeven is shown for reference only. It never
   sets a floor, a pick or an assignment check.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Sequence

from wheel import optionsmath, pricezones
from wheel import tooltipcard as tc
from wheel.optionsmath import CALL, bid_ask_mid, black_scholes_greeks

OPTION_MULTIPLIER = 100
# One covered call covers 100 shares (one contract).
CALL_SHARES = OPTION_MULTIPLIER

CC_EXIT_TARGET_DELTA = 0.30
# A resistance zone counts until a daily close clears its top by this much
# (a close just over the top is not yet a break). Profit Target uses the same
# cushion, so both features agree on when a zone is cleared.
ZONE_CLEARED_CUSHION_PCT = 2.0
CC_EXIT_PREFERRED_DELTA_RANGE = (0.25, 0.35)
# Which rule chose the strike (CcExit.pick_rule).
PICK_BY_DELTA = "delta"
PICK_BY_RESISTANCE = "resistance"
PICK_BY_BREAKEVEN = "breakeven"
# Expiration: the listed date closest to the target inside the window, or,
# when nothing is listed inside it, the date closest to the target overall.
CC_EXIT_TARGET_DTE = 35
CC_EXIT_DTE_WINDOW = (30, 45)
# Fidelity's published per-contract options commission: the fee used only
# when an account has never sold a call to measure its own from.
OPTION_FEE_PER_CONTRACT = 0.65
# Fee on a stock sale as a fraction of proceeds, used only when an account
# has never sold stock: $20.60 per $1M, the rate every 2026 assignment sale
# in this user's ledger was charged (the SEC's Section 31 fee).
SALE_FEE_RATE_FALLBACK = 20.60 / 1_000_000
SALE_FEE_FALLBACK_SOURCE = "the 2026 SEC rate; no stock sales in this account to measure"

STATUS_RECOMMENDED = "recommended"
STATUS_ALL_COVERED = "all_covered"
STATUS_NO_QUALIFYING = "no_qualifying"
STATUS_NO_SHARES = "no_shares"

# What every table shows in place of a strike for the non-numeric statuses.
STATUS_LABELS = {
    STATUS_ALL_COVERED: "ALL SHARES COVERED",
    STATUS_NO_QUALIFYING: "NO QUALIFYING CC",
}

_EPS = 1e-9

# ---- historical resistance (context only) ----------------------------------

# A zone has to score this much to count as meaningful: the same bar CSP TO
# ENTER sets for support (cspentry.MIN_SUPPORT_SCORE), so "meaningful" means
# the same on both sides.
MIN_RESISTANCE_SCORE = 40.0
STRONG_RESISTANCE_SCORE = 70.0  # "Strong" at or above, "Moderate" below
# Zones further than this from the strike (% of the strike) say nothing
# useful about it; mirrors CSP TO ENTER's 25% support reach.
MAX_RESISTANCE_DISTANCE_PCT = 25.0
# Usefulness = strength x exp(-(distance / 15%)^2), CSP TO ENTER's support
# relevance curve: a strong zone 3% away beats a weak one touching the strike.
RESISTANCE_DISTANCE_SCALE_PCT = 15.0

ABOVE_ZONE, INSIDE_ZONE, BELOW_ZONE = "above", "inside", "below"  # the strike vs the zone
RELATIONSHIP_LABELS = {
    ABOVE_ZONE: "Above resistance",
    INSIDE_ZONE: "Inside resistance",
    BELOW_ZONE: "Below resistance",
}
NO_RESISTANCE_NEAR = "No significant historical resistance identified near the recommended strike."
RESISTANCE_EXPLAINER = (
    "Historical resistance is based on prior swing highs and repeated price reactions. It can help show "
    "where the stock has previously struggled to move higher, but it does not guarantee that the stock "
    "will stop there."
)


def cushioned_price(price: float, cushion_pct: float) -> float:
    """``price`` plus the cushion, rounded up to the next $0.50."""
    return round(round_up_to_half_dollar(price * (1 + cushion_pct / 100)), 2)


def zones_ahead(
    zones: Sequence[pricezones.PriceZone], price: float
) -> list[tuple[float, float, pricezones.PriceZone]]:
    """Meaningful resistance zones still ahead of ``price``, nearest first, as
    (distance %, -score, zone). Distance runs from the price to the zone's
    bottom edge, as % of the price; 0 when the price is inside the zone. A
    zone whose cushioned top is at or below the price has been cleared and is
    left out. No reach limit here: callers decide how far is too far."""
    ahead = []
    for zone in zones:
        if zone.score < MIN_RESISTANCE_SCORE or cushioned_price(zone.high, ZONE_CLEARED_CUSHION_PCT) <= price:
            continue
        distance = max(0.0, 100.0 * (zone.low - price) / price)
        ahead.append((round(distance, 6), -zone.score, zone))
    return sorted(ahead, key=lambda item: (item[0], item[1]))


def price_below_breakeven(price: float | None, breakeven: float | None) -> bool:
    """True when ``price`` is under ``breakeven``. Unknown on either side is not
    underwater: no breakeven means nothing can be said about it."""
    return price is not None and breakeven is not None and price < breakeven


def round_up_to_half_dollar(value: float) -> float:
    """Up to the next $0.50. Rounding up keeps a minimum a minimum. The
    ``round(..., 4)`` absorbs float noise so an exact $0.50 multiple
    (255.0, 306.0) is not bumped a step higher."""
    return math.ceil(round(value / 0.5, 4)) * 0.5


@dataclass(frozen=True)
class ShareBlock:
    """A run of shares held at one cost, in FIFO order. ``prior_credit_per_share``:
    option cash these shares already earned (``metrics.lot_option_credit``)."""

    shares: float
    cost_per_share: float | None
    prior_credit_per_share: float = 0.0


@dataclass(frozen=True)
class CallQuote:
    strike: float
    bid: float | None
    ask: float | None
    implied_volatility: float | None


@dataclass(frozen=True)
class FeeModel:
    """What a covered call costs in fees, and what selling the shares costs
    if it's assigned. ``*_source``: plain words for the tooltip saying where
    each number came from."""

    option_fee_per_contract: float = OPTION_FEE_PER_CONTRACT
    option_fee_source: str = "Fidelity's $0.65 commission"
    # Fee on the stock sale at assignment, as a fraction of the sale
    # proceeds (Fidelity passes on the SEC's per-dollar fee on sales).
    sale_fee_rate: float = 0.0
    sale_fee_source: str = "not counted"


@dataclass(frozen=True)
class ExitChain:
    """The market inputs for one ticker: the chosen expiration's call quotes,
    or ``calls=None`` with the reason they couldn't be loaded."""

    today: date
    expiry: date | None
    calls: tuple[CallQuote, ...] | None
    unavailable_reason: str | None = None
    # Yahoo's own market time on the chain response, and when this app
    # fetched it; both shown so every display can say how fresh the prices are.
    quotes_as_of: datetime | None = None
    fetched_at: datetime | None = None
    # The ticker's resistance zones from its daily history
    # (``pricezones.analyze(bars, RESISTANCE)``); context only.
    resistance: pricezones.ZoneAnalysis | None = None


@dataclass(frozen=True)
class ResistanceContext:
    """Historical resistance around the recommended strike. ``zone`` is the
    most useful meaningful zone (``None`` with ``reason`` saying why there
    is none); ``below`` / ``at`` / ``above`` are the nearest meaningful zone
    under the strike, around it, and over it."""

    strike: float
    zone: pricezones.PriceZone | None
    relationship: str | None  # ABOVE_ZONE / INSIDE_ZONE / BELOW_ZONE: the strike vs ``zone``
    # Strike to the zone's nearest edge, % of the strike; 0 inside it.
    distance_pct: float | None
    near: bool  # within one zone width of the zone ("just above/below")
    below: pricezones.PriceZone | None
    at: pricezones.PriceZone | None
    above: pricezones.PriceZone | None
    meaningful_zones: int  # zones that scored >= MIN_RESISTANCE_SCORE within reach
    zone_width_pct: float | None
    sessions_analyzed: int
    limitations: tuple[str, ...]
    reason: str  # the one-sentence relationship, or why there is no zone

    @property
    def strength_label(self) -> str | None:
        if self.zone is None:
            return None
        return "Strong" if self.zone.score >= STRONG_RESISTANCE_SCORE else "Moderate"


@dataclass(frozen=True)
class CandidateCall:
    strike: float
    delta: float | None
    mid_premium: float | None  # per share
    net_premium: float | None  # all contracts, after fees
    stock_pnl: float
    sale_fee: float  # fee on selling the shares at this strike if assigned
    projected_assignment_pnl: float | None
    rejected_reason: str | None

    @property
    def qualifies(self) -> bool:
        return self.rejected_reason is None



@dataclass(frozen=True)
class CallPlan:
    """One covered call: the 100 uncovered shares it takes in FIFO order (they
    may span several lots). Its floor, assignment check and strike use only
    those shares and the option cash they earned."""

    number: int  # 1 = the oldest uncovered 100 shares
    status: str  # STATUS_RECOMMENDED or STATUS_NO_QUALIFYING
    reason: str
    lot_cost: float | None = None  # weighted-average cost of these 100 shares
    prior_credit: float = 0.0  # option cash these same shares already earned, in dollars
    breakeven_per_share: float | None = None  # lot cost less that earned cash, per share
    floor: float | None = None  # breakeven rounded up to $0.50: the lowest strike allowed
    # The stock is below the WHEEL's closing-today breakeven: resistance is then not
    # used and the lowest qualifying strike wins. The floor itself stays this lot's.
    underwater: bool = False
    market_data_missing: bool = False
    candidates: tuple[CandidateCall, ...] = ()
    pick: CandidateCall | None = None
    pick_rule: str | None = None
    resistance_zone: pricezones.PriceZone | None = None
    # Why the resistance rule could not be used, when delta chose instead.
    resistance_fallback: str | None = None
    # Historical resistance around the pick (context only); None without a pick.
    resistance: ResistanceContext | None = None

    @property
    def qualifies(self) -> bool:
        return self.status == STATUS_RECOMMENDED

    @property
    def strike(self) -> float | None:
        return self.pick.strike if self.pick else None


@dataclass(frozen=True)
class CcExit:
    status: str
    reason: str
    shares_held: float
    covered_shares: float
    uncovered_shares: float
    expiry: date | None = None
    days_to_expiry: int | None = None
    # One call per full 100 uncovered shares, oldest uncovered shares first.
    calls: tuple[CallPlan, ...] = field(default_factory=tuple)
    # Uncovered shares left over after the full calls (under 100): no call for them.
    unallocated_shares: float = 0.0
    quotes_as_of: datetime | None = None
    fetched_at: datetime | None = None
    calculated_at: datetime | None = None
    fees: FeeModel = FeeModel()
    current_price: float | None = None
    # The calendar date DTE is counted from (the calculation date).
    today: date | None = None
    # True when an input the rules need was unavailable (the price, the
    # shares' cost, a listed expiration, the chain), as opposed to every
    # input loading and no call passing.
    market_data_missing: bool = False
    # Whole-position Wheel Breakeven, for reference only: it never sets a floor,
    # a pick or an assignment check.
    position_breakeven: float | None = None

    @property
    def primary(self) -> CallPlan | None:
        """The call the table cell and the card's headline show: the first call
        that qualifies, otherwise the first call."""
        return next((call for call in self.calls if call.qualifies), self.calls[0] if self.calls else None)

    @property
    def recommended_calls(self) -> tuple[CallPlan, ...]:
        return tuple(call for call in self.calls if call.qualifies)

    @property
    def strike(self) -> float | None:
        return self.primary.strike if self.primary else None

    @property
    def expiry_in_window(self) -> bool | None:
        """Whether the expiration sits inside the 30-45 DTE window. ``False``:
        none was listed there, so the date closest to 35 overall was used."""
        if self.days_to_expiry is None:
            return None
        low, high = CC_EXIT_DTE_WINDOW
        return low <= self.days_to_expiry <= high


def pick_expiration(expirations: Sequence[date], today: date) -> date | None:
    """CC TO EXIT's own expiration pick (its target and window). CSP TO
    ENTER picks separately (``cspentry.pick_expiration``)."""
    return optionsmath.pick_expiration(
        expirations, today, target_dte=CC_EXIT_TARGET_DTE, dte_window=CC_EXIT_DTE_WINDOW
    )


def _take_fifo(blocks: Sequence[ShareBlock], shares: float) -> tuple[list[ShareBlock], list[ShareBlock]]:
    """(the first ``shares`` of ``blocks``, everything after them)."""
    taken: list[ShareBlock] = []
    rest: list[ShareBlock] = []
    left = shares
    for block in blocks:
        if left <= _EPS:
            rest.append(block)
            continue
        take = min(block.shares, left)
        taken.append(ShareBlock(take, block.cost_per_share, block.prior_credit_per_share))
        if block.shares - take > _EPS:
            rest.append(ShareBlock(block.shares - take, block.cost_per_share, block.prior_credit_per_share))
        left -= take
    return taken, rest


def _evaluate(
    quote: CallQuote,
    *,
    lot_cost: float,
    prior_credit: float,
    floor: float,
    spot: float,
    days_to_expiry: int,
    risk_free_rate: float,
    fees: FeeModel,
) -> CandidateCall:
    """One strike for one call: one contract over its 100 shares."""
    stock_pnl = (quote.strike - lot_cost) * CALL_SHARES
    sale_fee = quote.strike * CALL_SHARES * fees.sale_fee_rate
    mid = bid_ask_mid(quote.bid, quote.ask)
    greeks = black_scholes_greeks(
        spot=spot,
        strike=quote.strike,
        days_to_expiry=days_to_expiry,
        implied_volatility=quote.implied_volatility,
        right=CALL,
        risk_free_rate=risk_free_rate,
    )
    delta = greeks.delta if greeks else None
    net_premium = mid * OPTION_MULTIPLIER - fees.option_fee_per_contract if mid is not None else None
    projected = stock_pnl + net_premium - sale_fee + prior_credit if net_premium is not None else None

    reason = None
    if quote.strike < floor - _EPS:
        reason = f"below the ${floor:.2f} breakeven"
    elif mid is None:
        reason = "no bid/ask quote"
    elif projected <= 0:
        reason = f"would lose ${-projected:,.2f} if assigned"
    elif delta is None:
        reason = "no implied volatility, so no delta"
    return CandidateCall(quote.strike, delta, mid, net_premium, stock_pnl, sale_fee, projected, reason)


def _no_candidate_reason(candidates: Sequence[CandidateCall], floor: float) -> str:
    """Names the check that actually rejected the strikes, so the reason
    matches the filter: all below the breakeven, or the commonest rejections
    among the strikes at or above it."""
    if not candidates:
        return "The option chain lists no call strikes."
    eligible = [c for c in candidates if c.strike >= floor - _EPS]
    if not eligible:
        return f"Every listed call strike is below the ${floor:.2f} breakeven."
    counts: dict[str, int] = {}
    for candidate in eligible:
        # Group the per-strike dollar figure out of "would lose $x if assigned".
        why = candidate.rejected_reason
        key = "would lose money if assigned" if why.startswith("would lose") else why
        counts[key] = counts.get(key, 0) + 1
    detail = "; ".join(f"{n} {why}" for why, n in sorted(counts.items(), key=lambda item: (-item[1], item[0])))
    return f"No call at or above the ${floor:.2f} breakeven passes every check ({detail})."


def _strike_vs_zone(strike: float, zone: pricezones.PriceZone) -> tuple[str, float]:
    """(where the strike sits relative to ``zone``, its distance from the
    zone's nearest edge as % of the strike; 0 inside)."""
    if strike > zone.high + _EPS:
        return ABOVE_ZONE, 100.0 * (strike - zone.high) / strike
    if strike < zone.low - _EPS:
        return BELOW_ZONE, 100.0 * (zone.low - strike) / strike
    return INSIDE_ZONE, 0.0


def _resistance_sentence(strike: float, zone: pricezones.PriceZone, relationship: str, near: bool) -> str:
    where = f"the {tc.price_range(zone.low, zone.high)} resistance zone"
    if relationship == INSIDE_ZONE:
        return f"Recommended {_money(strike)} falls inside {where}."
    side = "above" if relationship == ABOVE_ZONE else "below"
    return f"Recommended {_money(strike)} is {'just ' if near else ''}{side} {where}."


def resistance_context(
    analysis: pricezones.ZoneAnalysis | None, strike: float, current_price: float | None
) -> ResistanceContext:
    """Historical resistance around ``strike``, for context only.

    Meaningful zones score at least ``MIN_RESISTANCE_SCORE``, still sit
    overhead (their top is above the current price; a zone the price is
    already above has broken) and lie within ``MAX_RESISTANCE_DISTANCE_PCT``
    of the strike. Of the nearest one under the strike, the one around it
    and the nearest one over it, the most useful is the best on strength x
    distance decay (CSP TO ENTER's support relevance), a tie going to the
    zone around the strike, then the nearer one."""
    empty = {
        "strike": strike, "zone": None, "relationship": None, "distance_pct": None, "near": False,
        "below": None, "at": None, "above": None, "meaningful_zones": 0,
        "zone_width_pct": analysis.zone_width_pct if analysis else None,
        "sessions_analyzed": analysis.sessions_analyzed if analysis else 0,
        "limitations": analysis.limitations if analysis else (),
    }
    if analysis is None:
        return ResistanceContext(**empty, reason="No daily price history was available to look for resistance.")
    if analysis.sessions_analyzed < pricezones.MIN_BARS:
        return ResistanceContext(**empty, reason="Not enough daily price history to find resistance.")
    if not analysis.zones:
        return ResistanceContext(
            **empty, reason=f"No swing highs with a real pullback in the last {analysis.sessions_analyzed} sessions."
        )

    placed = []
    for zone in analysis.zones:
        if zone.score < MIN_RESISTANCE_SCORE:
            continue
        if current_price is not None and zone.high <= current_price:
            continue
        relationship, distance = _strike_vs_zone(strike, zone)
        if distance <= MAX_RESISTANCE_DISTANCE_PCT + _EPS:
            placed.append((zone, relationship, distance))
    if not placed:
        return ResistanceContext(**empty, reason=NO_RESISTANCE_NEAR)

    def nearest(relationship: str) -> tuple | None:
        options = [item for item in placed if item[1] == relationship]
        # Nearest first; among zones the strike sits inside, the strongest.
        return min(options, key=lambda item: (round(item[2], 6), -item[0].score), default=None)

    under, around, over = nearest(ABOVE_ZONE), nearest(INSIDE_ZONE), nearest(BELOW_ZONE)

    def usefulness(item: tuple) -> tuple:
        zone, relationship, distance = item
        relevance = zone.score * math.exp(-((distance / RESISTANCE_DISTANCE_SCALE_PCT) ** 2))
        return (round(relevance, 6), relationship == INSIDE_ZONE, -round(distance, 6))

    zone, relationship, distance = max((item for item in (under, around, over) if item), key=usefulness)
    near = analysis.zone_width_pct is not None and distance <= analysis.zone_width_pct + _EPS
    return ResistanceContext(
        **{
            **empty,
            "zone": zone,
            "relationship": relationship,
            "distance_pct": distance,
            "near": near,
            "below": under[0] if under else None,
            "at": around[0] if around else None,
            "above": over[0] if over else None,
            "meaningful_zones": len(placed),
        },
        reason=_resistance_sentence(strike, zone, relationship, near),
    )


# ---- per-strike resistance guidance (advice only) ---------------------------

GUIDE_BELOW, GUIDE_INSIDE, GUIDE_JUST_ABOVE, GUIDE_WELL_ABOVE, GUIDE_NONE = (
    "below", "inside", "just_above", "well_above", "none",
)
# Short column text, then the bold lead-in of the advice line.
GUIDANCE_LABELS = {
    GUIDE_BELOW: ("Below", "Below resistance"),
    GUIDE_INSIDE: ("Inside", "Inside resistance"),
    GUIDE_JUST_ABOVE: ("Just above", "Just above resistance"),
    GUIDE_WELL_ABOVE: ("Well above", "Well above resistance"),
    GUIDE_NONE: ("None found", "No resistance found"),
}


StrikeGuidance = pricezones.StrikeGuidance


def strike_guidance(context: ResistanceContext | None, strike: float) -> StrikeGuidance | None:
    """Where one *qualifying* strike sits against the resistance zone CC TO
    EXIT already reported (``context.zone``); ``None`` without a context.
    Same classification as the context: above / inside / below the zone,
    "just" above when within one zone width of its top (the ATR-based width
    the zones are built with), "well" above past that. The sentence describes
    what the strike means for the shares; it never suggests another strike,
    and never rejects, moves or re-ranks one."""
    if context is None:
        return None
    zone = context.zone

    def make(position: str, text: str) -> StrikeGuidance:
        label, title = GUIDANCE_LABELS[position]
        return StrikeGuidance(strike, position, label, title, text)

    if zone is None:
        return make(GUIDE_NONE, "Decide using delta, profitability and the breakeven.")
    relationship, distance = _strike_vs_zone(strike, zone)
    if relationship == BELOW_ZONE:
        return make(GUIDE_BELOW, "Caps your upside before the stock reaches resistance.")
    if relationship == INSIDE_ZONE:
        return make(GUIDE_INSIDE, "Your shares would be called away while the stock is inside resistance.")
    if context.zone_width_pct is not None and distance <= context.zone_width_pct + _EPS:
        return make(GUIDE_JUST_ABOVE, "Gives the stock room to move through resistance before your shares are called away.")
    return make(GUIDE_WELL_ABOVE, "The stock would have to clear resistance before your shares are called away.")


def _allocate_calls(uncovered_blocks: Sequence[ShareBlock]) -> tuple[list[list[ShareBlock]], list[ShareBlock]]:
    """One call per full 100 uncovered shares, FIFO: call 1 takes the oldest
    uncovered shares, which may span lots. Returns (each call's blocks, the
    shares left over under 100)."""
    calls: list[list[ShareBlock]] = []
    remaining = list(uncovered_blocks)
    while sum(block.shares for block in remaining) >= CALL_SHARES - _EPS:
        taken, remaining = _take_fifo(remaining, CALL_SHARES)
        calls.append(taken)
    return calls, remaining


def _plan_call(
    number: int,
    blocks: Sequence[ShareBlock],
    *,
    current_price: float | None,
    expiry: date | None,
    days_to_expiry: int | None,
    calls: Sequence[CallQuote] | None,
    chain_unavailable_reason: str | None,
    risk_free_rate: float,
    fees: FeeModel,
    resistance: pricezones.ZoneAnalysis | None,
    wheel_underwater: bool,
) -> CallPlan:
    """One call's floor, checks and strike, from its own 100 FIFO shares."""
    if any(block.cost_per_share is None for block in blocks):
        return CallPlan(
            number,
            STATUS_NO_QUALIFYING,
            "What you paid for these shares isn't on file, so no strike can be checked for a loss.",
            market_data_missing=True,
        )
    shares = sum(block.shares for block in blocks)
    lot_cost = sum(block.shares * block.cost_per_share for block in blocks) / shares
    prior_credit = sum(block.shares * block.prior_credit_per_share for block in blocks)
    # What these shares have earned back per share is part of their breakeven,
    # the same netting the Breakeven column uses for this lot.
    breakeven = lot_cost - prior_credit / shares
    floor = round_up_to_half_dollar(breakeven)
    underwater = wheel_underwater
    known = {
        "number": number,
        "lot_cost": lot_cost,
        "prior_credit": prior_credit,
        "breakeven_per_share": breakeven,
        "floor": floor,
        "underwater": underwater,
    }

    if current_price is None:
        return CallPlan(
            status=STATUS_NO_QUALIFYING,
            reason="No current stock price, so delta can't be worked out.",
            market_data_missing=True,
            **known,
        )
    if expiry is None:
        return CallPlan(
            status=STATUS_NO_QUALIFYING,
            reason=chain_unavailable_reason or "No listed option expiration to check.",
            market_data_missing=True,
            **known,
        )
    if calls is None:
        return CallPlan(
            status=STATUS_NO_QUALIFYING,
            reason=chain_unavailable_reason or "Option prices couldn't be loaded.",
            market_data_missing=True,
            **known,
        )

    candidates = tuple(
        _evaluate(
            quote,
            lot_cost=lot_cost,
            prior_credit=prior_credit,
            floor=floor,
            spot=current_price,
            days_to_expiry=days_to_expiry,
            risk_free_rate=risk_free_rate,
            fees=fees,
        )
        for quote in sorted(calls, key=lambda q: q.strike)
    )
    qualifying = [c for c in candidates if c.qualifies]
    if not qualifying:
        return CallPlan(
            status=STATUS_NO_QUALIFYING,
            reason=_no_candidate_reason(candidates, floor),
            candidates=candidates,
            **known,
        )
    pick, pick_rule, zone, fallback = _choose_pick(qualifying, resistance, current_price, underwater)
    return CallPlan(
        status=STATUS_RECOMMENDED,
        reason=_pick_summary(pick_rule),
        candidates=candidates,
        pick=pick,
        pick_rule=pick_rule,
        resistance_zone=zone,
        resistance_fallback=fallback,
        # Worked out only after the pick is final: context, never a selection input.
        resistance=resistance_context(resistance, pick.strike, current_price),
        **known,
    )


def calculate_cc_to_exit(
    *,
    share_blocks: Sequence[ShareBlock],
    covered_shares: float,
    current_price: float | None,
    expiry: date | None,
    today: date,
    calls: Sequence[CallQuote] | None,
    chain_unavailable_reason: str | None = None,
    risk_free_rate: float = 0.0,
    quotes_as_of: datetime | None = None,
    fetched_at: datetime | None = None,
    calculated_at: datetime | None = None,
    fees: FeeModel = FeeModel(),
    resistance: pricezones.ZoneAnalysis | None = None,
    position_breakeven: float | None = None,
) -> CcExit:
    """``position_breakeven``: the whole wheel's Wheel Breakeven. It decides only
    whether resistance is used (the stock below it means underwater); each call's
    floor stays its own lot's breakeven.
    ``share_blocks``: every share held, oldest first. ``calls``: the call
    side of the chain for ``expiry``; ``None`` when it couldn't be loaded
    (``chain_unavailable_reason`` says why). ``quotes_as_of`` / ``fetched_at``
    / ``calculated_at`` are carried onto the result unchanged, so every
    display of it can show the same snapshot and calculation time."""
    stamps = {
        "quotes_as_of": quotes_as_of,
        "fetched_at": fetched_at,
        "calculated_at": calculated_at,
        "fees": fees,
        "current_price": current_price,
        "today": today,
    }
    shares_held = sum(block.shares for block in share_blocks)
    if shares_held <= _EPS:
        return CcExit(STATUS_NO_SHARES, "No shares held.", 0.0, covered_shares, 0.0, **stamps)
    uncovered_shares = shares_held - covered_shares
    base = {
        "shares_held": shares_held,
        "covered_shares": covered_shares,
        "uncovered_shares": max(uncovered_shares, 0.0),
        "position_breakeven": position_breakeven,
        **stamps,
    }
    if uncovered_shares <= _EPS:
        return CcExit(STATUS_ALL_COVERED, "Every share already has an open call against it.", **base)
    if int((uncovered_shares + 1e-6) // OPTION_MULTIPLIER) < 1:
        return CcExit(
            STATUS_NO_QUALIFYING,
            f"Only {uncovered_shares:g} uncovered shares; one call needs 100.",
            **base,
        )

    _, uncovered_blocks = _take_fifo(share_blocks, covered_shares)
    call_blocks, leftover_blocks = _allocate_calls(uncovered_blocks)
    days_to_expiry = (expiry - today).days if expiry is not None else None
    plans = tuple(
        _plan_call(
            number,
            blocks,
            current_price=current_price,
            expiry=expiry,
            days_to_expiry=days_to_expiry,
            calls=calls,
            chain_unavailable_reason=chain_unavailable_reason,
            risk_free_rate=risk_free_rate,
            fees=fees,
            resistance=resistance,
            wheel_underwater=price_below_breakeven(current_price, position_breakeven),
        )
        for number, blocks in enumerate(call_blocks, start=1)
    )
    result = {
        **base,
        "expiry": expiry,
        "days_to_expiry": days_to_expiry,
        "calls": plans,
        "unallocated_shares": sum(block.shares for block in leftover_blocks),
        "market_data_missing": any(plan.market_data_missing for plan in plans),
    }
    recommended = [plan for plan in plans if plan.qualifies]
    if recommended:
        return CcExit(STATUS_RECOMMENDED, recommended[0].reason, **result)
    reason = plans[0].reason if len(plans) == 1 else f"None of the {len(plans)} calls qualifies."
    return CcExit(STATUS_NO_QUALIFYING, reason, **result)


def _choose_pick(
    qualifying: Sequence[CandidateCall],
    resistance: pricezones.ZoneAnalysis | None,
    current_price: float,
    underwater: bool = False,
) -> tuple[CandidateCall, str, pricezones.PriceZone | None, str | None]:
    """(pick, rule, zone, fallback reason). Underwater, the pick is the lowest
    qualifying strike, the one nearest breakeven from above; resistance isn't
    used then. Otherwise the resistance rule uses the nearest meaningful zone
    above the price; if no qualifying strike sits inside it, the delta rule
    decides and the reason says why."""
    if underwater:
        return min(qualifying, key=lambda c: c.strike), PICK_BY_BREAKEVEN, None, None
    delta_pick = _delta_pick(qualifying)
    ahead = zones_ahead(resistance.zones, current_price) if resistance is not None else []
    if not ahead:
        # Nothing to fall back from: no zone above the price is simply the delta rule.
        return delta_pick, PICK_BY_DELTA, None, None
    zone = ahead[0][2]
    inside = [c for c in qualifying if zone.low - _EPS <= c.strike <= zone.high + _EPS]
    if not inside:
        fallback = f"No qualifying strike sits inside the {tc.price_range(zone.low, zone.high)} resistance zone"
        return delta_pick, PICK_BY_DELTA, zone, fallback
    midpoint = (zone.low + zone.high) / 2
    # Distance compared at 4 decimals (float noise); a tie goes to the lower strike.
    pick = min(inside, key=lambda c: (round(abs(c.strike - midpoint), 4), c.strike))
    return pick, PICK_BY_RESISTANCE, zone, None


def _delta_pick(qualifying: Sequence[CandidateCall]) -> CandidateCall:
    # Distance compared at 4 decimals so float noise can't break a genuine
    # tie; a tie goes to the lower strike (more premium, same delta gap).
    return min(qualifying, key=lambda c: (round(abs(c.delta - CC_EXIT_TARGET_DELTA), 4), c.strike))


def _pick_summary(pick_rule: str) -> str:
    if pick_rule == PICK_BY_BREAKEVEN:
        return "Lowest qualifying strike at or above breakeven."
    if pick_rule == PICK_BY_RESISTANCE:
        return "Qualifying strike closest to the middle of the resistance zone."
    return "Qualifying strike closest to the target delta."


def _shares(value: float) -> str:
    return tc.shares(value)


def _money(value: float) -> str:
    return tc.money(value)


# ---- tooltip card ----------------------------------------------------------

STRATEGY = "CC TO EXIT"
FIFO_NOTE = (
    "Open calls cover your oldest shares first (FIFO, also Fidelity's default for stocks). Each call of "
    "100 shares takes the oldest shares no open call covers yet."
)


def card_status(result: CcExit) -> str:
    if result.status == STATUS_RECOMMENDED:
        return tc.STATUS_QUALIFIES
    if result.status == STATUS_ALL_COVERED:
        return tc.STATUS_INFO
    return tc.STATUS_UNVERIFIED if result.market_data_missing else tc.STATUS_DOES_NOT_QUALIFY


def _contracts_text() -> str:
    return f"1 contract, {_shares(CALL_SHARES)} shares"


def _why(call: CallPlan) -> list[str]:
    pick = call.pick
    lines = [f"{_money(pick.strike)} is at or above the {_money(call.floor)} breakeven."]
    if call.pick_rule == PICK_BY_BREAKEVEN:
        lines.append(f"{_money(pick.strike)} is the lowest qualifying strike at or above your breakeven.")
    elif call.pick_rule == PICK_BY_RESISTANCE:
        zone = call.resistance_zone
        lines.append(
            f"{_money(pick.strike)} is the qualifying strike closest to the middle of the "
            f"{tc.price_range(zone.low, zone.high)} resistance zone."
        )
    elif call.resistance_fallback:
        # One sentence, not two: the card allows three reasons.
        lines.append(
            f"{call.resistance_fallback}, so the strike is the one closest to the "
            f"{CC_EXIT_TARGET_DELTA:.2f} delta target{_band_note(pick)}."
        )
    else:
        lines.append(_delta_line(pick))
    lines.append(f"P&L if assigned is {_money(pick.projected_assignment_pnl)}, above zero as required.")
    return lines


def _delta_line(pick: CandidateCall) -> str:
    return f"Delta {pick.delta:.2f} is the qualifying strike closest to the {CC_EXIT_TARGET_DELTA:.2f} target{_band_note(pick)}."


def _band_note(pick: CandidateCall) -> str:
    """Whether the pick's delta is inside the preferred range, in words."""
    low, high = CC_EXIT_PREFERRED_DELTA_RANGE
    if low <= pick.delta <= high:
        return f", inside the preferred {low:.2f} to {high:.2f} range"
    return f"; no qualifying strike lands inside the preferred {low:.2f} to {high:.2f} range"


def candidate_guidance(call: CallPlan, candidate: CandidateCall) -> StrikeGuidance | None:
    """Resistance position for one listed strike: qualifying strikes only (a
    rejected one keeps its rejection reason)."""
    if not candidate.qualifies:
        return None
    return strike_guidance(call.resistance, candidate.strike)


def _not_picked_reason(call: CallPlan) -> str:
    if call.pick_rule == PICK_BY_BREAKEVEN:
        return "Above the lowest strike at or above breakeven"
    if call.pick_rule == PICK_BY_RESISTANCE:
        return "Further from the middle of the resistance zone"
    return f"Delta further from the {CC_EXIT_TARGET_DELTA:.2f} target"


def _nearby_candidates(call: CallPlan) -> list[CandidateCall]:
    """The strikes worth showing: the last one rejected for the breakeven,
    then up to three from the breakeven upward, always including the pick."""
    floor = call.floor or 0
    below = [c for c in call.candidates if c.strike < floor - _EPS]
    above = [c for c in call.candidates if c not in below]
    shown = below[-1:] + above[:3]
    if call.pick and call.pick not in shown:
        shown.append(call.pick)
    return shown


def _strike_table(call: CallPlan) -> dict | None:
    # The Resistance column appears whenever resistance was looked at (a
    # strike was recommended); its advice takes the row's one-sentence line.
    with_guidance = call.resistance is not None
    rows = []
    for candidate in _nearby_candidates(call):
        picked = candidate is call.pick
        guidance = candidate_guidance(call, candidate) if with_guidance else None
        reason_label = None
        if guidance is not None:
            reason_label, reason = guidance.title, guidance.text
        elif picked:
            reason = None
        elif candidate.qualifies:
            reason = _not_picked_reason(call)
        else:
            reason = candidate.rejected_reason[:1].upper() + candidate.rejected_reason[1:]
        meets_floor = candidate.strike >= (call.floor or 0) - _EPS
        cells = [
            _money(candidate.strike),
            tc.delta(candidate.delta),
            _money(candidate.mid_premium) if candidate.mid_premium is not None else "Unavailable",
            _money(candidate.projected_assignment_pnl) if candidate.projected_assignment_pnl is not None else "Unavailable",
            "PASS" if meets_floor else "FAIL",
        ]
        if with_guidance:
            cells.append(guidance.label if guidance else "-")
        rows.append(
            tc.table_row(
                cells, picked=picked, qualifies=candidate.qualifies, reason=reason, reason_label=reason_label
            )
        )
    columns = ["Strike", "Delta", "Premium", "P&L if assigned", "Breakeven"]
    numeric = [True, True, True, True, False]
    if with_guidance:
        columns.append("Resistance")
        numeric.append(False)
    return tc.table(columns, numeric, rows)


def _every_call_section(result: CcExit) -> dict:
    """One row per call, so a multi-call position shows each call's own result."""
    rows = []
    for call in result.calls:
        if call.qualifies:
            cells = [f"Call {call.number}", _money(call.floor), _money(call.pick.strike), _money(call.pick.projected_assignment_pnl)]
        else:
            cells = [f"Call {call.number}", _money(call.floor) if call.floor is not None else "Unavailable", "-", "-"]
        rows.append(tc.table_row(cells, picked=call is result.primary, qualifies=call.qualifies, reason=None if call.qualifies else call.reason))
    return tc.section(
        "Every call",
        table=tc.table(["Call", "Breakeven", "Strike", "P&L if assigned"], [False, True, True, True], rows),
        open_=True,
    )


def _allocation_section(result: CcExit, call: CallPlan | None) -> dict | None:
    rows = [
        ("Shares held", _shares(result.shares_held)),
        ("Covered by open calls", _shares(result.covered_shares)),
        ("Uncovered", _shares(result.uncovered_shares)),
    ]
    if call is not None:
        rows.append(("This call covers", f"{_shares(CALL_SHARES)} shares, call {call.number} of {len(result.calls)}"))
        if call.lot_cost is not None:
            rows.append(("Cost of those shares", f"{_money(call.lot_cost)} a share"))
    if result.unallocated_shares > _EPS:
        rows.append(("Left without a call", f"{_shares(result.unallocated_shares)} shares, under 100"))
    return tc.section("Share allocation", rows=rows, notes=[FIFO_NOTE])


def _pnl_section(result: CcExit, call: CallPlan | None) -> dict | None:
    pick = call.pick if call is not None else None
    if pick is None:
        return None
    fees = result.fees
    rows = [
        (
            "Stock P&L at the strike",
            f"({_money(pick.strike)} - {_money(call.lot_cost)}) × {_shares(CALL_SHARES)} = {_money(pick.stock_pnl)}",
        ),
        ("New call premium", f"{_money(pick.net_premium)} after fees, one contract"),
        ("Sale fee if assigned", f"- {_money(pick.sale_fee)}"),
        ("Earlier premium on these shares", _money(call.prior_credit)),
        ("P&L if assigned", _money(pick.projected_assignment_pnl)),
    ]
    notes = [
        f"Premium is the bid/ask midpoint less ${fees.option_fee_per_contract:.2f} per contract "
        f"({fees.option_fee_source}).",
        f"Sale fee = strike × shares × ${fees.sale_fee_rate * 1_000_000:.2f} per $1M sold ({fees.sale_fee_source}); "
        "per-trade rounding and per-share charges aren't modeled.",
        "Earlier premium is only the option cash these same shares already earned.",
    ]
    return tc.section("P&L if assigned, step by step", rows=rows, notes=notes)


def _calculation_section(result: CcExit, call: CallPlan | None) -> dict | None:
    rows: list[tuple[str, str]] = []
    if call is not None and call.breakeven_per_share is not None:
        rows.append(
            (
                "Assignment breakeven (covered shares)",
                f"{_money(call.lot_cost)} cost - {_money(call.lot_cost - call.breakeven_per_share)} "
                f"earlier premium a share = {_money(call.breakeven_per_share)}",
            )
        )
    if result.position_breakeven is not None:
        rows.append(
            (
                "Position breakeven (all shares)",
                f"{_money(result.position_breakeven)}. If the stock is below it, resistance is not used for the strike.",
            )
        )
    if call is not None and call.floor is not None:
        rows.append(("Strike floor", f"Breakeven, rounded up to {_money(call.floor)}"))
    if result.expiry is not None and result.days_to_expiry is not None:
        low_dte, high_dte = CC_EXIT_DTE_WINDOW
        rule = (
            f"closest to {CC_EXIT_TARGET_DTE} inside {low_dte} to {high_dte}"
            if result.expiry_in_window
            else f"none listed {low_dte} to {high_dte} days out, so the closest to {CC_EXIT_TARGET_DTE}"
        )
        rows.append(
            ("DTE", f"{result.days_to_expiry} calendar days, {tc.day(result.today)} to {tc.day(result.expiry)} ({rule})")
        )
    if call is not None and call.pick is not None:
        rows.append(("Strike rule", _strike_rule_text(call)))
        rows.append(
            (
                "Net premium / contract",
                f"{_money(call.pick.mid_premium)} × 100 - ${result.fees.option_fee_per_contract:.2f} = "
                f"{_money(call.pick.net_premium)}",
            )
        )
    rows += [
        ("Prices as of", tc.when(result.quotes_as_of)),
        ("Fetched", tc.when(result.fetched_at)),
        ("Calculated", tc.when(result.calculated_at)),
    ]
    return tc.section("Calculation details", rows=rows)


def _strike_rule_text(call: CallPlan) -> str:
    if call.pick_rule == PICK_BY_BREAKEVEN:
        return "lowest qualifying strike at or above breakeven"
    if call.pick_rule == PICK_BY_RESISTANCE:
        zone = call.resistance_zone
        return f"closest to the middle of the {tc.price_range(zone.low, zone.high)} resistance zone"
    low, high = CC_EXIT_PREFERRED_DELTA_RANGE
    return f"delta closest to {CC_EXIT_TARGET_DELTA:.2f}; preferred {low:.2f} to {high:.2f}"


def _zone_text(zone: pricezones.PriceZone | None) -> str:
    if zone is None:
        return "None"
    return f"{tc.price_range(zone.low, zone.high)} ({zone.score:.0f}/100)"


def _floor_item(call: CallPlan) -> dict:
    """The headline floor: this call's breakeven, rounded up to the next $0.50."""
    return tc.item("Breakeven strike", _money(call.floor), "Breakeven of these shares, rounded up")


def _resistance_block(context: ResistanceContext | None) -> dict | None:
    """The "Historical resistance" block shown right after "Why this
    strike?": the zone, its strength, and where the strike sits against it."""
    if context is None:
        return None
    notes = [
        RESISTANCE_EXPLAINER,
        f"Based on the last {context.sessions_analyzed} daily sessions. A swing high is the highest daily high "
        f"within {pricezones.SWING_PIVOT_BARS} sessions either side, followed within "
        f"{pricezones.REACTION_WINDOW_BARS} sessions by a pullback of at least "
        f"max({pricezones.SWING_MIN_REACTION_PCT:g}%, {pricezones.SWING_MIN_REACTION_ATR:g} ATR). The score ranks "
        "past evidence from 0 to 100; it is not a probability.",
        "Shown for context only: it never changes which strike is recommended.",
        *context.limitations,
    ]
    zone = context.zone
    if zone is None:
        return {
            "title": "Historical resistance",
            "value": "None found",
            "badge": None,
            "text": context.reason,
            "stats": [],
            "details": tc.section("About historical resistance", notes=notes),
        }
    last_day = zone.touch_days[-1] if zone.touch_days else None
    rows = [
        ("Why this zone", (
            f"The best mix of strength and closeness to the strike among {context.meaningful_zones} zone"
            f"{'s' if context.meaningful_zones != 1 else ''} scoring {MIN_RESISTANCE_SCORE:g}+ within "
            f"{MAX_RESISTANCE_DISTANCE_PCT:g}% of it"
        )),
        ("Strike to zone", "inside it" if context.relationship == INSIDE_ZONE else f"{context.distance_pct:.1f}%"),
        ("Swing highs", f"{zone.touches}: " + ", ".join(tc.day(d) for d in zone.touch_days)),
        ("Last touch", f"{tc.day(last_day)}, {zone.sessions_since_last_touch} sessions ago"),
        ("Average pullback", f"{zone.avg_reaction_pct:.1f}% (lowest low within {pricezones.REACTION_WINDOW_BARS} sessions)"),
        ("Closed above since", f"{zone.breaks}x (each halves the score)" if zone.breaks else "Never"),
        ("Moving averages near", ", ".join(zone.moving_averages_near) or "None"),
        ("Nearest under the strike", _zone_text(context.below)),
        ("Around the strike", _zone_text(context.at)),
        ("Nearest over the strike", _zone_text(context.above)),
    ]
    return {
        "title": "Historical resistance",
        "value": tc.price_range(zone.low, zone.high),
        "badge": f"{context.strength_label} · {zone.score:.0f}/100",
        "text": context.reason,
        "stats": [
            tc.item("Recommended strike", _money(context.strike)),
            tc.item("Nearest resistance", tc.price_range(zone.low, zone.high)),
            tc.item("Relationship", RELATIONSHIP_LABELS[context.relationship]),
        ],
        "details": tc.section("About this resistance", rows=rows, notes=notes),
    }


def tooltip_card(result: CcExit, ticker: str | None = None) -> dict | None:
    """The CC TO EXIT tooltip every table and card shows, built from this
    one result (layout: ``wheel/tooltipcard.py``). ``None`` with no shares:
    there is nothing to explain. With several calls, the headline and detail
    are the primary call's; every call is listed in "Every call"."""
    if result.status == STATUS_NO_SHARES:
        return None
    status = card_status(result)
    common = {
        "strategy": STRATEGY,
        "ticker": ticker,
        "status": status,
        "status_label": STATUS_LABELS.get(STATUS_ALL_COVERED) if status == tc.STATUS_INFO else None,
        "subtitle_text": tc.subtitle(result.current_price, result.expiry, result.days_to_expiry, result.today),
        "quoted_text": tc.quoted(result.quotes_as_of, result.fetched_at),
        "footer": "Premium uses the bid/ask midpoint, an estimate, not a guaranteed fill.",
    }
    primary = result.primary
    multi = len(result.calls) > 1
    every = [_every_call_section(result)] if multi else []
    strikes = tc.section(
        "Strikes checked",
        table=_strike_table(primary) if primary and primary.candidates else None,
        open_=status != tc.STATUS_QUALIFIES,
    )
    sections = [
        *every,
        strikes,
        _allocation_section(result, primary),
        _pnl_section(result, primary),
        _calculation_section(result, primary),
    ]
    if result.status != STATUS_RECOMMENDED:
        return tc.card(**common, summary=result.reason, sections=sections)

    pick = primary.pick
    low, high = CC_EXIT_PREFERRED_DELTA_RANGE
    headline_label = f"Call {primary.number} of {len(result.calls)}" if multi else "Recommended call"
    if primary.pick_rule == PICK_BY_RESISTANCE:
        headline_note = "Qualifying strike closest to the resistance zone middle"
    elif primary.pick_rule == PICK_BY_BREAKEVEN:
        headline_note = "Lowest qualifying strike at or above breakeven"
    else:
        headline_note = f"Qualifying strike closest to {CC_EXIT_TARGET_DELTA:.2f} delta"
    return tc.card(
        **common,
        summary=(
            f"{len(result.recommended_calls)} of {len(result.calls)} calls qualify. Each call is checked on its own shares."
            if multi
            else None
        ),
        headline=tc.item(headline_label, _money(pick.strike), headline_note),
        headline_side=tc.item(
            "Delta", tc.delta(pick.delta), f"Target {CC_EXIT_TARGET_DELTA:.2f} · preferred {low:.2f} to {high:.2f}"
        ),
        metrics=[
            tc.item(
                "Net premium / contract",
                _money(pick.net_premium),
                f"Midpoint less the ${result.fees.option_fee_per_contract:.2f} fee",
            ),
            tc.item("P&L if assigned", _money(pick.projected_assignment_pnl), _contracts_text()),
            _floor_item(primary),
            tc.item("Stock P&L at the strike", _money(pick.stock_pnl), "Before any premium"),
        ],
        why=_why(primary),
        context=_resistance_block(primary.resistance),
        risk={
            "title": "If assigned",
            "text": (
                f"The {_shares(CALL_SHARES)} shares of call {primary.number} are sold at {_money(pick.strike)}. The "
                f"{_money(primary.floor)} breakeven is a floor on the strike, not advice that selling there is the best move."
            ),
            "stats": [
                tc.item("Shares held", _shares(result.shares_held)),
                tc.item("Covered by open calls", _shares(result.covered_shares)),
                tc.item("Uncovered", _shares(result.uncovered_shares)),
                tc.item("This call covers", _shares(CALL_SHARES)),
            ],
        },
        sections=sections,
    )
