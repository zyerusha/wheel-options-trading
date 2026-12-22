"""Wheel performance metrics.

Three families of number are produced here:

**Realized P/L** -- the sum of broker cash flows on closed option legs plus
realized stock P/L on disposed share lots.  Because Fidelity's ``Amount ($)`` is
already net of commission and fees, no fee adjustment is applied on top; doing so
would double-count.

**Capital** -- collateral is measured on a daily timeline rather than as a single
snapshot, because a wheel's committed capital changes every time a put is rolled
to a different strike or shares are assigned.  Cash-secured puts commit
``strike x 100 x contracts``; assigned shares commit their cost basis; a covered
call commits nothing extra, since the shares already carry the capital -- unless
those shares pre-date the export, when the strike stands in for them.

**Return** -- ``roi_pct`` and ``roi_on_peak_pct`` are quoted against the
collateral committed on day one and against the peak, respectively, using
``net_realized_pl`` (premium plus realized stock P/L), since they exist to show
how sensitive ROI is to denominator choice on a resized position, not to gauge
the wheel's own option income.

The headline **Wheel ROC** (``roi_on_avg_wheel_pct`` and its annualized form,
``annualized_wheel_roc_pct``) is a different, narrower question: how much did
the wheel's *option activity* return on the capital it tied up, over time.  Its
numerator is ``option_realized_pl`` only -- premium credits minus debits paid to
close -- and never includes stock P/L, whether realized or not, gained or lost.
A put assigned at $100 that later trades at $80 does not make the wheel's ROC
negative; the stock is capital the wheel has tied up, not a loss the wheel's
option leg took. The brokerage export already carries the stock's own P/L
(``stock_realized_pl``, and ``net_realized_pl`` for the sum) for anyone who wants
the full investment picture; this tracker's ROC number stays scoped to what the
option strategy itself produced.

``option_realized_pl`` sums every leg in the cycle regardless of strategy --
it always has, because nothing here ever filtered by :data:`WHEEL_STRATEGIES`.
That includes protective puts and the long legs of credit-spread hedges
(``LONG_PUT`` / ``LONG_CALL``), whose own ``realized_pl`` already nets the
purchase against whatever it was later sold, exercised or expired for -- a put
bought for $1,000 and sold for $700 contributes -$300, never -$1,000 or +$700
separately.  ``wheel_core_realized_pl`` (CSP + covered-call legs) and
``hedge_realized_pl`` (everything else -- the model has no notion of "this
long put hedges that short put", so every non-core leg is a hedge) are exposed
as the two addends of ``option_realized_pl`` purely so a caller -- the
dashboard's calculation tooltip, in particular -- can show hedge cost/recovery
as its own line rather than asserting a number with no visible components.

Capital for a long leg (``long_premium``) is the actual debit paid, decaying to
$0 the day it closes -- never the option's notional -- so a protective put's
cost lives in the P/L numerator, not as inflated capital in the denominator.
A short leg paired into a same-day :class:`~wheel.engine.Spread` (short + long,
same underlying/right/expiry, opened together -- see :func:`capital_timeline`
and ``wheel.engine.WheelEngine._detect_spreads``) reports the netted
``|short strike - long strike| x 100`` collateral for its paired portion instead
of the full CSP/covered-call figure; an unpaired short leg, or one in an
ambiguous multi-candidate group, is unaffected and still gets full collateral.

Both variants use the time-weighted average collateral as their denominator,
which is the only one that correctly credits a position for freeing capital
early, and both annualize by scaling to ``DAYS_PER_YEAR / days_active``.

**Dual-track returns** -- ``net_option_yield_pct`` and ``total_position_roi_pct``
(with their annualized forms) sit alongside the pair above, quoted against
*initial* collateral rather than the time-weighted average. Net Option Yield is
``option_realized_pl / initial_collateral``, the same numerator as Wheel ROC on a
different denominator. Total Position ROI adds ``stock_realized_pl``,
``stock_unrealized_pl`` (shares still held, marked to the latest fetched price --
see :mod:`wheel.marketdata`) and ``dividends_received`` (see
:func:`dividends_by_cycle`) and ``option_open_pl`` (every open option, short and
long, at its current mark) on top. That numerator is :func:`total_position_pl`,
the same money ``mark_to_market_pl`` counts, so the two can never disagree about
whether a position is ahead.

**Profit Per Day (PPD)** -- the dashboard's headline figure, in dollars rather
than a percentage: ``PPD = (Realized premium collected - Closeout cost) / Days``,
i.e. ``option_realized_pl / days`` (``days_active`` per cycle, ``open_days`` for
the portfolio, ``span`` per ticker in :func:`ticker_summary`). The numerator is
the same ``option_realized_pl`` the Wheel ROC figures use -- CSP and covered-call
premium plus hedge legs, deliberately never stock P/L, so that an assignment's
unrealized paper loss/gain never distorts the rate: the wheel's premium income
keeps compounding across the whole cycle (CSP through assignment through the
covered-call phase and beyond), which is also why the denominator is the
*cycle's* ``days_active`` -- its full lifetime -- not just one leg's days held.
PPD answers "how many dollars a day is the wheel's own option activity
generating," a plain run-rate that is easy to compare across positions of very
different size without first normalizing by collateral the way every ROI/ROC
figure above must. At the portfolio level it sums every cycle's own
``option_realized_pl`` (including a still-ACTIVE cycle's already-realized
legs -- rolls and expired/bought-back short legs, not just fully-closed
cycles) over the portfolio's wheel-open days (``open_days``), never the sum of
each position's own days held. ``days_active`` and ``open_days`` count the
days a wheel was open, so a wheel that ran is never 0 days. PPD is therefore
always defined at the cycle and portfolio level whenever a wheel ran. The one exception is :func:`ticker_summary`, which reports ``None`` for
a ticker that never sold a put or call (a plain buy-and-hold of shares) -- it
has no wheel premium to spread over any number of days -- alongside the same
``None`` it gives that ticker's Wheel ROC and Net Option Yield.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from collections.abc import Set
from typing import Any, Iterable, Sequence

from wheel.cashflow import dividend_transactions, ticker_charge_transactions
from wheel.engine import (
    ACTIVE,
    COVERED_CALL,
    CSP,
    FROM_PRE_HISTORY,
    FROM_PUT_ASSIGNMENT,
    LONG,
    SHORT,
    WHEEL_STRATEGIES,
    Cycle,
    OptionLeg,
    ShareLot,
)
from wheel.parser import ASSIGNED, Transaction
from wheel.statmath import DAYS_PER_YEAR, roi_and_annualized, safe_pct as _safe_pct, time_weighted_average


# --------------------------------------------------------------------------
# Capital timeline
# --------------------------------------------------------------------------


@dataclass
class CapitalPoint:
    """Committed capital on one day, split by what is tying it up."""

    day: date
    put_collateral: float = 0.0  # cash secured against short puts
    stock_basis: float = 0.0  # cost basis of shares held
    long_premium: float = 0.0  # debit tied up in long options
    call_collateral: float = 0.0  # short calls with no tracked shares (proxy)
    spread_collateral: float = 0.0  # netted (short strike - long strike) x 100 for paired legs
    # The slice of `stock_basis` with no covered call currently written
    # against it that day -- shares held from an earlier assignment that are
    # just sitting there, not backing an open option. Same cycle-level "any
    # open covered call?" simplification wheel_state_breakdown() already uses
    # for its Covered Calls/Holding Shares split (a lot backed by a call on
    # only part of the position still counts as fully "working", not
    # partially) -- see capital_timeline() for where this gets decided.
    idle_stock_basis: float = 0.0

    @property
    def total(self) -> float:
        return (
            self.put_collateral
            + self.stock_basis
            + self.long_premium
            + self.call_collateral
            + self.spread_collateral
        )

    @property
    def working_capital(self) -> float:
        """`total`, minus shares held with no covered call currently open.

        Put collateral, real covered-call-backed shares, the estimated
        covered-call proxy, long-option debit and net spread collateral are
        all, by construction, tied to an actually-open option contract -- only
        idle holding-shares capital needs to be subtracted out here.
        """
        return self.total - self.idle_stock_basis


def _active_spread_contracts(spread, leg_by_id, day: date) -> float:
    """How much of ``spread``'s paired quantity is still protected on ``day``.

    A spread's netting only holds while *both* legs remain open -- if one side
    closes early the other reverts to its own naked formula for whatever
    remains -- so this is capped by both legs' own remaining contracts, not
    just the quantity paired at open time.
    """
    if day < spread.open_date:
        return 0.0
    short_leg = leg_by_id.get(spread.short_leg_id)
    long_leg = leg_by_id.get(spread.long_leg_id)
    if short_leg is None or long_leg is None:
        return 0.0
    return min(
        spread.paired_contracts,
        short_leg.remaining_contracts_on(day),
        long_leg.remaining_contracts_on(day),
    )


def _leg_fully_closed_from(leg: OptionLeg) -> date | None:
    """The first day from which ``leg.remaining_contracts_on`` is 0 for good:
    its last close, when the closes add up to every contract opened. ``None``
    while any contract is still open."""
    if not leg.closes or leg.contracts - sum(close.contracts for close in leg.closes) > 0:
        return None
    return max(close.date for close in leg.closes)


def _lot_fully_sold_from(lot: ShareLot) -> date | None:
    """The first day from which ``lot.capital_on`` is 0 for good: its last
    disposal, when the disposals add up to every share. ``None`` while any
    share is still held."""
    if not lot.disposals or lot.shares - sum(disposal["shares"] for disposal in lot.disposals) > 0:
        return None
    return max(disposal["date"] for disposal in lot.disposals)


# A build asks about two or three horizons per cycle (the request's end date,
# the latest Positions export, the last transaction); this only stops date
# filters clicked through over a long session from piling up on long-lived cycles.
_CAPITAL_TIMELINE_MEMO_LIMIT = 4


def capital_timeline(cycle: Cycle, through: date) -> list[CapitalPoint]:
    """Daily committed capital for a cycle (see :func:`_compute_capital_timeline`).

    A build needs the same timeline about six times per cycle (metrics, cycle
    payload, portfolio and ticker capital series, wheel state), which was half
    of its CPU, so each result is kept on the cycle. That is safe because a
    cycle is only changed while the engine builds it, before any of this runs.
    The returned list is shared: callers must not change it or its points.
    """
    memo = cycle.capital_timeline_memo
    points = memo.get(through)
    if points is None:
        if len(memo) >= _CAPITAL_TIMELINE_MEMO_LIMIT:
            memo.clear()
        points = memo[through] = _compute_capital_timeline(cycle, through)
    return points


def _compute_capital_timeline(cycle: Cycle, through: date) -> list[CapitalPoint]:
    """Daily committed capital for a cycle, from its start through ``through``.

    ``long_premium`` (a protective put, or the unpaired portion of a
    credit-spread's long leg) is the actual debit paid per contract while the
    leg is open, never the option's notional -- it drops to $0 the day it
    closes, at which point its cost is already accounted for in
    ``option_realized_pl`` instead.

    A short leg gets full cash-secured-put or covered-call collateral for
    whatever portion of it is *not* paired into a :class:`~wheel.engine.Spread`
    that day. The paired portion instead contributes to ``spread_collateral``
    at the netted ``(short strike - long strike) x 100`` rate -- see
    :class:`~wheel.engine.Spread` and :func:`_active_spread_contracts`.
    Pairing is same-day-open only and never ambiguous (see
    ``WheelEngine._detect_spreads``), so this never guesses which legs belong
    together; a short leg with no same-day long partner still gets full
    collateral, unchanged from before spreads existed.
    """
    if cycle.start_date > through:
        # Hasn't opened yet as of `through` -- not "one point at start_date",
        # which is what `end < cycle.start_date: end = cycle.start_date` used
        # to produce below, silently reporting capital from a day after the
        # caller's own horizon (e.g. `_build_net_worth()` asking "as of the
        # Positions snapshot" while a same-day-refreshed History export
        # already has a cycle that opened after that snapshot).
        return []
    end = min(cycle.end_date, through) if cycle.end_date is not None else through

    leg_by_id = {leg.leg_id: leg for leg in cycle.legs}
    leg_windows = [(leg, leg.open_date, _leg_fully_closed_from(leg)) for leg in cycle.legs]
    lot_windows = [
        (lot, lot.acquired, _lot_fully_sold_from(lot)) for lot in cycle.share_lots if lot.basis_per_share is not None
    ]
    # Starts at int 0 when the cycle has no lots at all, exactly as summing
    # every lot's (all 0.0) capital_on used to, so an empty cycle's
    # stock_basis keeps its old type.
    stock_basis_start = 0.0 if cycle.share_lots else 0

    points: list[CapitalPoint] = []
    day = cycle.start_date
    while day <= end:
        spread_collateral = 0.0
        protected: dict[str, float] = {}
        for spread in cycle.spreads:
            active = _active_spread_contracts(spread, leg_by_id, day)
            if active <= 1e-9:
                continue
            spread_collateral += active * spread.collateral_per_contract
            protected[spread.short_leg_id] = protected.get(spread.short_leg_id, 0.0) + active
            protected[spread.long_leg_id] = protected.get(spread.long_leg_id, 0.0) + active

        put_collateral = call_collateral = long_premium = 0.0
        has_open_covered_call = False
        for leg, opened, closed_from in leg_windows:
            # A leg not yet open, or closed out in full, has no contracts on
            # `day` and would only add 0.0 below, so skipping it leaves every
            # sum unchanged; this loop runs once per leg per day.
            if day < opened or (closed_from is not None and day >= closed_from):
                continue
            naked = max(leg.remaining_contracts_on(day) - protected.get(leg.leg_id, 0.0), 0.0)
            contribution = naked * leg.collateral_per_contract
            if leg.strategy == CSP:
                put_collateral += contribution
            elif leg.strategy == COVERED_CALL and not leg.shares_tracked:
                call_collateral += contribution
            elif leg.side == LONG:
                long_premium += contribution
            if leg.strategy == COVERED_CALL and leg.shares_tracked and leg.remaining_contracts_on(day) > 1e-9:
                has_open_covered_call = True

        # Same skip for lots not yet acquired, sold out in full, or with an
        # unknown basis: their capital_on is 0.0.
        stock_basis = sum(
            (
                lot.capital_on(day)
                for lot, acquired, sold_from in lot_windows
                if day >= acquired and (sold_from is None or day < sold_from)
            ),
            stock_basis_start,
        )
        points.append(
            CapitalPoint(
                day=day,
                put_collateral=put_collateral,
                call_collateral=call_collateral,
                long_premium=long_premium,
                spread_collateral=spread_collateral,
                stock_basis=stock_basis,
                idle_stock_basis=0.0 if has_open_covered_call else stock_basis,
            )
        )
        day += timedelta(days=1)
    return points


# --------------------------------------------------------------------------
# Cost basis
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class LotOptionCredit:
    """Net option cash (credit positive, already fee-net) attributed to each
    share still held, per share. ``by_lot``: per ``ShareLot.lot_id``;
    ``untracked``: for each share held from before the oldest loaded export
    that no lot traces (``Dashboard._untracked_shares_by_cycle``)."""

    by_lot: dict[str, float]
    untracked: float


# A fill on a leg: ``(leg_id, None)`` is its opening fill, ``(leg_id, i)``
# its ``closes[i]``. The Trade Log tags each option row with one, so a
# per-row figure can stop at that row instead of at the end of its day.
FillKey = tuple[str, int | None]


def _fill_counted(leg: OptionLeg, close_index: int | None, through: date | None, exclude: Set[FillKey]) -> bool:
    if (leg.leg_id, close_index) in exclude:
        return False
    if through is None:
        return True
    day = leg.open_date if close_index is None else leg.closes[close_index].date
    return day <= through


def _leg_net_cash(leg: OptionLeg, through: date | None = None, exclude: Set[FillKey] = frozenset()) -> float:
    """The leg's net cash, counting only fills on or before ``through``
    (every fill when ``None``) and not in ``exclude``. Every cash figure on
    a leg is the broker's own Amount, already net of commission and fees
    (see wheel/parser.py), so no fee term is added. A close whose open isn't
    counted can't be counted either (it closes a position not yet opened)."""
    if not _fill_counted(leg, None, through, exclude):
        return 0.0
    return leg.open_cash + sum(
        close.cash for index, close in enumerate(leg.closes) if _fill_counted(leg, index, through, exclude)
    )


def _legs_by_roll_chain(cycle: Cycle) -> list[list[OptionLeg]]:
    """Every leg, grouped by ``roll_chains``; a leg never rolled is a chain of one."""
    by_id = {leg.leg_id: leg for leg in cycle.legs}
    chained: set[str] = set()
    groups: list[list[OptionLeg]] = []
    for chain in roll_chains(cycle):
        groups.append([by_id[leg_id] for leg_id in chain["leg_ids"]])
        chained.update(chain["leg_ids"])
    groups += [[leg] for leg in cycle.legs if leg.leg_id not in chained]
    return groups


def _lot_shares_on(lot: ShareLot, day: date, assignment_dates: set[date]) -> float:
    """Shares of ``lot`` held while a call opened on ``day`` was written.
    Assigned shares arrive after the put's expiration close, so a call sold
    that same day was written against shares already held, never these;
    bought shares count from their own trade date."""
    arrived = lot.acquired < day or (lot.acquired == day and lot.acquired not in assignment_dates)
    if not arrived:
        return 0.0
    sold_before = sum(d["shares"] for d in lot.disposals if d["date"] < day)
    return max(lot.shares - sold_before, 0.0)


def spread_assigned_lot_ids(cycle: Cycle) -> frozenset[str]:
    """The lots a put created by assignment while it was one leg of a credit
    spread. Their realized stock P/L is the spread's loss on the shares it
    left behind, so ``pnlhistory`` adds it to the spread's own option P/L.
    Only shares from a spread's put assignment; any other share stays on the
    stock line."""
    book_of = leg_book(cycle)
    lot_ids: set[str] = set()
    for chain in _legs_by_roll_chain(cycle):
        assignments = {
            (close.date, leg.strike)
            for leg in chain
            if leg.side == SHORT and leg.right == "P" and book_of[leg.leg_id] == SPREAD_BOOK
            for close in leg.closes
            if close.action == ASSIGNED
        }
        if assignments:
            lot_ids.update(lot.lot_id for lot in _lots_from_put_assignments(cycle, assignments))
    return frozenset(lot_ids)


def _lots_from_put_assignments(cycle: Cycle, assignments: set[tuple[date, float]]) -> list[ShareLot]:
    """The lots a chain's put assignments created: acquired on the assignment
    day at that put's strike (an assigned put buys at its strike, whether the
    engine synthesized the shares or the broker's own fill booked them).
    Matching the strike too keeps two different puts assigned on the same
    expiration from pooling each other's premium. A day whose strike matches
    no lot falls back to every lot acquired that day, so the cash still lands
    on the shares the assignment brought in rather than vanishing."""
    found: dict[str, ShareLot] = {}
    for day, strike in assignments:
        same_day = [lot for lot in cycle.share_lots if lot.acquired == day and lot.shares > 0]
        at_strike = [
            lot for lot in same_day if lot.basis_per_share is not None and abs(lot.basis_per_share - strike) < 0.005
        ]
        for lot in at_strike or same_day:
            found[lot.lot_id] = lot
    return list(found.values())


def lot_option_credit(
    cycle: Cycle,
    *,
    untracked_shares: float = 0.0,
    through: date | None = None,
    exclude_fills: Set[FillKey] = frozenset(),
) -> LotOptionCredit:
    """Lot-level option cash: only what each lot's own shares earned, never
    the whole wheel's history poured onto whichever lot happens to be held.

    - A short-put roll chain that ended in assignment: all of its net cash
      goes to the lot(s) that assignment created, per share assigned.
    - A short call: its net cash (open credit plus any buyback) is split
      evenly over every share held when it was opened, including shares
      held from before the oldest loaded export (``untracked_shares``,
      assumed held for the whole cycle since they predate it).
    - Everything else (puts that expired or were bought back, long hedges)
      is wheel-level P&L and is not attributed to any lot.

    Every share still held was held at every point since its lot arrived
    (shares only ever leave), so a call's per-share credit applies in full
    to each remaining share of each lot that held it.

    ``through``: the credit as it stood at the end of that day (only fills
    and assignments on or before it), for the Trade Log's per-row history.
    ``exclude_fills``: fills dated on or before ``through`` to leave out
    anyway -- the ones later in the same day than the ledger row being
    figured, so that row's credit stops at the row, not the day's end.
    """
    assignment_dates = _assignment_lot_dates(cycle)
    by_lot = {lot.lot_id: 0.0 for lot in cycle.share_lots}
    untracked = 0.0

    for chain in _legs_by_roll_chain(cycle):
        assignments = {
            (close.date, leg.strike)
            for leg in chain
            if leg.side == SHORT and leg.right == "P"
            for index, close in enumerate(leg.closes)
            if close.action == ASSIGNED and _fill_counted(leg, index, through, exclude_fills)
        }
        if not assignments:
            continue
        lots = _lots_from_put_assignments(cycle, assignments)
        assigned_shares = sum(lot.shares for lot in lots)
        if assigned_shares <= 0:
            continue
        per_share = sum(_leg_net_cash(leg, through, exclude_fills) for leg in chain) / assigned_shares
        for lot in lots:
            by_lot[lot.lot_id] += per_share

    for leg in cycle.legs:
        if leg.side != SHORT or leg.right != "C" or not _fill_counted(leg, None, through, exclude_fills):
            continue
        held = {lot.lot_id: _lot_shares_on(lot, leg.open_date, assignment_dates) for lot in cycle.share_lots}
        total_held = sum(held.values()) + untracked_shares
        if total_held <= 1e-9:
            continue
        per_share = _leg_net_cash(leg, through, exclude_fills) / total_held
        for lot_id, shares in held.items():
            if shares > 1e-9:
                by_lot[lot_id] += per_share
        if untracked_shares > 1e-9:
            untracked += per_share

    return LotOptionCredit(by_lot=by_lot, untracked=untracked)


def net_adjusted_cost_basis(
    cycle: Cycle,
    lot: ShareLot,
    *,
    untracked_shares: float = 0.0,
    credit: LotOptionCredit | None = None,
) -> float | None:
    """This lot's own break-even per share: its raw cost less the option
    cash its own shares earned (``lot_option_credit``).

    Distinct from ``lot.basis_per_share`` (the raw tax-lot basis -- the bare
    assignment or purchase price, exactly what a 1099-B would show) which
    this function never touches or reads back into: the two numbers answer
    different questions and both stay available side by side. The
    whole-position figure (every dollar the wheel made, over every share)
    is the Trade Log's ``break_even_price``, not this.

    ``credit``: a precomputed ``lot_option_credit(cycle, untracked_shares=...)``
    to reuse across a cycle's lots.

    ``None`` when the lot's own basis is unknown (a ``PRE_HISTORY`` lot, see
    ``wheel/engine.py``): there is no cost to net against.
    """
    if lot.basis_per_share is None or lot.shares <= 0:
        return None
    credit = credit or lot_option_credit(cycle, untracked_shares=untracked_shares)
    return lot.basis_per_share - credit.by_lot.get(lot.lot_id, 0.0)


# --------------------------------------------------------------------------
# Dividends
# --------------------------------------------------------------------------


# Which wheel a payment can belong to: the one open on the payment date, or
# one that sold its last shares at most this many days before it (typical
# payment lags are 2-4 weeks). Agreed with the user; don't change without asking.
DIVIDEND_PAYMENT_LAG_DAYS = 45
# The latest ex-date at most this many days before a payment is the one it
# pays. Longer windows latch onto an older ex-date when Yahoo's history is
# missing the right one (PBR's Feb and Mar 2025 payments matched a Dec 27
# ex-date); with no ex-date this close, the payment is not split.
DIVIDEND_EX_DATE_LOOKBACK_DAYS = 45
# Yahoo rounds the amount per share (NRO: $0.031 for a $0.0312 dividend), so
# a wheel holding within this fraction of the shares a payment implies is
# taken to have held all of them, not to share the payment with a few
# phantom outside shares.
DIVIDEND_SHARE_MATCH_TOLERANCE = 0.03

SPLIT_BY_EX_DATE = "ex_date"
WHOLE_BY_PAYMENT_DATE = "payment_date"


@dataclass(frozen=True)
class DividendAllocation:
    """One dividend or ticker-charge row's part that belongs to one wheel.

    ``amount`` is the wheel's part of ``row.amount``. With ``method``
    ``SPLIT_BY_EX_DATE`` it is the row's amount times the wheel's share of the
    shares the payment was made on (``wheel_shares`` held at the close before
    ``ex_date`` over ``paid_shares`` = the day's payment / ``per_share``);
    the rest was paid on shares outside the wheel and belongs to no wheel.
    With ``WHOLE_BY_PAYMENT_DATE`` (no ex-date for the payment) the whole row
    goes to the wheel, and the ex-date fields are ``None``."""

    row: Transaction
    amount: float
    method: str
    ex_date: date | None = None
    per_share: float | None = None
    wheel_shares: float | None = None
    paid_shares: float | None = None


def _shares_held_at_close(cycle: Cycle, day: date, untracked_shares: float = 0.0) -> float:
    """The wheel's shares at the close of ``day``: lots it bought or was
    assigned by then and hadn't sold, plus shares held from before the
    transaction history until the day they were sold (the engine only creates
    their PRE_HISTORY lot on that day, but they were held all along), plus an
    open wheel's ``untracked_shares`` (still held, beyond what the history
    traces, so also held all along)."""
    held = sum(
        lot.shares - sum(d["shares"] for d in lot.disposals if d["date"] <= day)
        for lot in cycle.share_lots
        if lot.source == FROM_PRE_HISTORY or lot.acquired <= day
    )
    if cycle.end_date is None:
        held += untracked_shares
    return held


def dividend_allocations_by_cycle(
    cycles: Sequence[Cycle],
    transactions: Sequence[Transaction],
    dividend_history: dict[str, Sequence[Any]] | None = None,
    untracked_shares: dict[str, float] | None = None,
) -> dict[str, list[DividendAllocation]]:
    """Every dividend row and ticker charge (ADR depositary fee, foreign tax
    withheld; ``cashflow.ticker_charge_transactions``) split onto the wheel it
    belongs to, keyed by ``cycle_id``. The single source for which wheel a
    dividend counts toward: :func:`dividends_by_cycle` sums it and the Trade
    Log lists its rows.

    Which wheel: by payment date (:func:`_dividend_owner`), the wheel open
    that day, else the latest wheel that held shares and closed at most
    ``DIVIDEND_PAYMENT_LAG_DAYS`` earlier. No such wheel: the payment was on
    shares held outside every wheel and reaches none (it stays in the
    account's cash flow).

    How much: ``dividend_history`` is ``{TICKER: [marketdata.DividendEvent]}``
    (ex-date, cash per share). When the payment has an ex-date at most
    ``DIVIDEND_EX_DATE_LOOKBACK_DAYS`` before it, the wheel gets
    ``wheel shares / shares paid on`` of it: its shares at the close before
    the ex-date (:func:`_shares_held_at_close`; pre-history shares and an
    open wheel's ``untracked_shares`` ``{cycle_id: shares}`` included) over
    the day's payment / cash per share, all of it within
    ``DIVIDEND_SHARE_MATCH_TOLERANCE``, nothing if it held no shares then.
    Charges posted the same day on the same ticker are split the same way.
    With no such ex-date (no history, or a gap in it) the payment goes whole.
    """
    by_underlying: dict[str, list[Cycle]] = {}
    for cycle in cycles:
        by_underlying.setdefault(cycle.underlying, []).append(cycle)

    result: dict[str, list[DividendAllocation]] = {}

    def _add(cycle: Cycle, allocation: DividendAllocation) -> None:
        result.setdefault(cycle.cycle_id, []).append(allocation)

    payments: dict[tuple[str, date], list[Transaction]] = {}
    for row in dividend_transactions(transactions):
        payments.setdefault((row.underlying, row.event_date), []).append(row)
    charges: dict[tuple[str, date], list[Transaction]] = {}
    for row in ticker_charge_transactions(transactions):
        charges.setdefault((row.underlying, row.event_date), []).append(row)

    for key in sorted({*payments, *charges}, key=lambda k: (k[1], k[0])):
        ticker, paid = key
        owner = _dividend_owner(by_underlying.get(ticker, []), paid)
        if owner is None:
            continue  # paid on shares held outside every wheel
        rows = payments.get(key, [])
        day_charges = charges.get(key, [])
        total = sum(row.amount for row in rows)
        event = None
        if rows and total > 0 and dividend_history is not None:
            earliest = paid - timedelta(days=DIVIDEND_EX_DATE_LOOKBACK_DAYS)
            candidates = [e for e in dividend_history.get(ticker) or () if earliest <= e.ex_date <= paid]
            event = max(candidates, key=lambda e: e.ex_date) if candidates else None

        if event is None:
            for row in [*rows, *day_charges]:
                _add(owner, DividendAllocation(row=row, amount=row.amount, method=WHOLE_BY_PAYMENT_DATE))
            continue

        record_day = event.ex_date - timedelta(days=1)
        paid_shares = total / event.per_share
        wheel_shares = _shares_held_at_close(owner, record_day, (untracked_shares or {}).get(owner.cycle_id, 0.0))
        if wheel_shares <= 1e-9:
            continue  # the wheel held none of the shares this was paid on
        fraction = (
            1.0
            if wheel_shares >= paid_shares * (1 - DIVIDEND_SHARE_MATCH_TOLERANCE)
            else wheel_shares / paid_shares
        )
        for row in [*rows, *day_charges]:
            _add(
                owner,
                DividendAllocation(
                    row=row,
                    amount=round(row.amount * fraction, 2),
                    method=SPLIT_BY_EX_DATE,
                    ex_date=event.ex_date,
                    per_share=event.per_share,
                    wheel_shares=wheel_shares,
                    paid_shares=paid_shares,
                ),
            )
    return result


def _dividend_owner(cycles: Sequence[Cycle], paid: date) -> Cycle | None:
    """The fallback owner by payment date: the cycle open that day (the
    earlier one on a close-and-reopen day), else the latest cycle that held
    shares and closed at most ``DIVIDEND_PAYMENT_LAG_DAYS`` earlier, if no
    later cycle on the ticker had started."""
    for cycle in cycles:
        end = cycle.end_date
        if cycle.start_date <= paid and (end is None or paid <= end):
            return cycle
    started = [cycle for cycle in cycles if cycle.start_date <= paid]
    if not started:
        return None
    latest = max(started, key=lambda cycle: cycle.start_date)
    if (
        latest.end_date is not None
        and latest.share_lots
        and (paid - latest.end_date).days <= DIVIDEND_PAYMENT_LAG_DAYS
    ):
        return latest
    return None


def dividends_by_cycle(
    cycles: Sequence[Cycle],
    transactions: Sequence[Transaction],
    dividend_history: dict[str, Sequence[Any]] | None = None,
    untracked_shares: dict[str, float] | None = None,
) -> dict[str, float]:
    """``{cycle_id: net dividend income}``: each wheel's part of its
    dividends less its part of the ticker charges, from
    :func:`dividend_allocations_by_cycle`. Feeds every wheel's ``dividends``
    (mark-to-market P&L, break-evens, Total Position ROI)."""
    return {
        cycle_id: round(sum(allocation.amount for allocation in allocations), 2)
        for cycle_id, allocations in dividend_allocations_by_cycle(
            cycles, transactions, dividend_history, untracked_shares
        ).items()
    }


# --------------------------------------------------------------------------
# Cycle metrics
# --------------------------------------------------------------------------


@dataclass
class CycleMetrics:
    cycle_id: str
    underlying: str
    status: str
    start_date: date
    end_date: date | None
    days_active: int
    is_wheel: bool = True  # False for a lone directional/long-only cycle -- see Cycle.is_wheel

    premium_received: float = 0.0  # credits taken in on short opens
    premium_paid: float = 0.0  # debits paid to close shorts (negative)
    option_realized_pl: float = 0.0  # = wheel_core_realized_pl + hedge_realized_pl
    wheel_core_realized_pl: float = 0.0  # the "wheel" book: unpaired CSP + covered-call legs
    hedge_realized_pl: float = 0.0  # the "hedge" book: long legs not paired into a spread
    spread_realized_pl: float = 0.0  # the "spread" book: every leg paired into a Spread
    # Realized stock P/L on the shares a spread's put assignment left behind
    # (spread_assigned_lot_ids). Already inside stock_realized_pl; reported
    # next to the spread book so the Performance card can show both together.
    spread_assigned_stock_realized_pl: float = 0.0
    # Per-book cash and P&L ({book: {field: $}}, see option_books()).
    option_books: dict = field(default_factory=dict)
    option_open_premium: float = 0.0  # credit held on still-open legs
    # The short-leg part of option_open_premium only (open CSPs / covered
    # calls / short hedge legs): premium sold but not yet realized. A long
    # leg's open debit is excluded -- it's a cost paid, not premium collected.
    option_open_short_premium: float = 0.0
    # Marked-to-market P&L on those same open legs: open_premium netted
    # against today's actual cost to close (a broker Positions snapshot's
    # Last price), when one is on hand -- see OptionLeg.unrealized_pl. Falls
    # back to option_open_premium itself (valuing the leg as if it expires
    # worthless) for any leg with no mark price available.
    option_open_pl: float = 0.0
    # True only when every open leg above had a real mark price to use --
    # i.e. option_open_pl is a true mark, not the open_premium fallback.
    option_open_pl_marked: bool = False
    stock_realized_pl: float = 0.0
    stock_basis_unknown_shares: float = 0.0
    fees: float = 0.0
    net_realized_pl: float = 0.0

    initial_collateral: float = 0.0
    peak_collateral: float = 0.0
    avg_collateral: float = 0.0
    current_collateral: float = 0.0
    put_collateral_now: float = 0.0
    stock_basis_now: float = 0.0
    call_collateral_now: float = 0.0
    capital_estimated: bool = False

    roi_pct: float | None = None  # net P/L (incl. stock) vs initial collateral
    roi_on_peak_pct: float | None = None  # net P/L (incl. stock) vs peak collateral
    roi_on_avg_wheel_pct: float | None = None  # option P/L only, vs time-weighted avg collateral
    annualized_wheel_roc_pct: float | None = None  # the headline Wheel ROC: option P/L only
    profit_per_day: float | None = 0.0  # option_realized_pl / days_active; None for a non-wheel cycle

    # Dual-track pair, reported side by side with the figures above rather
    # than replacing them -- see the module docstring's "Dual-track returns"
    # section. Both are quoted against initial_collateral, not the
    # time-weighted average roi_on_avg_wheel_pct/annualized_wheel_roc_pct use.
    dividends_received: float = 0.0
    stock_unrealized_pl: float | None = None  # None: no shares held, or no price available
    net_option_yield_pct: float | None = None  # option_realized_pl / initial_collateral
    annualized_net_option_yield_pct: float | None = None
    total_position_roi_pct: float | None = None  # total_position_pl() / initial_collateral
    annualized_total_position_roi_pct: float | None = None

    legs_total: int = 0
    legs_open: int = 0
    rolls: int = 0
    assignments: int = 0
    wins: int = 0
    losses: int = 0
    # From roll_chains(). A rolled leg isn't a win or a loss by itself --
    # it only gets one once its whole chain of rolls finally closes.
    # rollable_legs is closed *short* legs only -- a long hedge leg can
    # never be rolled, so it belongs in neither side of roll_rate_pct.
    rolled_legs: int = 0
    rollable_legs: int = 0
    open_roll_credit: float = 0.0
    resolved_roll_wins: int = 0
    resolved_roll_losses: int = 0
    avg_days_in_trade: float | None = None
    synthetic_cash: float = 0.0  # assignment share flows not present in the export
    warnings: list[str] = field(default_factory=list)

    @property
    def win_rate_pct(self) -> float | None:
        """Percent of closed legs that made money. Open legs don't count,
        and a leg that closed at exactly $0 counts toward neither wins nor
        losses. Returns None (not 0%) when there's no closed leg yet, so
        "no data" never looks the same as "all losses".

        A leg that got rolled into a new position is still scored here on
        its own, even though that new position is still open. Whether the
        roll itself was a good move is a different question -- see
        roll_chains() and resolved_roll_wins / resolved_roll_losses /
        open_roll_credit below.
        """
        if not self.is_wheel:
            return None
        decided = self.wins + self.losses
        return 100.0 * self.wins / decided if decided else None

    @property
    def roll_rate_pct(self) -> float | None:
        """Percent of closed short legs (puts/calls you sold) that were
        rolled into a new position the same day, instead of left to expire
        or get assigned. Long hedge legs don't count either way -- they can
        never be rolled. A leg can count here and also count as a win or a
        loss in win_rate_pct -- the two numbers answer different questions.
        """
        return 100.0 * self.rolled_legs / self.rollable_legs if self.rollable_legs else None


# ---- option books: wheel / spread / hedge ----
#
# Every option leg belongs to exactly one book, so the three always add up to
# the cycle's option totals and no premium is counted twice:
#   spread: the leg is paired into a credit/debit Spread (either side);
#   wheel:  an unpaired cash-secured put or covered call (WHEEL_STRATEGIES);
#   hedge:  anything else -- long puts/calls bought on their own.
WHEEL_BOOK = "wheel"
SPREAD_BOOK = "spread"
HEDGE_BOOK = "hedge"
OPTION_BOOK_NAMES = (WHEEL_BOOK, SPREAD_BOOK, HEDGE_BOOK)
# Signed cash, + into the account / - out of it, commissions and fees included
# unless the name says otherwise.
OPTION_BOOK_FIELDS = (
    "premium_sold",  # credit on every sell-to-open, after its own fees
    "premium_sold_before_fees",  # the same credit before commission + fees
    "bought_back",  # cash on every close of a short leg (negative = paid)
    "longs_bought",  # cash paid to buy-to-open (negative)
    "longs_sold",  # cash from closing long legs
    "fees",  # commission + fees on this book's opens and closes
    "realized_pl",  # P&L on closed contracts (OptionLeg.realized_pl)
    "open_premium",  # cash still riding on open contracts
    "open_pl",  # open contracts marked to market (open_premium when unpriced)
)


def leg_book(cycle: Cycle) -> dict[str, str]:
    """``{leg_id: book}`` for every leg of ``cycle`` (see the block comment)."""
    paired = {leg_id for spread in cycle.spreads for leg_id in (spread.short_leg_id, spread.long_leg_id)}
    return {
        leg.leg_id: SPREAD_BOOK if leg.leg_id in paired else WHEEL_BOOK if leg.strategy in WHEEL_STRATEGIES else HEDGE_BOOK
        for leg in cycle.legs
    }


def option_books(cycle: Cycle, option_mark_prices: dict[str, float] | None = None) -> dict[str, dict[str, float]]:
    """Per-book option cash and P&L for one cycle. ``open_pl`` marks each open
    leg exactly as ``option_open_pl`` does (its price when one is given, its
    open premium otherwise), so the books' open_pl sums to it."""
    books = {name: dict.fromkeys(OPTION_BOOK_FIELDS, 0.0) for name in OPTION_BOOK_NAMES}
    marks = option_mark_prices or {}
    book_of = leg_book(cycle)
    for leg in cycle.legs:
        book = books[book_of[leg.leg_id]]
        close_cash = sum(close.cash for close in leg.closes)
        if leg.side == SHORT:
            book["premium_sold"] += leg.open_cash
            book["premium_sold_before_fees"] += leg.open_cash + leg.open_fees
            book["bought_back"] += close_cash
        else:
            book["longs_bought"] += leg.open_cash
            book["longs_sold"] += close_cash
        book["fees"] += leg.total_fees
        book["realized_pl"] += leg.realized_pl
        if leg.is_open:
            book["open_premium"] += leg.open_premium
            book["open_pl"] += (
                leg.unrealized_pl(marks[leg.occ_symbol]) if leg.occ_symbol in marks else leg.open_premium
            )
    return books


def add_option_books(total: dict, part: dict) -> dict:
    """Field-by-field sum of two ``option_books`` results (either may be {})."""
    return {
        name: {
            key: (total.get(name, {}).get(key, 0.0) + part.get(name, {}).get(key, 0.0)) for key in OPTION_BOOK_FIELDS
        }
        for name in OPTION_BOOK_NAMES
    }


def roll_chains(cycle: Cycle) -> list[dict[str, Any]]:
    """Every leg touched by a roll, grouped into connected chains -- a chain
    can cover more than one roll in a row: close, reopen, that new one
    later closes too, reopens again, and so on. It can also branch, since
    one roll can close two legs into one, or open one leg into two.

    A chain's ``status`` is ``"OPEN"`` as long as any leg in it is still
    open. Once every leg is closed for good -- a normal close, expiration,
    or assignment, not another roll -- the chain becomes ``"WIN"``,
    ``"LOSS"``, or ``"FLAT"`` based on ``net_cash``: the total money in and
    out across every leg in the chain, open or closed.

    This tells you whether the roll itself paid off. That's a different
    question from ``CycleMetrics.win_rate_pct``, which scores one leg at a
    time and never waits for a new leg to close.
    """
    # A leg can be closed across more than one fill (partial closes), and
    # only some of those fills might be rolls -- e.g. a 3-contract put where
    # a roll closes 2 and the last 1 simply expires later. Checking only the
    # *last* close would miss the roll entirely, so every close's roll_id
    # counts, not just the most recent one.
    opened_by_roll: dict[str, list[OptionLeg]] = {}
    closed_by_roll: dict[str, list[OptionLeg]] = {}
    for leg in cycle.legs:
        if leg.open_roll_id:
            opened_by_roll.setdefault(leg.open_roll_id, []).append(leg)
        for roll_id in {close.roll_id for close in leg.closes if close.roll_id}:
            closed_by_roll.setdefault(roll_id, []).append(leg)

    def close_roll_ids(leg: OptionLeg) -> set[str]:
        return {close.roll_id for close in leg.closes if close.roll_id}

    def neighbors(leg: OptionLeg) -> list[OptionLeg]:
        found = []
        if leg.open_roll_id:
            found += closed_by_roll.get(leg.open_roll_id, [])
            found += opened_by_roll.get(leg.open_roll_id, [])
        for roll_id in close_roll_ids(leg):
            found += opened_by_roll.get(roll_id, [])
            found += closed_by_roll.get(roll_id, [])
        return found

    visited: set[str] = set()
    chains: list[dict[str, Any]] = []
    for start in cycle.legs:
        touched = start.open_roll_id is not None or bool(close_roll_ids(start))
        if start.leg_id in visited or not touched:
            continue

        stack = [start]
        component: list[OptionLeg] = []
        while stack:
            leg = stack.pop()
            if leg.leg_id in visited:
                continue
            visited.add(leg.leg_id)
            component.append(leg)
            stack.extend(n for n in neighbors(leg) if n.leg_id not in visited)

        net_cash = sum(leg.open_cash for leg in component) + sum(
            close.cash for leg in component for close in leg.closes
        )
        if any(leg.is_open for leg in component):
            status = "OPEN"
        elif net_cash > 0:
            status = "WIN"
        elif net_cash < 0:
            status = "LOSS"
        else:
            status = "FLAT"

        chains.append(
            {
                "leg_ids": [leg.leg_id for leg in component],
                "underlying": cycle.underlying,
                "status": status,
                "net_cash": round(net_cash, 2),
            }
        )
    return chains


def total_position_pl(
    *,
    option_realized_pl: float,
    option_open_pl: float,
    stock_realized_pl: float,
    stock_unrealized_pl: float | None,
    dividends_received: float,
) -> float:
    """Total Position ROI's numerator, for a wheel, a ticker, an account or
    Combined: banked and open P/L on options and shares, plus dividends. The
    same five parts as ``mark_to_market_pl``. Shares with no price add nothing.
    """
    return (
        option_realized_pl
        + option_open_pl
        + stock_realized_pl
        + (stock_unrealized_pl or 0.0)
        + dividends_received
    )


def cycle_metrics(
    cycle: Cycle,
    through: date,
    *,
    current_price: float | None = None,
    dividends: float = 0.0,
    option_mark_prices: dict[str, float] | None = None,
) -> CycleMetrics:
    """Compute every headline number for one cycle.

    ``current_price`` and ``dividends`` are optional and default to values
    that leave the dual-track fields at their safe "unknown"/zero state --
    every existing call site keeps working unchanged. A caller wanting Total
    Position ROI to reflect open shares and dividends passes the ticker's
    latest close (see ``wheel.marketdata``) and this cycle's own dividend
    total (see ``wheel.cashflow.dividend_transactions``).

    ``option_mark_prices`` (``{occ_symbol: last price}``, e.g. from a broker
    Positions snapshot) prices every still-open leg to market for
    ``option_open_pl``; a leg whose symbol is missing from it falls back to
    valuing that one leg as if it expires worthless, same as before.
    """
    points = capital_timeline(cycle, through)
    end = cycle.end_date or through
    # Calendar days the wheel was open, both the opening and closing day counted
    # (the same convention as open_days). A same-day wheel is 1 day, never 0.
    days_active = max((end - cycle.start_date).days + 1, 1)

    short_legs = [leg for leg in cycle.legs if leg.side == SHORT]
    closed_legs = [leg for leg in cycle.legs if not leg.is_open]

    premium_received = sum(leg.gross_premium for leg in short_legs)
    premium_paid = sum(
        close.cash for leg in short_legs for close in leg.closes if close.cash < 0
    )
    # Hedges (protective puts, credit-spread legs) are whatever isn't a plain
    # CSP or covered call -- see the module docstring. Summing the two halves
    # must equal summing every leg directly; nothing here filters legs out.
    books = option_books(cycle, option_mark_prices)
    wheel_core_realized = books[WHEEL_BOOK]["realized_pl"]
    hedge_realized = books[HEDGE_BOOK]["realized_pl"]
    spread_realized = books[SPREAD_BOOK]["realized_pl"]
    option_realized = wheel_core_realized + hedge_realized + spread_realized
    open_legs = [leg for leg in cycle.legs if leg.is_open]
    option_open_premium = sum(leg.open_premium for leg in open_legs)
    option_open_short_premium = sum(leg.open_premium for leg in open_legs if leg.side == SHORT)
    option_open_pl_marked = bool(open_legs) and all(leg.occ_symbol in (option_mark_prices or {}) for leg in open_legs)
    option_open_pl = sum(
        leg.unrealized_pl(option_mark_prices[leg.occ_symbol])
        if option_mark_prices and leg.occ_symbol in option_mark_prices
        else leg.open_premium
        for leg in open_legs
    )

    stock_realized = 0.0
    spread_assigned_stock = 0.0
    spread_lot_ids = spread_assigned_lot_ids(cycle)
    unknown_shares = 0.0
    for lot in cycle.share_lots:
        for disposal in lot.disposals:
            if disposal["basis_known"]:
                stock_realized += disposal["realized"]
                if lot.lot_id in spread_lot_ids:
                    spread_assigned_stock += disposal["realized"]
            else:
                unknown_shares += disposal["shares"]

    net_realized = option_realized + stock_realized

    initial = points[0].total if points else 0.0
    peak = max((point.total for point in points), default=0.0)
    average = time_weighted_average(points)
    current = points[-1] if points else CapitalPoint(cycle.start_date)

    # Score each leg on its own money, not on whether it got rolled into
    # something new later. See roll_chains() for the roll's own verdict.
    wins = sum(1 for leg in closed_legs if leg.realized_pl > 0)
    losses = sum(1 for leg in closed_legs if leg.realized_pl < 0)
    # Floored at 1 day, never 0 -- same same-day-round-trip convention
    # total_days_held (wheel/api.py's P&L / day held) uses, so Avg days in
    # trade is computed from the same per-leg day counts that other figure
    # sums, not the raw (possibly 0) calendar difference.
    held = [max(1, leg.days_held) for leg in closed_legs if leg.days_held is not None]

    # Only a short leg can ever be rolled (engine.py's roll detector only
    # pairs short closes/opens), so a long hedge leg doesn't belong in
    # either side of this ratio -- otherwise a wheel with hedges would
    # always show a lower roll rate than the CSP/CC activity alone earned.
    rollable_legs = [leg for leg in closed_legs if leg.side == SHORT]
    rolled_legs = sum(1 for leg in rollable_legs if any(close.roll_id for close in leg.closes))
    chains = roll_chains(cycle)
    open_roll_credit = round(sum(c["net_cash"] for c in chains if c["status"] == "OPEN"), 2)
    resolved_roll_wins = sum(1 for c in chains if c["status"] == "WIN")
    resolved_roll_losses = sum(1 for c in chains if c["status"] == "LOSS")

    annualized_wheel_roc = None
    if average > 1e-9:
        annualized_wheel_roc = 100.0 * (option_realized / average) * (DAYS_PER_YEAR / days_active)
    roi_on_avg_wheel = _safe_pct(option_realized, average)
    profit_per_day = option_realized / days_active

    # Stock Unrealized P&L: mark every share still held to `current_price`.
    # None (not 0.0) when nothing is held or no price was supplied -- both are
    # "unknown", never "no gain" -- see the module-level "None means unknown"
    # convention _safe_pct/win_rate_pct already use.
    shares_held = sum(lot.remaining for lot in cycle.share_lots if lot.remaining > 1e-9)
    stock_unrealized: float | None = None
    if shares_held > 1e-9 and current_price is not None:
        stock_unrealized = sum(
            (current_price - lot.basis_per_share) * lot.remaining
            for lot in cycle.share_lots
            if lot.remaining > 1e-9 and lot.basis_per_share is not None
        )

    net_option_yield_pct = _safe_pct(option_realized, initial)
    annualized_net_option_yield = (
        net_option_yield_pct * (DAYS_PER_YEAR / days_active) if net_option_yield_pct is not None else None
    )

    # A cycle that only ever held long options is not running the wheel (see
    # Cycle.is_wheel). Its realized P&L stays real -- every P&L field above is
    # untouched -- but the wheel-framed *ratios* are withheld: dividing a
    # premium-only loss by its own tiny denominator and annualizing a two-day
    # hold yields a meaningless five-figure percentage.
    if not cycle.is_wheel:
        annualized_wheel_roc = None
        roi_on_avg_wheel = None
        net_option_yield_pct = None
        annualized_net_option_yield = None
        profit_per_day = None

    position_pl = total_position_pl(
        option_realized_pl=option_realized,
        option_open_pl=option_open_pl,
        stock_realized_pl=stock_realized,
        stock_unrealized_pl=stock_unrealized,
        dividends_received=dividends,
    )
    total_position_roi_pct = _safe_pct(position_pl, initial)
    annualized_total_position_roi = (
        total_position_roi_pct * (DAYS_PER_YEAR / days_active) if total_position_roi_pct is not None else None
    )

    return CycleMetrics(
        cycle_id=cycle.cycle_id,
        underlying=cycle.underlying,
        status=cycle.status,
        start_date=cycle.start_date,
        end_date=cycle.end_date,
        days_active=days_active,
        is_wheel=cycle.is_wheel,
        premium_received=premium_received,
        premium_paid=premium_paid,
        option_realized_pl=option_realized,
        wheel_core_realized_pl=wheel_core_realized,
        hedge_realized_pl=hedge_realized,
        spread_realized_pl=spread_realized,
        spread_assigned_stock_realized_pl=spread_assigned_stock,
        option_books=books,
        option_open_premium=option_open_premium,
        option_open_short_premium=option_open_short_premium,
        option_open_pl=option_open_pl,
        option_open_pl_marked=option_open_pl_marked,
        stock_realized_pl=stock_realized,
        stock_basis_unknown_shares=unknown_shares,
        # Every commission and fee this cycle paid: option fills plus share
        # purchases and sales (stock fees are already inside lot cost and sale
        # proceeds; counted here only so the total matches the ledger's).
        fees=sum(leg.total_fees for leg in cycle.legs)
        + sum(lot.fees + sum(d.get("fees", 0.0) for d in lot.disposals) for lot in cycle.share_lots),
        net_realized_pl=net_realized,
        initial_collateral=initial,
        peak_collateral=peak,
        avg_collateral=average,
        current_collateral=current.total if cycle.is_open else 0.0,
        put_collateral_now=current.put_collateral if cycle.is_open else 0.0,
        stock_basis_now=current.stock_basis if cycle.is_open else 0.0,
        call_collateral_now=current.call_collateral if cycle.is_open else 0.0,
        capital_estimated=cycle.capital_estimated,
        roi_pct=_safe_pct(net_realized, initial),
        roi_on_peak_pct=_safe_pct(net_realized, peak),
        roi_on_avg_wheel_pct=roi_on_avg_wheel,
        annualized_wheel_roc_pct=annualized_wheel_roc,
        profit_per_day=profit_per_day,
        dividends_received=dividends,
        stock_unrealized_pl=stock_unrealized,
        net_option_yield_pct=net_option_yield_pct,
        annualized_net_option_yield_pct=annualized_net_option_yield,
        total_position_roi_pct=total_position_roi_pct,
        annualized_total_position_roi_pct=annualized_total_position_roi,
        legs_total=len(cycle.legs),
        legs_open=sum(1 for leg in cycle.legs if leg.is_open),
        rolls=len(cycle.rolls),
        assignments=len(cycle.assignments),
        wins=wins,
        losses=losses,
        rolled_legs=rolled_legs,
        rollable_legs=len(rollable_legs),
        open_roll_credit=open_roll_credit,
        resolved_roll_wins=resolved_roll_wins,
        resolved_roll_losses=resolved_roll_losses,
        avg_days_in_trade=sum(held) / len(held) if held else None,
        synthetic_cash=sum(assignment.cash for assignment in cycle.assignments),
        warnings=list(cycle.warnings),
    )


# --------------------------------------------------------------------------
# Portfolio metrics
# --------------------------------------------------------------------------


@dataclass
class PortfolioMetrics:
    cycles: int = 0
    active_cycles: int = 0
    tickers: int = 0
    first_date: date | None = None
    last_date: date | None = None
    days_span: int = 0  # calendar days from the first cycle to `through`; display only, not a rate denominator
    # Days on which at least one wheel cycle was open (see wheel_open_intervals).
    # The denominator of PPD and every annualized figure: a rate earned while the
    # wheel ran, not across idle calendar days. Intervals are ISO (first, last)
    # pairs so the payload stays JSON-safe and the Combined view can union them.
    open_days: int = 0
    wheel_open_intervals: list[tuple[str, str]] = field(default_factory=list)

    premium_received: float = 0.0
    premium_paid: float = 0.0
    option_realized_pl: float = 0.0  # = wheel_core_realized_pl + hedge_realized_pl, every cycle
    wheel_option_realized_pl: float = 0.0  # wheel book only (unpaired CSP + covered calls) from wheel cycles -- the ROC/PPD numerator; never spread or hedge P&L
    wheel_core_realized_pl: float = 0.0  # the "wheel" book (unpaired CSP + covered calls)
    hedge_realized_pl: float = 0.0  # the "hedge" book (long legs not in a spread)
    spread_realized_pl: float = 0.0  # the "spread" book (legs paired into a Spread)
    # Realized stock P/L on shares a spread's put assignment left behind (Σ
    # CycleMetrics.spread_assigned_stock_realized_pl). Inside stock_realized_pl.
    spread_assigned_stock_realized_pl: float = 0.0
    # spread_realized_pl + spread_assigned_stock_realized_pl: the spread as
    # the user experienced it, including the shares it left them holding.
    spread_with_shares_realized_pl: float = 0.0
    # option_realized_pl + spread_assigned_stock_realized_pl: the Performance
    # card's Option P/L. Wheel + spread-with-shares + hedges. Only a display
    # figure: net_realized_pl and every other total keep the stock P/L once.
    option_realized_with_spread_shares_pl: float = 0.0
    option_books: dict = field(default_factory=dict)  # Σ CycleMetrics.option_books
    stock_realized_pl: float = 0.0
    net_realized_pl: float = 0.0
    open_premium: float = 0.0
    open_short_premium: float = 0.0  # Σ option_open_short_premium
    fees: float = 0.0

    capital_deployed_now: float = 0.0
    peak_capital: float = 0.0
    avg_capital: float = 0.0
    # The actual ROC/yield denominators: the same averages narrowed to wheel
    # cycles, matching wheel_option_realized_pl in the numerator. avg_capital
    # above spans every cycle (directional longs included) and is NOT what the
    # ratios below divide by -- the UI must quote these, not avg_capital.
    wheel_avg_capital: float = 0.0
    wheel_avg_active_capital: float = 0.0
    wheel_initial_collateral: float = 0.0
    annualized_wheel_roc_pct: float | None = None  # the headline Wheel ROC: option P/L only
    roi_on_avg_wheel_pct: float | None = None
    profit_per_day: float | None = None  # wheel option P/L / open_days -- the dashboard's headline $/day figure; None with no open wheel day

    # Same figures, narrowed to capital actually backing an open put or
    # covered call -- excludes shares held with no covered call currently
    # written against them (see CapitalPoint.working_capital). A long hold
    # sitting idle between calls contributes nothing to option premium but
    # still inflates avg_capital above, which is exactly what dilutes
    # annualized_wheel_roc_pct below what the actively-working capital alone
    # is earning.
    active_capital_deployed_now: float = 0.0
    peak_active_capital: float = 0.0
    avg_active_capital: float = 0.0
    annualized_active_wheel_roc_pct: float | None = None
    roi_on_avg_active_capital_pct: float | None = None

    # Dual-track pair, summed from cycle absolutes -- never averaged from each
    # cycle's own percentage -- and quoted against total_initial_collateral
    # (the sum of every cycle's own initial_collateral), a different
    # denominator concept from avg_capital above. See CycleMetrics for why
    # each field exists.
    total_initial_collateral: float = 0.0
    dividends_received: float = 0.0
    stock_unrealized_pl: float = 0.0
    # Same marked-to-market convention as CycleMetrics.option_open_pl (today's
    # real cost to close every still-open leg, when a Positions snapshot has
    # a price for it; that leg's open_premium otherwise) -- just summed across
    # every cycle. option_open_pl_marked is True only when every open leg,
    # account-wide, had a real mark to use.
    option_open_pl: float = 0.0
    option_open_pl_marked: bool = False
    # Σ per cycle of round(option part) + round(holding part); see mark_to_market_pl.
    mark_to_market_cents: float = 0.0
    net_option_yield_pct: float | None = None
    annualized_net_option_yield_pct: float | None = None
    total_position_roi_pct: float | None = None
    annualized_total_position_roi_pct: float | None = None

    total_legs: int = 0
    open_legs: int = 0
    rolls: int = 0
    assignments: int = 0
    wins: int = 0
    losses: int = 0
    rolled_legs: int = 0
    rollable_legs: int = 0
    open_roll_credit: float = 0.0
    resolved_roll_wins: int = 0
    resolved_roll_losses: int = 0
    avg_days_in_trade: float | None = None

    @property
    def win_rate_pct(self) -> float | None:
        """Percent of closed legs that made money, across the whole
        portfolio. Same rule as CycleMetrics.win_rate_pct, just added up:
        wins and losses here are a straight sum of each cycle's own counts.
        """
        decided = self.wins + self.losses
        return 100.0 * self.wins / decided if decided else None

    @property
    def roll_rate_pct(self) -> float | None:
        """Percent of closed short legs, across the whole portfolio, that
        were rolled into a new position the same day. Same idea as
        CycleMetrics.roll_rate_pct, just added up across every cycle.
        """
        return 100.0 * self.rolled_legs / self.rollable_legs if self.rollable_legs else None

    @property
    def mark_to_market_pl(self) -> float:
        """Where the whole account really stands right now: every dollar
        already banked (option_realized_pl, stock_realized_pl,
        dividends_received), plus every share still held marked to its
        latest close (stock_unrealized_pl), plus every open option leg
        marked to what it would actually cost to close today
        (option_open_pl -- falls back to a worthless-at-expiry valuation,
        leg by leg, wherever no live price was on hand; see
        option_open_pl_marked). The same four/five-term sum
        ``_trade_log_entry`` computes per wheel, just added across every
        wheel in the account -- so "am I actually profitable" never
        requires manually reconciling Premium collected against the real
        account value by hand.

        Summed from each cycle's own cent-rounded parts (option part and
        holding part, the two figures ``_trade_log_entry`` shows per wheel),
        so the account total equals the sum of its wheels to the cent instead
        of drifting by a few cents of rounding.
        """
        return self.mark_to_market_cents


def portfolio_capital_series(
    cycles: Iterable[Cycle], through: date, since: date | None = None
) -> list[CapitalPoint]:
    """Aggregate committed capital across all cycles, day by day.

    Days on which no cycle was live are emitted explicitly at zero rather than
    left out.  A caller plotting the result draws a straight line between
    consecutive points, so an absent stretch becomes a ramp asserting capital
    that was never committed -- filtering to one ticker can leave months of it.
    Filling only the interior keeps both endpoints, and every metric is
    unaffected: the average already skips zero days and the peak is a maximum.

    ``since``, if given, crops the returned series to that day onward -- but
    only *after* the full history has been reconstructed from ``cycles``.  A
    position opened well before ``since`` and still open when it arrives is
    therefore already showing its true committed capital on day one, rather
    than appearing to spring from nothing because ``cycles`` itself was built
    from a transaction slice that started at ``since``.
    """
    buckets: dict[date, list[float]] = {}
    for cycle in cycles:
        for point in capital_timeline(cycle, through):
            slot = buckets.setdefault(point.day, [0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
            slot[0] += point.put_collateral
            slot[1] += point.stock_basis
            slot[2] += point.long_premium
            slot[3] += point.call_collateral
            slot[4] += point.spread_collateral
            slot[5] += point.idle_stock_basis

    if not buckets:
        return []

    empty = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    series: list[CapitalPoint] = []
    day, last = min(buckets), max(buckets)
    while day <= last:
        put, stock, long_premium, call, spread, idle_stock = buckets.get(day, empty)
        series.append(
            # Keyword arguments on purpose: the dataclass orders these fields
            # put/stock/long/call/spread while the JSON payload uses
            # put/stock/call/long, and a positional call here would silently
            # swap fields.
            CapitalPoint(
                day=day,
                put_collateral=put,
                stock_basis=stock,
                long_premium=long_premium,
                call_collateral=call,
                spread_collateral=spread,
                idle_stock_basis=idle_stock,
            )
        )
        day += timedelta(days=1)

    if since is not None:
        series = [point for point in series if point.day >= since]
    return series


def merge_day_intervals(spans: Iterable[tuple[date, date]]) -> list[tuple[date, date]]:
    """Sort inclusive ``(first, last)`` day ranges and merge any that overlap or
    touch, so each calendar day is counted once however many spans cover it."""
    merged: list[tuple[date, date]] = []
    for first, last in sorted(spans):
        if merged and first <= merged[-1][1] + timedelta(days=1):
            merged[-1] = (merged[-1][0], max(merged[-1][1], last))
        else:
            merged.append((first, last))
    return merged


def open_day_count(intervals: Iterable[tuple[date, date]]) -> int:
    """Calendar days covered by merged inclusive day ranges, both ends counted."""
    return sum((last - first).days + 1 for first, last in intervals)


def wheel_open_intervals(
    cycles: Iterable[Cycle], through: date, since: date | None = None
) -> list[tuple[date, date]]:
    """Merged day ranges on which at least one wheel cycle was open, cut to
    ``since`` (when given) and ``through``. A cycle that is still open runs to
    ``through``; a closed one stops at its end date.

    Denominator for PPD and the annualized figures: a wheel that ran for 119 days
    earns its P/L over those 119 days, not over the 325 calendar days of a
    date range that began months before the first wheel trade. A range that
    starts after a cycle opened counts only the days inside the range.
    """
    spans: list[tuple[date, date]] = []
    for cycle in cycles:
        if not cycle.is_wheel:
            continue
        first = cycle.start_date if since is None else max(cycle.start_date, since)
        last = through if cycle.end_date is None else min(cycle.end_date, through)
        if first <= last:
            spans.append((first, last))
    return merge_day_intervals(spans)


def portfolio_metrics(
    cycles: Sequence[Cycle],
    through: date,
    *,
    capital_cycles: Sequence[Cycle] | None = None,
    since: date | None = None,
    current_prices: dict[str, float] | None = None,
    dividends_by_cycle: dict[str, float] | None = None,
    capital_through: date | None = None,
    option_mark_prices: dict[str, float] | None = None,
) -> PortfolioMetrics:
    """Roll cycle-level numbers up to the account level.

    ``cycles`` drives every P&L figure -- premium, realized P/L, wins, rolls --
    so it should already be scoped to whatever window "activity in this period"
    is meant to cover.  ``capital_cycles`` drives the committed-capital figures
    (average, peak, current, and the ROC denominator) and defaults to ``cycles``
    for callers that don't need the distinction.  Pass the same cycles rebuilt
    *without* a start-date cutoff here, plus that cutoff as ``since``, and a
    position opened before the window still contributes its true capital for
    every day the window covers -- see :func:`portfolio_capital_series`.

    The annualized figure is computed against the portfolio's own time-weighted
    average capital rather than by averaging per-cycle percentages, which would
    weight a one-day $1,400 trade the same as a two-month $60,000 one.

    ``current_prices`` (ticker -> latest close), ``dividends_by_cycle``
    (cycle_id -> dividends received), and ``option_mark_prices`` ({occ_symbol:
    last price}, straight off a broker Positions snapshot) feed the same-named
    ``cycle_metrics`` keyword arguments for Total Position ROI and
    ``mark_to_market_pl``; all three default to empty, which leaves the
    dual-track fields at their safe defaults.

    ``capital_through``, if given, is used only for the committed-capital
    series (``capital_deployed_now``/``avg_capital``/``peak_capital``) instead
    of ``through`` -- letting a caller stretch the capital snapshot to cover a
    same-day Positions refresh that has no matching transaction (see
    ``wheel/api.py``'s ``build()``) without changing the day count. Open days
    come from the wheel cycles alone, so an account export downloaded on a
    trade-free day adds no days unless a wheel was open that day.
    """
    prices = current_prices or {}
    dividends = dividends_by_cycle or {}
    per_cycle = [
        cycle_metrics(
            cycle,
            through,
            current_price=prices.get(cycle.underlying),
            dividends=dividends.get(cycle.cycle_id, 0.0),
            option_mark_prices=option_mark_prices,
        )
        for cycle in cycles
    ]
    capital_source = list(capital_cycles if capital_cycles is not None else cycles)
    series = portfolio_capital_series(capital_source, capital_through or through, since)
    # Wheel-only twin of the capital series: the ROC denominators must not be
    # diluted by a lone directional call's premium (see Cycle.is_wheel). P&L
    # totals below stay on every cycle -- only the ratios are wheel-scoped.
    wheel_series = portfolio_capital_series(
        [cycle for cycle in capital_source if cycle.is_wheel], capital_through or through, since
    )

    result = PortfolioMetrics(
        cycles=len(per_cycle),
        active_cycles=sum(1 for metric in per_cycle if metric.status == ACTIVE),
        tickers=len({metric.underlying for metric in per_cycle}),
    )
    if not per_cycle:
        return result

    result.first_date = min(metric.start_date for metric in per_cycle)
    result.last_date = through
    result.days_span = max((result.last_date - result.first_date).days, 1)
    intervals = wheel_open_intervals(cycles, through, since)
    result.open_days = open_day_count(intervals)
    result.wheel_open_intervals = [(first.isoformat(), last.isoformat()) for first, last in intervals]

    # Wheel-scoped numerators for the ROC / yield / PPD ratios -- option P&L and
    # initial collateral from wheel cycles only.
    wheel_option_realized_pl = 0.0
    wheel_initial_collateral = 0.0
    for metric in per_cycle:
        result.premium_received += metric.premium_received
        result.premium_paid += metric.premium_paid
        result.option_realized_pl += metric.option_realized_pl
        result.wheel_core_realized_pl += metric.wheel_core_realized_pl
        result.hedge_realized_pl += metric.hedge_realized_pl
        result.spread_realized_pl += metric.spread_realized_pl
        result.spread_assigned_stock_realized_pl += metric.spread_assigned_stock_realized_pl
        result.option_books = add_option_books(result.option_books, metric.option_books)
        result.stock_realized_pl += metric.stock_realized_pl
        result.net_realized_pl += metric.net_realized_pl
        result.open_premium += metric.option_open_premium
        result.open_short_premium += metric.option_open_short_premium
        result.fees += metric.fees
        result.total_legs += metric.legs_total
        result.open_legs += metric.legs_open
        result.rolls += metric.rolls
        result.assignments += metric.assignments
        result.total_initial_collateral += metric.initial_collateral
        result.dividends_received += metric.dividends_received
        result.stock_unrealized_pl += metric.stock_unrealized_pl or 0.0
        result.option_open_pl += metric.option_open_pl
        result.mark_to_market_cents = round(
            result.mark_to_market_cents
            + round(metric.option_realized_pl + metric.option_open_pl, 2)
            + round(metric.stock_realized_pl + metric.dividends_received + (metric.stock_unrealized_pl or 0.0), 2),
            2,
        )
        if metric.is_wheel:
            result.wins += metric.wins
            result.losses += metric.losses
            result.rolled_legs += metric.rolled_legs
            result.rollable_legs += metric.rollable_legs
            result.open_roll_credit += metric.open_roll_credit
            result.resolved_roll_wins += metric.resolved_roll_wins
            result.resolved_roll_losses += metric.resolved_roll_losses
            wheel_option_realized_pl += metric.wheel_core_realized_pl
            wheel_initial_collateral += metric.initial_collateral

    result.wheel_option_realized_pl = wheel_option_realized_pl
    result.spread_with_shares_realized_pl = result.spread_realized_pl + result.spread_assigned_stock_realized_pl
    result.option_realized_with_spread_shares_pl = (
        result.option_realized_pl + result.spread_assigned_stock_realized_pl
    )
    result.profit_per_day = wheel_option_realized_pl / result.open_days if result.open_days else None
    # True only when every cycle that has an open leg got a real mark for
    # all of them -- a single un-marked leg anywhere falls this back to
    # False, same "any gap taints the whole figure" rule each cycle's own
    # option_open_pl_marked already applies at the leg level.
    result.option_open_pl_marked = bool(result.open_legs) and all(
        metric.option_open_pl_marked for metric in per_cycle if metric.legs_open > 0
    )

    result.capital_deployed_now = series[-1].total if series else 0.0
    result.peak_capital = max((point.total for point in series), default=0.0)
    result.avg_capital = time_weighted_average(series)

    result.active_capital_deployed_now = series[-1].working_capital if series else 0.0
    result.peak_active_capital = max((point.working_capital for point in series), default=0.0)
    result.avg_active_capital = time_weighted_average(series, lambda point: point.working_capital)

    wheel_avg_capital = time_weighted_average(wheel_series)
    wheel_avg_active_capital = time_weighted_average(wheel_series, lambda point: point.working_capital)
    result.wheel_avg_capital = wheel_avg_capital
    result.wheel_avg_active_capital = wheel_avg_active_capital
    result.wheel_initial_collateral = wheel_initial_collateral

    result.roi_on_avg_wheel_pct, result.annualized_wheel_roc_pct = roi_and_annualized(
        wheel_option_realized_pl, wheel_avg_capital, result.open_days
    )
    result.roi_on_avg_active_capital_pct, result.annualized_active_wheel_roc_pct = roi_and_annualized(
        wheel_option_realized_pl, wheel_avg_active_capital, result.open_days
    )
    result.net_option_yield_pct, result.annualized_net_option_yield_pct = roi_and_annualized(
        wheel_option_realized_pl, wheel_initial_collateral, result.open_days
    )
    position_pl = total_position_pl(
        option_realized_pl=result.option_realized_pl,
        option_open_pl=result.option_open_pl,
        stock_realized_pl=result.stock_realized_pl,
        stock_unrealized_pl=result.stock_unrealized_pl,
        dividends_received=result.dividends_received,
    )
    result.total_position_roi_pct, result.annualized_total_position_roi_pct = roi_and_annualized(
        position_pl, result.total_initial_collateral, result.open_days
    )

    weighted = [
        (metric.avg_days_in_trade, metric.wins + metric.losses)
        for metric in per_cycle
        if metric.avg_days_in_trade is not None
    ]
    total_weight = sum(weight for _, weight in weighted)
    if total_weight:
        result.avg_days_in_trade = sum(days * weight for days, weight in weighted) / total_weight

    return result


def ticker_summary(
    cycles: Sequence[Cycle],
    through: date,
    *,
    capital_cycles: Sequence[Cycle] | None = None,
    since: date | None = None,
    current_prices: dict[str, float] | None = None,
    dividends_by_cycle: dict[str, float] | None = None,
    option_mark_prices: dict[str, float] | None = None,
) -> list[dict]:
    """Per-underlying rollup used by the P/L and premium charts.

    Same split as :func:`portfolio_metrics`: P&L figures come from ``cycles``
    (the requested window), capital figures come from ``capital_cycles`` (that
    ticker's full history, cropped to ``since``) so a position opened before the
    window still shows its real committed capital rather than appearing to
    start from zero.

    Iterates the *union* of tickers in both sets, not just ``cycles``: a wheel
    that is fully dormant during the window -- no rolls, no assignments, nothing
    -- has no P&L cycle at all once ``cycles`` is date-filtered, but it can still
    be holding real capital the whole time.  Dropping it from this table would
    make it vanish from the P&L and ROC charts precisely when it did nothing,
    which is the opposite of what a capital-utilization view is for.
    """
    prices = current_prices or {}
    dividends = dividends_by_cycle or {}

    grouped: dict[str, list[Cycle]] = {}
    for cycle in cycles:
        grouped.setdefault(cycle.underlying, []).append(cycle)

    capital_grouped: dict[str, list[Cycle]] = {}
    for cycle in (capital_cycles if capital_cycles is not None else cycles):
        capital_grouped.setdefault(cycle.underlying, []).append(cycle)

    rows: list[dict] = []
    for underlying in set(grouped) | set(capital_grouped):
        group = grouped.get(underlying, [])
        cap_group = capital_grouped.get(underlying, group)
        metrics = [
            cycle_metrics(
                cycle,
                through,
                current_price=prices.get(underlying),
                dividends=dividends.get(cycle.cycle_id, 0.0),
                option_mark_prices=option_mark_prices,
            )
            for cycle in group
        ]
        series = portfolio_capital_series(cap_group, through, since)
        average = time_weighted_average(series)
        net = sum(metric.net_realized_pl for metric in metrics)
        option_net = sum(metric.option_realized_pl for metric in metrics)
        total_initial = sum(metric.initial_collateral for metric in metrics)
        dividends_total = sum(metric.dividends_received for metric in metrics)
        stock_unrealized_total = sum(metric.stock_unrealized_pl or 0.0 for metric in metrics)
        stock_realized_total = sum(metric.stock_realized_pl for metric in metrics)
        option_open_total = sum(metric.option_open_pl for metric in metrics)
        position_pl = total_position_pl(
            option_realized_pl=option_net,
            option_open_pl=option_open_total,
            stock_realized_pl=stock_realized_total,
            stock_unrealized_pl=stock_unrealized_total,
            dividends_received=dividends_total,
        )
        # Wheel-scoped twins for the ROC / yield / PPD ratios -- a lone
        # directional call on this ticker keeps its P&L in the totals above
        # but is kept out of the ratios (see Cycle.is_wheel).
        wheel_metrics = [metric for metric in metrics if metric.is_wheel]
        wheel_option_net = sum(metric.wheel_core_realized_pl for metric in wheel_metrics)
        wheel_total_initial = sum(metric.initial_collateral for metric in wheel_metrics)
        wheel_series = portfolio_capital_series([c for c in cap_group if c.is_wheel], through, since)
        wheel_average = time_weighted_average(wheel_series)
        ticker_is_wheel = bool(wheel_metrics) or any(c.is_wheel for c in cap_group)
        # `Cycle.is_wheel` deliberately counts a bare share lot as wheel capital
        # (a wheel often starts by buying stock, and the capital charts should
        # show it) -- but a position that never actually *sells* a put or call
        # against those shares is an ordinary buy-and-hold, and the
        # premium-return ratios below (Wheel ROC, Net Option Yield, PPD) are
        # undefined for it, not 0%. Gate them on the presence of a real
        # CSP/covered-call leg anywhere in the (since-cropped) ticker's history,
        # so a genuinely dormant wheel still reports its ratios while a
        # buy-and-hold gets N/A. Deliberately NOT keyed on `cycle.assignments`:
        # a real wheel that took a put assignment still carries its CSP leg
        # here, whereas a lone ASSIGNED row with no option leg behind it (an
        # incomplete export, or a non-option corporate action) is not evidence
        # the wheel was ever run -- e.g. a stock averaged down over months with
        # a stray assignment row and zero premium collected.
        ran_the_wheel = any(
            leg.strategy in WHEEL_STRATEGIES for cycle in cap_group for leg in cycle.legs
        )
        ticker_wheel_cycles = [cycle for cycle in cap_group if cycle.is_wheel]
        ticker_open_days = open_day_count(wheel_open_intervals(ticker_wheel_cycles, through, since))
        if ran_the_wheel:
            roi_on_avg_wheel_pct, annualized_wheel_roc_pct = roi_and_annualized(
                wheel_option_net, wheel_average, ticker_open_days
            )
            net_option_yield_pct, annualized_net_option_yield_pct = roi_and_annualized(
                wheel_option_net, wheel_total_initial, ticker_open_days
            )
        else:
            roi_on_avg_wheel_pct = annualized_wheel_roc_pct = None
            net_option_yield_pct = annualized_net_option_yield_pct = None
        total_position_roi_pct, annualized_total_position_roi_pct = roi_and_annualized(
            position_pl, total_initial, ticker_open_days
        )
        rows.append(
            {
                "underlying": underlying,
                "cycles": len(group),
                "active": sum(1 for cycle in cap_group if cycle.status == ACTIVE),
                "capital_estimated": any(cycle.capital_estimated for cycle in cap_group),
                "premium_received": sum(metric.premium_received for metric in metrics),
                "premium_paid": sum(metric.premium_paid for metric in metrics),
                "option_realized_pl": option_net,
                "wheel_core_realized_pl": sum(metric.wheel_core_realized_pl for metric in metrics),
                "hedge_realized_pl": sum(metric.hedge_realized_pl for metric in metrics),
                "spread_realized_pl": sum(metric.spread_realized_pl for metric in metrics),
                "stock_realized_pl": sum(metric.stock_realized_pl for metric in metrics),
                "net_realized_pl": net,
                "open_premium": sum(metric.option_open_premium for metric in metrics),
                "fees": sum(metric.fees for metric in metrics),
                "legs": sum(metric.legs_total for metric in metrics),
                "open_legs": sum(metric.legs_open for metric in metrics),
                "rolls": sum(metric.rolls for metric in metrics),
                "assignments": sum(metric.assignments for metric in metrics),
                "wins": sum(metric.wins for metric in wheel_metrics),
                "losses": sum(metric.losses for metric in wheel_metrics),
                "is_wheel": ticker_is_wheel,
                "avg_capital": average,
                # The real numerator/denominators behind this row's ratios, so
                # the UI can quote them instead of the all-cycle totals above.
                "wheel_option_realized_pl": wheel_option_net,
                "wheel_avg_capital": wheel_average,
                "wheel_initial_collateral": wheel_total_initial,
                "peak_capital": max((point.total for point in series), default=0.0),
                "capital_now": series[-1].total if series else 0.0,
                # Days a wheel cycle was open: the PPD and annualizing denominator.
                "open_days": ticker_open_days,
                "profit_per_day": wheel_option_net / ticker_open_days if ran_the_wheel and ticker_open_days else None,
                # PPD's numerator: option P/L from wheel cycles only.
                "wheel_option_realized_pl": wheel_option_net,
                "roi_on_avg_wheel_pct": roi_on_avg_wheel_pct,
                "annualized_wheel_roc_pct": annualized_wheel_roc_pct,
                "total_initial_collateral": total_initial,
                "dividends_received": dividends_total,
                "stock_unrealized_pl": stock_unrealized_total,
                "option_open_pl": option_open_total,
                "net_option_yield_pct": net_option_yield_pct,
                "annualized_net_option_yield_pct": annualized_net_option_yield_pct,
                "total_position_roi_pct": total_position_roi_pct,
                "annualized_total_position_roi_pct": annualized_total_position_roi_pct,
            }
        )
    # Ticker breaks ties: the rows are built in set order, which changes
    # between processes (hash randomization).
    rows.sort(key=lambda row: (-row["net_realized_pl"], row["underlying"]))
    return rows


def realized_pl_series(cycles: Sequence[Cycle], *, books: Set[str] | None = None) -> list[dict]:
    """Cumulative option premium P/L and stock P/L, by event date.

    ``option_pl`` is the net option cash flow -- credits received minus debits
    paid to close, dated to when each leg closes -- and never reflects the
    underlying's price. ``stock_pl`` is realized gain/loss from selling
    shares: a separate source of profit or loss driven by price movement, not
    premium. ``total_pl`` is their sum, the full wheel result.

    ``books`` keeps only option legs in those books (see :func:`leg_book`); the
    PPD track passes ``{WHEEL_BOOK}`` so it matches the headline's wheel-only
    numerator. ``None`` counts every leg.
    """
    daily: dict[date, list[float]] = {}

    for cycle in cycles:
        legs_by_book = leg_book(cycle) if books is not None else None
        for leg in cycle.legs:
            if legs_by_book is not None and legs_by_book[leg.leg_id] not in books:
                continue
            for close in leg.closes:
                slot = daily.setdefault(close.date, [0.0, 0.0])
                slot[0] += leg.cash_per_contract * close.contracts + close.cash
        for lot in cycle.share_lots:
            for disposal in lot.disposals:
                if disposal["basis_known"]:
                    daily.setdefault(disposal["date"], [0.0, 0.0])[1] += disposal["realized"]

    rows: list[dict] = []
    cumulative_option = cumulative_stock = 0.0
    for day in sorted(daily):
        option_pl, stock_pl = daily[day]
        cumulative_option += option_pl
        cumulative_stock += stock_pl
        rows.append(
            {
                "date": day.isoformat(),
                "option_pl": option_pl,
                "stock_pl": stock_pl,
                "total_pl": option_pl + stock_pl,
                "cum_option_pl": cumulative_option,
                "cum_stock_pl": cumulative_stock,
                "cum_total_pl": cumulative_option + cumulative_stock,
            }
        )
    return rows


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def day_intervals_from_iso(pairs: Iterable[Sequence[str]]) -> list[tuple[date, date]]:
    """Turn stored ISO ``(first, last)`` open-day pairs back into dates."""
    return [(date.fromisoformat(first), date.fromisoformat(last)) for first, last in pairs]


def weekly_ppd_series(
    pnl_rows: Sequence[dict],
    open_intervals: Sequence[tuple[date, date]],
    through: date,
) -> list[dict]:
    """Wheel Profit-Per-Day resolved to ISO weeks, two tracks per week.

    ``pnl_rows`` is :func:`realized_pl_series` output (or the same-shaped
    combined series): one row per date something closed, carrying ``option_pl``
    (realized option cash flow, never stock). ``open_intervals`` are the merged
    wheel-open day ranges (:func:`wheel_open_intervals`), the PPD denominator;
    ``through`` is the series end.

    Per week (Monday-anchored, zero-filled between the first and last active
    week):

    * ``weekly_ppd`` -- that week's realized option P&L / 7. Spiky by nature:
      realized P&L lands in lumps when legs close, so a quiet week reads $0/day.
    * ``cum_ppd`` -- running option P&L / running wheel-open days up to that
      week's end. This is "the wheel's PPD as of that week"; its final point
      equals the headline Profit-Per-Day tile (both are
      ``option_realized_pl / open_days``).
    """
    by_week: dict[date, float] = {}
    for row in pnl_rows:
        day = row["date"] if isinstance(row["date"], date) else date.fromisoformat(row["date"])
        by_week[_monday(day)] = by_week.get(_monday(day), 0.0) + (row.get("option_pl") or 0.0)

    if not by_week:
        return []

    first_week = min(by_week)
    # Runs to the week holding ``through`` even when nothing closed after an
    # earlier week: stopping at the last active week would measure that
    # week's running PPD to ``through`` (the headline's days) and drop the
    # quiet weeks in between.
    last_week = _monday(through)

    rows: list[dict] = []
    cum = 0.0
    week = first_week
    while week <= last_week:
        week_pl = by_week.get(week, 0.0)
        cum += week_pl
        week_end = week + timedelta(days=6)
        # Denominator = wheel-open days up to this week's end. The final (usually
        # partial) week counts through ``through`` itself, so the last point is
        # exactly option_realized_pl / open_days -- the headline PPD.
        horizon = through if week == last_week else min(week_end, through)
        cum_days = open_day_count(
            merge_day_intervals(
                (first, min(last, horizon)) for first, last in open_intervals if first <= horizon
            )
        )
        rows.append(
            {
                "period": week.isoformat(),
                "week_start": week.isoformat(),
                "week_end": week_end.isoformat(),
                "option_pl": round(week_pl, 2),
                "weekly_ppd": round(week_pl / 7.0, 2),
                "cum_option_pl": round(cum, 2),
                "cum_days": cum_days,
                # No wheel day yet means no per-day rate, never a divide by zero.
                "cum_ppd": round(cum / cum_days, 2) if cum_days else None,
            }
        )
        week += timedelta(days=7)
    return rows


def _month_start(day: date) -> date:
    return date(day.year, day.month, 1)


def _month_end(start: date) -> date:
    return date(start.year, 12, 31) if start.month == 12 else date(start.year, start.month + 1, 1) - timedelta(days=1)


def _next_month_start(start: date) -> date:
    return date(start.year + 1, 1, 1) if start.month == 12 else date(start.year, start.month + 1, 1)


def periodic_pl_series(cycles: Sequence[Cycle], through: date, granularity: str) -> list[dict]:
    """Option P/L / Stock P/L / Total Realized P/L, one row per ISO week
    (Monday-anchored) or calendar month -- the Dashboard's "Periodic P/L" card,
    one bucket size shared by both weekly and monthly rows so the frontend can
    toggle without a refetch.

    Every figure here is a period *flow*, summed from ``cycles`` (typically the
    caller's ticker/date/status-filtered cycles, matching ``pnl_series``
    elsewhere): whatever realized option/stock P/L landed in that bucket -- the
    same event-dated figures :func:`realized_pl_series` reports day by day
    (option legs dated to close, share lots dated to disposal). A quiet bucket
    is a real $0, not a gap. ``option_pl`` and ``stock_pl`` are the two
    sources; ``total_realized_pl`` is their sum, deliberately realized-only --
    it matches ``net_realized_pl`` everywhere else on the dashboard (the Cycles
    table, Realized P/L by ticker) rather than blending in an unrealized figure.

    An earlier version of this also carried ``open_pl``, a running
    mark-to-market snapshot of still-held shares -- withdrawn because it isn't
    a period flow like the other three (a level dropped into a table of
    flows), and the figure it wants already exists per-position elsewhere
    (the Trade Log, the Open Positions table's breakeven coloring).

    Buckets run from the first realized flow through ``through``'s own bucket,
    zero-filled in between -- never fabricated before that start or after
    ``through``.
    """
    if granularity not in ("week", "month"):
        raise ValueError(f"unknown granularity: {granularity!r}")
    bucket_start = _monday if granularity == "week" else _month_start
    bucket_end = (lambda start: start + timedelta(days=6)) if granularity == "week" else _month_end
    next_bucket = (lambda start: start + timedelta(days=7)) if granularity == "week" else _next_month_start

    flows: dict[date, list[float]] = {}
    for row in realized_pl_series(cycles):
        day = row["date"] if isinstance(row["date"], date) else date.fromisoformat(row["date"])
        slot = flows.setdefault(bucket_start(day), [0.0, 0.0])
        slot[0] += row["option_pl"]
        slot[1] += row["stock_pl"]

    if not flows:
        return []

    start = min(flows)
    last = bucket_start(through)
    rows: list[dict] = []
    while start <= last:
        end = bucket_end(start)
        option_pl, stock_pl = flows.get(start, (0.0, 0.0))

        row = {
            "period": start.isoformat() if granularity == "week" else f"{start.year:04d}-{start.month:02d}",
            "option_pl": round(option_pl, 2),
            "stock_pl": round(stock_pl, 2),
            "total_realized_pl": round(option_pl + stock_pl, 2),
        }
        if granularity == "week":
            row["week_start"] = start.isoformat()
            row["week_end"] = end.isoformat()
        else:
            row["year"] = start.year
            row["month"] = start.month
        rows.append(row)
        start = next_bucket(start)
    return rows


def leg_rows(cycle: Cycle) -> list[dict]:
    """Flatten a cycle's legs for the detail table and timeline chart."""
    rows: list[dict] = []
    for leg in cycle.legs:
        paired_contracts = sum(leg.paired_contracts.values())
        naked_contracts = leg.contracts - paired_contracts
        rows.append(
            {
                "leg_id": leg.leg_id,
                "cycle_id": leg.cycle_id,
                "symbol": leg.occ_symbol,
                "underlying": leg.underlying,
                "right": leg.right,
                "strike": leg.strike,
                "expiry": leg.expiry.isoformat() if leg.expiry else None,
                "side": leg.side,
                "strategy": leg.strategy,
                "shares_tracked": leg.shares_tracked,
                "open_date": leg.open_date.isoformat(),
                "open_action": leg.open_action,
                "contracts": leg.contracts,
                "open_price": leg.open_price,
                "open_cash": leg.open_cash,
                "close_date": leg.close_date.isoformat() if leg.close_date else None,
                "remaining": leg.remaining_contracts,
                "outcome": leg.outcome,
                "realized_pl": leg.realized_pl,
                "open_premium": leg.open_premium,
                "fees": leg.total_fees,
                "days_held": leg.days_held,
                # Naked-only: contracts paired into a Spread report $0 extra
                # here, since their (smaller, netted) collateral is already
                # counted once at the Spread's own level -- see
                # wheel.metrics.capital_timeline and payload["spreads"].
                "collateral": leg.collateral_per_contract * naked_contracts,
                "paired_contracts": paired_contracts,
                "naked_contracts": naked_contracts,
                "spread_ids": list(leg.paired_contracts.keys()),
                "opened_by_roll": leg.open_roll_id,
                "is_wheel_leg": leg.strategy in WHEEL_STRATEGIES,
                "closes": [
                    {
                        "date": close.date.isoformat(),
                        "action": close.action,
                        "contracts": close.contracts,
                        "price": close.price,
                        "cash": close.cash,
                        "roll_id": close.roll_id,
                    }
                    for close in leg.closes
                ],
            }
        )
    rows.sort(key=lambda row: (row["open_date"], row["symbol"]))
    return rows


# --------------------------------------------------------------------------
# Wheel-state breakdown ("Puts or calls: where the wheel is right now")
# --------------------------------------------------------------------------

_WHEEL_STATE_KEYS = ("puts", "calls", "holding", "other")

# The finest-grained split, one level below the four phase buckets, so the
# dashboard's nested donut can show every dollar and let a reader reconcile
# it against the "Capital deployed" chart. `parts[k]` reconciles to `buckets`:
#   put_collateral            -> puts
#   calls_cost_basis          -\
#   calls_strike_estimate     -/ calls   (real basis + the pre-export proxy)
#   holding_cost_basis        -> holding
#   long_option_debit         -\
#   spread_collateral         -/ other
_WHEEL_STATE_PART_KEYS = (
    "put_collateral",
    "calls_cost_basis",
    "calls_strike_estimate",
    "holding_cost_basis",
    "long_option_debit",
    "spread_collateral",
)


def wheel_state_breakdown(cycles: Sequence[Cycle], through: date) -> dict:
    """Current wheel capital, split by phase, across every ACTIVE cycle.

    Pass the *capital*-scoped cycle set (``capital_cycles`` in
    ``wheel/api.py``), never the P&L-scoped ``cycles`` -- this answers "how
    much capital is committed right now," a state question, not an
    event-window one. A cycle whose opening trade sits outside a date filter
    (e.g. a position opened in November, still active, viewed under a
    "year to date" filter starting January 1) is invisible to the
    P&L-scoped cycle list entirely, understating this exactly the way
    ``docs/metrics.md``'s "Filtering" section already documents and solves
    for the Capital deployed chart via this same capital_cycles/``since``
    split -- this function is that same fix applied to this new figure.

    Splits by capital component within one cycle, not by classifying the
    whole cycle one way: a cycle holding shares from an earlier assignment
    while separately running a fresh cash-secured put has capital in both
    phases at once, and bucketing the whole cycle by "shares present?" would
    hide the put side entirely.

    Returns ``{"buckets": {key: {"amount", "cycles", "tickers"}, ...},
    "active_cycles": N}`` for ``key`` in puts/calls/holding/other. "cycles"
    per bucket counts cycles that have *any* capital in that bucket (so a
    dual-phase cycle counts in more than one bucket); "active_cycles" is the
    unique count of ACTIVE cycles considered, regardless of bucket.
    """
    buckets: dict[str, dict] = {
        key: {"amount": 0.0, "cycle_ids": set(), "tickers": set()} for key in _WHEEL_STATE_KEYS
    }
    parts: dict[str, float] = {key: 0.0 for key in _WHEEL_STATE_PART_KEYS}
    active_cycle_ids: set[str] = set()

    for cycle in cycles:
        if cycle.status != ACTIVE:
            continue
        points = capital_timeline(cycle, through)
        if not points:
            continue
        active_cycle_ids.add(cycle.cycle_id)
        latest = points[-1]

        # Take the idle-vs-call-backing split straight from `capital_timeline`'s
        # own `idle_stock_basis` rather than re-deciding it here -- that is the
        # authoritative figure the "Capital deployed" chart bands, so deriving
        # it a second way (a `has_open_covered_call` check that differs subtly
        # on a cycle with an untracked-shares call plus separate idle tracked
        # shares) is exactly how the two charts drifted apart.
        call_backed_basis = latest.stock_basis - latest.idle_stock_basis
        part_split = {
            "put_collateral": latest.put_collateral,
            "calls_cost_basis": call_backed_basis,
            "calls_strike_estimate": latest.call_collateral,
            "holding_cost_basis": latest.idle_stock_basis,
            "long_option_debit": latest.long_premium,
            "spread_collateral": latest.spread_collateral,
        }
        for key, amount in part_split.items():
            parts[key] += amount

        split = {
            "puts": part_split["put_collateral"],
            "calls": part_split["calls_cost_basis"] + part_split["calls_strike_estimate"],
            "holding": part_split["holding_cost_basis"],
            "other": part_split["long_option_debit"] + part_split["spread_collateral"],
        }
        for key, amount in split.items():
            if amount <= 1e-9:
                continue
            bucket = buckets[key]
            bucket["amount"] += amount
            bucket["cycle_ids"].add(cycle.cycle_id)
            bucket["tickers"].add(cycle.underlying)

    return {
        "buckets": {
            key: {
                "amount": round(bucket["amount"], 2),
                "cycles": len(bucket["cycle_ids"]),
                "tickers": sorted(bucket["tickers"]),
            }
            for key, bucket in buckets.items()
        },
        "parts": {key: round(amount, 2) for key, amount in parts.items()},
        "active_cycles": len(active_cycle_ids),
    }


# --------------------------------------------------------------------------
# Wheel-only money-weighted return
# --------------------------------------------------------------------------
#
# Annualized Wheel ROC (above) answers "option P/L over time-weighted average
# capital" -- a single ratio, blind to exactly when capital moved. XIRR is
# the sharper tool when that timing matters: the single annualized rate that
# reconciles every dated dollar in and out against a terminal value (see
# wheel.benchmark, which already does this for the *whole account* against a
# same-timing SPY replay). The two functions below build the same kind of
# dated cash-flow list, but scoped to *only* the wheel -- isolated from every
# other holding in the account (buy-and-hold ETFs, non-wheel stock, etc.),
# which the whole-account XIRR necessarily blends in since it only sees a
# single terminal total_value with no notion of "which dollars are wheel
# dollars." wheel.api.Dashboard wraps both into an actual XIRR % using
# wheel.benchmark.compare_to_benchmark (with no benchmark side -- there's no
# SPY replay here, just the wheel's own rate).
#
# Sign convention matches wheel.benchmark.CashFlowEvent: positive = capital
# committed TO the wheel (a contribution), negative = capital -- plus
# whatever it earned or lost -- returned FROM the wheel (a withdrawal).
#
# Both functions count a paired credit spread at its width, the same capital
# capital_timeline reports, and leave out dividends received on held shares.
# Together they tie out: ending value less net money in, plus dividends, is the
# mark-to-market P/L of the wheels they cover.


def _cycle_writes_covered_calls(cycle: Cycle) -> bool:
    """Has this cycle ever written a covered call, on *any* of its shares --
    regardless of how those shares were acquired?

    The line ``wheel_cash_flow_events``/``wheel_terminal_value`` draw between
    "wheel capital" and "not wheel capital" is this, not how a lot was
    acquired: a share lot that never backs a call is an idle hold, no
    different from a stray buy-and-hold ETF sitting in the same account (see
    ``wheel_state_breakdown``'s Holding Shares bucket, which excludes it the
    same way) -- but the moment a cycle writes even one covered call, every
    share in it is capital committed to generating wheel income, whether
    those particular shares came from a put assignment or were bought
    outright specifically to write calls against (a common, legitimate way to
    run this strategy that assignment-only tracking would otherwise miss
    entirely -- see the caller-facing note on why this matters). Cycle-level,
    not lot-level or day-level: the same granularity ``wheel_state_breakdown``
    already uses for its own Covered Calls/Holding Shares split.
    """
    return any(leg.strategy == COVERED_CALL for leg in cycle.legs)


def _assignment_lot_dates(cycle: Cycle) -> set[date]:
    """Every date this cycle acquired shares via a put assignment, whether or
    not the resulting ShareLot ended up tagged ``FROM_PUT_ASSIGNMENT``.

    ``ShareLot.source`` alone under-detects: ``WheelEngine`` only tags a lot
    ``FROM_PUT_ASSIGNMENT`` when it has to *synthesize* the share movement
    (Fidelity's option history has no equity fill to point to). When the
    export *does* carry a real "YOU BOUGHT ASSIGNED PUTS ..." stock-purchase
    row for the same event -- the common case, not the exception, in a real
    Fidelity export -- the engine deliberately routes it through the normal
    stock-purchase path instead of synthesizing a second lot on top of it
    (see ``WheelEngine._apply_assignment``'s own comment: "synthesizing here
    as well would book the shares twice"), which correctly avoids double-
    counting *shares* but leaves the resulting lot tagged ``FROM_PURCHASE``
    even though the cash came from the very put contribution
    ``wheel_cash_flow_events`` already counted. ``cycle.assignments`` is
    populated on *both* paths alike. Only for day-level questions: shares bought on
    an assignment day share the date, so to ask whether one lot came from an
    assignment use ``ShareLot.from_put_assignment``.
    """
    return {a.date for a in cycle.assignments if a.direction == "ACQUIRE"}


def _open_option_capital(cycle: Cycle, leg: OptionLeg, day: date) -> float:
    """Capital one option leg ties up at the end of ``day``, by
    :func:`capital_timeline`'s rule: a paired credit spread's width sits on its
    short leg, and whatever isn't paired (any more) counts in full.
    """
    leg_by_id = {other.leg_id: other for other in cycle.legs}
    spread_capital = paired = 0.0
    for spread in cycle.spreads:
        if leg.leg_id not in (spread.short_leg_id, spread.long_leg_id):
            continue
        active = _active_spread_contracts(spread, leg_by_id, day)
        paired += active
        if leg.leg_id == spread.short_leg_id:
            spread_capital += active * spread.collateral_per_contract
    unpaired = max(leg.remaining_contracts_on(day) - paired, 0.0)
    return spread_capital + unpaired * leg.collateral_per_contract


def _spread_leg_events(cycle: Cycle, leg: OptionLeg) -> list[tuple[date, float, str]]:
    """Dated flows for a leg paired into a credit spread. Its capital changes
    whenever either side of the spread closes, so each day's flow is the change
    in capital less what that day's closes earned. An assigned put needs its
    whole strike in cash, which then sits in the shares.
    """
    partner_ids = {
        leg_id
        for spread in cycle.spreads
        if leg.leg_id in (spread.short_leg_id, spread.long_leg_id)
        for leg_id in (spread.short_leg_id, spread.long_leg_id)
    }
    days = {leg.open_date} | {
        close.date for other in cycle.legs if other.leg_id in partner_ids for close in other.closes
    }
    events: list[tuple[date, float, str]] = []
    capital_before = 0.0
    for day in sorted(day for day in days if day >= leg.open_date):
        capital = _open_option_capital(cycle, leg, day)
        closes = [close for close in leg.closes if close.date == day]
        realized = sum(leg.cash_per_contract * close.contracts + close.cash for close in closes)
        into_shares = sum(
            leg.collateral_per_contract * close.contracts
            for close in closes
            if close.action == ASSIGNED and leg.strategy == CSP
        )
        amount = capital - capital_before + into_shares - realized
        if abs(amount) > 1e-9:
            kind = "open" if amount > 0 else "close"
            events.append((day, amount, f"{cycle.underlying} {leg.strategy} {kind}"))
        capital_before = capital
    return events


def wheel_cash_flow_events(cycles: Sequence[Cycle]) -> list[tuple[date, float, str]]:
    """The wheel's own contribution/withdrawal timeline: (date, amount,
    label) tuples, one per leg open/close and per wheel-active share lot's
    acquisition/disposal.

    Each option leg's open is one contribution, sized to the capital it tied
    up (``OptionLeg.collateral_per_contract`` -- $0 for a covered call backed
    by tracked shares, since that capital is already counted via the
    ShareLot below, not the leg -- see ``collateral_per_contract``'s own
    docstring). Each close is one withdrawal, sized to that closed portion's
    own capital plus its own realized P/L (the same ``cash_per_contract *
    contracts + close.cash`` allocation ``OptionLeg.realized_pl`` uses,
    applied per close rather than summed) -- *except* a CSP assigned, whose
    capital converts into a ShareLot rather than being returned, so only its
    premium (never the collateral) is withdrawn here; the collateral itself
    reappears as that ShareLot's own disposal proceeds below, once the stock
    is actually sold. A covered call's own assignment (shares called away)
    needs no such carve-out -- its collateral is already $0 above when the
    backing shares are tracked, so its close is an ordinary premium-only
    withdrawal like any other, and the stock side is the ShareLot's disposal
    exactly as for a CSP.

    A share lot sourced from a put assignment is always included: its
    "acquisition" is the same dollars as the assigned put's own contribution
    above (skipped here, not counted twice), and that contribution already
    happened unconditionally, so its eventual release must too, whether or
    not the cycle ever went on to write a covered call against it. A lot the
    account bought outright is different -- those dollars never passed
    through an option leg, so nothing else here accounts for them -- and is
    included only once :func:`_cycle_writes_covered_calls` is true for its
    cycle, with a fresh contribution at ``lot.acquired`` sized to its cost
    basis; a plain, never-covered-call buy-and-hold lot is excluded entirely,
    same as a non-wheel ETF elsewhere in the account. Either way, once
    included, every disposal is one withdrawal sized to its own ``proceeds``
    -- which already nets basis against sale price, so no separate P/L term
    is needed the way a leg's is. A lot whose
    own basis is unknown (``FROM_PRE_HISTORY``, called away stock bought
    before this export begins) is excluded regardless -- there is no cost or
    date to build an event from.
    """
    events: list[tuple[date, float, str]] = []
    for cycle in cycles:
        if not cycle.is_wheel:
            # A lone directional/long-only cycle is not wheel capital -- same
            # exclusion the never-covered-call buy-and-hold lot gets below.
            continue
        spread_leg_ids = {leg_id for s in cycle.spreads for leg_id in (s.short_leg_id, s.long_leg_id)}
        for leg in cycle.legs:
            if leg.leg_id in spread_leg_ids:
                events.extend(_spread_leg_events(cycle, leg))
                continue
            unit = leg.collateral_per_contract
            if unit > 1e-9:
                events.append((leg.open_date, unit * leg.contracts, f"{cycle.underlying} {leg.strategy} open"))
            for close in leg.closes:
                capital_converts = close.action == ASSIGNED and leg.strategy == CSP
                released_capital = 0.0 if capital_converts else unit * close.contracts
                realized = leg.cash_per_contract * close.contracts + close.cash
                withdrawal = released_capital + realized
                if abs(withdrawal) > 1e-9:
                    events.append((close.date, -withdrawal, f"{cycle.underlying} {leg.strategy} close"))

        cycle_writes_calls = _cycle_writes_covered_calls(cycle)
        for lot in cycle.share_lots:
            if not lot.basis_known or lot.basis_per_share is None:
                continue
            assigned = lot.from_put_assignment
            if not assigned and not cycle_writes_calls:
                # A plain buy-and-hold lot the cycle never wrote a call
                # against -- not wheel capital, same as a non-wheel ETF
                # elsewhere in the account.
                continue
            if not assigned:
                # An assignment-sourced lot's "acquisition" is the same
                # dollars as its originating put's own contribution above
                # (skipped, not counted twice); a bought-outright lot has no
                # such prior event, so it gets one here -- but *only* once the
                # cycle has actually put it to work backing a call, or these
                # dollars would show up as a contribution with no matching
                # withdrawal for however long the cycle sits idle first.
                cost = lot.shares * lot.basis_per_share
                if abs(cost) > 1e-9:
                    events.append((lot.acquired, cost, f"{cycle.underlying} shares bought"))
            for disposal in lot.disposals:
                proceeds = disposal["proceeds"]
                if abs(proceeds) > 1e-9:
                    events.append((disposal["date"], -proceeds, f"{cycle.underlying} shares sold"))
    return events


def wheel_terminal_value(
    cycles: Sequence[Cycle],
    through: date,
    current_prices: dict[str, float] | None = None,
    option_mark_prices: dict[str, float] | None = None,
) -> float:
    """Today's still-committed wheel capital, marked to market where
    possible -- the terminal flow that closes out :func:`wheel_cash_flow_events`'
    XIRR.

    Every open option adds its capital (:func:`_open_option_capital`, as in the
    events above) plus its gain or loss at ``option_mark_prices``, valued like
    ``option_open_pl``: a leg with no price counts its whole premium. A currently-held
    share lot is included on the same basis the events above use --
    assignment-sourced lots always, a bought-outright lot only once its own
    cycle has written a covered call (:func:`_cycle_writes_covered_calls`) --
    marked at ``current_prices[underlying]`` when available, falling back to
    its own cost basis otherwise -- never zero, and never a lot whose own
    basis is unknown (excluded, the same "unknown means excluded, never
    zero" rule ``CycleMetrics.stock_unrealized_pl``
    already follows).

    ``through`` decides which legs count as still open (``OptionLeg.is_open``
    is a property of the leg's own closes, not of ``through`` -- passed here
    only so a future caller could crop to an earlier date; today's callers
    always pass "now").
    """
    prices = current_prices or {}
    total = 0.0
    for cycle in cycles:
        if not cycle.is_wheel:
            continue  # not wheel capital -- see wheel_cash_flow_events
        for leg in cycle.legs:
            if leg.is_open:
                total += _open_option_capital(cycle, leg, date.max)
                mark = (option_mark_prices or {}).get(leg.occ_symbol)
                total += leg.open_premium if mark is None else leg.unrealized_pl(mark)
        cycle_writes_calls = _cycle_writes_covered_calls(cycle)
        for lot in cycle.share_lots:
            if lot.remaining <= 1e-9 or not lot.basis_known or lot.basis_per_share is None:
                continue
            assigned = lot.from_put_assignment
            if not assigned and not cycle_writes_calls:
                continue
            # `.get(key, default)` only falls back when the key is *absent* --
            # a failed fetch stores the key with a `None` value (see
            # Dashboard._current_prices), which `.get` would pass straight
            # through instead of falling back to the cost-basis default.
            fetched = prices.get(cycle.underlying)
            price = fetched if fetched is not None else lot.basis_per_share
            total += price * lot.remaining
    return total
