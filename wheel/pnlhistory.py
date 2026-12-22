"""Cumulative P/L history: realized vs mark-to-market, day by day.

Feeds the Cumulative Wheel P/L chart. Two series per date ``d``:

* **Realized P/L** -- money already banked by the close of ``d``: realized
  option P/L (each leg dated to its close) + realized stock P/L (each FIFO
  disposal dated to its sale, basis-known lots only) + dividends (net of
  ticker charges, dated to payment). The option and stock parts are
  :func:`wheel.metrics.realized_pl_series` itself, so this line can never
  disagree with ``pnl_series``; dividends are added because today's
  ``mark_to_market_pl`` counts them as banked cash too, and the history must
  use the same definition as its final point. No market price ever enters it.
* **Total P/L (mark-to-market)** -- Realized P/L + unrealized stock P/L at
  ``d``'s own close:

      unrealized(d) = sum over lots held at d of shares_held(d) x (close(d) - basis_per_share)

  where a lot is held from its ``acquired`` day and each disposal removes its
  shares at the close of its own date (the engine's FIFO lots, so the cost is
  exactly the shares still held, never a blended average). A weekend or
  holiday uses the prior trading day's close.

Definitions kept identical to ``PortfolioMetrics.mark_to_market_pl`` so the
history meets today's point without a jump:

* Lots with no known cost (``basis_per_share`` None: PRE_HISTORY shares bought
  before the oldest loaded export) are left out, exactly as
  ``stock_unrealized_pl`` leaves them out. Untracked broker shares (beyond the
  ledger) never have a lot, so they are left out too.
* A $1.00 money-market fund (``marketdata.STABLE_NAV_FUNDS``, e.g. SPAXX) is
  valued at its fetched close when there is one and at its fixed share price
  on the older dates Yahoo keeps no close for; the row names it in
  ``fixed_price_tickers``. Today's point uses the live quote, also $1.00.
* Any other held ticker with no usable close that day adds nothing
  to that day's unrealized P/L, the same way ``PortfolioMetrics`` adds 0 for
  a wheel with no current price. It is never silent: the row names it in
  ``unpriced_tickers`` and the result carries a warning.
* Open option positions are valued only at the final "today" point, from the
  backend's ``option_open_pl``; there are no historical option prices, so a
  past date's Total carries no open-option value (and no invented one).

The final "today" point is the backend's own ``mark_to_market_pl``, verbatim,
with its parts. That figure is the sum of every wheel's cent-rounded parts,
so the separately rounded portfolio parts can miss it by a cent or two; the
difference is reported as its own ``rounding_adjustment`` line rather than
hidden inside one of the parts.

Realized option P/L is also given by book (``metrics.leg_book``): ``wheel``
(cash-secured puts and covered calls), ``hedge`` (long puts and calls, LEAPS
included) and ``spread`` (credit spread legs), each by the same per-close
formula ``realized_pl_series`` uses, so the three always add up to
``option_realized_pl`` (to the cent, up to rounding each book separately).

Pure: no network, no clock. The caller supplies cycles, daily closes and the
dividend payments.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable, Mapping, Sequence

from wheel.engine import Cycle
from wheel.marketdata import stable_nav
from wheel.metrics import (
    HEDGE_BOOK,
    OPTION_BOOK_NAMES,
    SPREAD_BOOK,
    leg_book,
    realized_pl_series,
    spread_assigned_lot_ids,
)

# A close older than this many calendar days before the date it values is
# treated as missing, not used. Four days covers the longest normal market
# closure (a Friday holiday plus the weekend: Thursday's close values Monday
# morning's Friday-Sunday dates); a longer gap means the price history itself
# is incomplete, and a stale close would silently misvalue the shares.
MAX_CLOSE_AGE_DAYS = 4

# Shares below this are float dust left by FIFO arithmetic, not a holding.
_SHARE_EPSILON = 1e-9

# Two realized figures closer than half a cent are the same money.
_CENT_TOLERANCE = 0.005


@dataclass(frozen=True)
class DailyClose:
    """One trading day's close. Any object with ``day`` and ``close`` works
    (``marketdata.PricePoint`` does)."""

    day: date
    close: float


@dataclass(frozen=True)
class TodayValuation:
    """The backend's current mark-to-market figures for the same view
    (``PortfolioMetrics``), dated the day they were priced."""

    valuation_date: date
    mark_to_market_pl: float
    option_realized_pl: float
    stock_realized_pl: float
    dividends_received: float
    stock_unrealized_pl: float
    option_open_pl: float
    option_open_pl_marked: bool
    # Open option P/L by book (``metrics.option_books``' ``open_pl``), adding
    # up to ``option_open_pl``; None when the caller has no split.
    option_open_pl_by_book: Mapping[str, float] | None = None


@dataclass
class _LotDelta:
    """A change, at the close of ``day``, to one ticker's held shares and to
    what those shares cost (shares x basis_per_share)."""

    day: date
    shares: float
    cost: float


def _cents(amount: float) -> float:
    # "+ 0.0" turns a rounded -0.0 into 0.0, so a tiny negative float never
    # displays as "-$0.00".
    return round(amount, 2) + 0.0


def _lot_deltas(cycles: Sequence[Cycle]) -> dict[str, list[_LotDelta]]:
    """Per ticker, every share arrival and disposal of a basis-known lot."""
    deltas: dict[str, list[_LotDelta]] = {}
    for cycle in cycles:
        for lot in cycle.share_lots:
            if lot.basis_per_share is None or lot.shares <= _SHARE_EPSILON:
                continue
            ticker_deltas = deltas.setdefault(lot.underlying, [])
            ticker_deltas.append(_LotDelta(lot.acquired, lot.shares, lot.shares * lot.basis_per_share))
            for disposal in lot.disposals:
                ticker_deltas.append(
                    _LotDelta(disposal["date"], -disposal["shares"], -disposal["shares"] * lot.basis_per_share)
                )
    for ticker_deltas in deltas.values():
        ticker_deltas.sort(key=lambda delta: delta.day)
    return deltas


def _close_for(points: Sequence, day: date) -> float | None:
    """The close on or before ``day``, or None when there is none or it is
    more than ``MAX_CLOSE_AGE_DAYS`` old."""
    index = bisect_right(points, day, key=lambda point: point.day) - 1
    if index < 0:
        return None
    point = points[index]
    if (day - point.day).days > MAX_CLOSE_AGE_DAYS:
        return None
    return point.close


def pnl_history(
    cycles: Sequence[Cycle],
    closes_by_ticker: Mapping[str, Sequence],
    through: date,
    *,
    dividend_payments: Iterable[tuple[date, float]] = (),
    today: TodayValuation | None = None,
) -> dict:
    """Per-date realized and mark-to-market P/L for ``cycles``.

    ``closes_by_ticker``: ``{TICKER: [daily closes, ascending]}``, objects
    with ``day`` and ``close``. ``dividend_payments``: ``(payment date, net
    amount)`` for every dividend / ticker charge that belongs to these cycles
    (``metrics.dividend_allocations_by_cycle``). ``through``: the view's last
    date; no historical row goes past it. ``today``: the current valuation,
    appended as the final point; None when the view is a deliberately
    historical crop.

    Returns ``{"rows": [...], "today": {...} | None, "warnings": [...]}``.
    Each row: ``date``, cumulative ``option_realized_pl`` /
    ``stock_realized_pl`` / ``dividends_received``, their sum
    ``realized_pl``, ``unrealized_stock_pl`` and ``total_pl``, and
    ``unpriced_tickers``: held tickers with no usable close that day, left out
    of ``unrealized_stock_pl``; ``fixed_price_tickers``: held money-market
    funds valued at their fixed share price because no close covers that day
    (``marketdata.stable_nav``). Every figure is cent-rounded and ``total_pl``
    is exactly ``realized_pl + unrealized_stock_pl`` as shown.
    """
    warnings: list[str] = []
    last_history_day = through
    if today is not None:
        if today.valuation_date < through:
            warnings.append(
                f"Today's valuation is dated {today.valuation_date.isoformat()}, before the view's last "
                f"date {through.isoformat()}; it was left off the chart."
            )
            today = None
        else:
            # History runs up to the day before the live valuation, past the
            # view's last transaction if need be, so every close in between
            # is plotted (otherwise the line jumps from the last trade day's
            # close straight to today's price). The valuation day itself gets
            # only the live point: a same-day close row would be a second,
            # different value for it.
            last_history_day = today.valuation_date - timedelta(days=1)

    book_daily = _option_realized_by_book_daily(cycles)
    spread_shares_daily = _spread_shares_realized_daily(cycles)
    realized_daily: dict[date, list[float]] = {}
    for row in realized_pl_series(cycles):
        realized_daily[date.fromisoformat(row["date"])] = [row["option_pl"], row["stock_pl"], 0.0]
    for paid, amount in dividend_payments:
        realized_daily.setdefault(paid, [0.0, 0.0, 0.0])[2] += amount

    lot_deltas = _lot_deltas(cycles)
    event_days = set(realized_daily)
    event_days.update(delta.day for ticker_deltas in lot_deltas.values() for delta in ticker_deltas)
    if not event_days:
        return {
            "rows": [],
            "today": _today_point(today, 0.0, warnings, dict.fromkeys(OPTION_BOOK_NAMES, 0.0), 0.0),
            "warnings": warnings,
        }

    first_day = min(event_days)
    days = {day for day in event_days if day <= last_history_day}
    for ticker in lot_deltas:
        days.update(
            point.day for point in closes_by_ticker.get(ticker) or () if first_day <= point.day <= last_history_day
        )

    rows: list[dict] = []
    option_total = stock_total = dividend_total = 0.0
    book_totals = dict.fromkeys(OPTION_BOOK_NAMES, 0.0)
    spread_shares_total = 0.0
    held_shares = {ticker: 0.0 for ticker in lot_deltas}
    held_cost = {ticker: 0.0 for ticker in lot_deltas}
    next_delta = {ticker: 0 for ticker in lot_deltas}
    fixed_prices = {ticker: stable_nav(ticker, closes_by_ticker.get(ticker) or ()) for ticker in lot_deltas}
    for day in sorted(days):
        option_pl, stock_pl, dividends = realized_daily.get(day, (0.0, 0.0, 0.0))
        option_total += option_pl
        stock_total += stock_pl
        dividend_total += dividends
        for book, amount in book_daily.get(day, {}).items():
            book_totals[book] += amount
        spread_shares_total += spread_shares_daily.get(day, 0.0)

        unrealized = 0.0
        unpriced: list[str] = []
        fixed_price: list[str] = []
        for ticker, ticker_deltas in lot_deltas.items():
            index = next_delta[ticker]
            while index < len(ticker_deltas) and ticker_deltas[index].day <= day:
                held_shares[ticker] += ticker_deltas[index].shares
                held_cost[ticker] += ticker_deltas[index].cost
                index += 1
            next_delta[ticker] = index
            if held_shares[ticker] <= _SHARE_EPSILON:
                continue
            close = _close_for(closes_by_ticker.get(ticker) or (), day)
            if close is None:
                close = fixed_prices[ticker]
                if close is None:
                    unpriced.append(ticker)
                    continue
                fixed_price.append(ticker)
            unrealized += close * held_shares[ticker] - held_cost[ticker]

        option_cents = _cents(option_total)
        stock_cents = _cents(stock_total)
        dividend_cents = _cents(dividend_total)
        realized_cents = _cents(option_cents + stock_cents + dividend_cents)
        unrealized_cents = _cents(unrealized)
        rows.append(
            {
                "date": day.isoformat(),
                "option_realized_pl": option_cents,
                **_book_fields(
                    "option_realized", {book: _cents(total) for book, total in book_totals.items()}, option_cents
                ),
                "stock_realized_pl": stock_cents,
                # The spread's own option P/L plus the realized P/L of the
                # shares its put assignments left behind (see spread_assigned_lot_ids).
                "spread_with_shares_realized_pl": _cents(book_totals[SPREAD_BOOK] + spread_shares_total),
                # Stock P/L from every other share sale (not a spread's assignment).
                "stock_other_realized_pl": _cents(stock_total - spread_shares_total),
                "dividends_received": dividend_cents,
                "realized_pl": realized_cents,
                "unrealized_stock_pl": unrealized_cents,
                "total_pl": _cents(realized_cents + unrealized_cents),
                "unpriced_tickers": sorted(unpriced),
                "fixed_price_tickers": sorted(fixed_price),
            }
        )

    realized_through = _cents(
        sum(sum(amounts) for day, amounts in realized_daily.items() if day <= through)
    )
    unpriced_days = [row for row in rows if row["unpriced_tickers"]]
    if unpriced_days:
        tickers = sorted({ticker for row in unpriced_days for ticker in row["unpriced_tickers"]})
        warnings.append(
            f"On {len(unpriced_days)} day(s) no recent closing price was found for {', '.join(tickers)}, "
            "so those shares add nothing to that day's unrealized P/L."
        )
    books_through = {
        book: _cents(sum(amounts.get(book, 0.0) for day, amounts in book_daily.items() if day <= through))
        for book in OPTION_BOOK_NAMES
    }
    spread_shares_through = sum(amount for day, amount in spread_shares_daily.items() if day <= through)
    return {
        "rows": rows,
        "today": _today_point(today, realized_through, warnings, books_through, spread_shares_through),
        "warnings": warnings,
    }


def _spread_shares_realized_daily(cycles: Sequence[Cycle]) -> dict[date, float]:
    """Realized stock P/L per sale date, only for shares from a spread's put
    assignment (``spread_assigned_lot_ids``); same disposals as the stock line."""
    daily: dict[date, float] = {}
    for cycle in cycles:
        lot_ids = spread_assigned_lot_ids(cycle)
        for lot in cycle.share_lots:
            if lot.lot_id not in lot_ids:
                continue
            for disposal in lot.disposals:
                if disposal["basis_known"]:
                    daily[disposal["date"]] = daily.get(disposal["date"], 0.0) + disposal["realized"]
    return daily


def _option_realized_by_book_daily(cycles: Sequence[Cycle]) -> dict[date, dict[str, float]]:
    """Realized option P/L per close date and book, by the exact per-close
    formula of ``realized_pl_series`` (open cash for the contracts closed
    plus the closing fill's cash)."""
    daily: dict[date, dict[str, float]] = {}
    for cycle in cycles:
        book_of = leg_book(cycle)
        for leg in cycle.legs:
            for close in leg.closes:
                slot = daily.setdefault(close.date, dict.fromkeys(OPTION_BOOK_NAMES, 0.0))
                slot[book_of[leg.leg_id]] += leg.cash_per_contract * close.contracts + close.cash
    return daily


def _today_point(
    today: TodayValuation | None,
    realized_through: float | None,
    warnings: list[str],
    option_realized_by_book: Mapping[str, float] | None = None,
    spread_shares_realized_pl: float = 0.0,
) -> dict | None:
    """The final valuation point, built from the backend's own figures.

    ``total_pl`` is ``mark_to_market_pl`` exactly. Its parts are each
    cent-rounded; ``rounding_adjustment`` is whatever they miss it by (the
    total is summed from each wheel's cent-rounded figures), so the four
    shown lines always add up to the total shown.
    """
    if today is None:
        return None
    option_realized = _cents(today.option_realized_pl)
    stock_realized = _cents(today.stock_realized_pl)
    dividends = _cents(today.dividends_received)
    realized = _cents(option_realized + stock_realized + dividends)
    unrealized_stock = _cents(today.stock_unrealized_pl)
    open_option = _cents(today.option_open_pl)
    total = _cents(today.mark_to_market_pl)
    rounding = _cents(total - realized - unrealized_stock - open_option)
    # The history and today's figures come from the same cycles, so they must
    # agree; a gap means the two calculations drifted apart. Reported, never
    # patched over: the realized line would visibly jump at today.
    if realized_through is not None and abs(realized_through - realized) > _CENT_TOLERANCE:
        warnings.append(
            f"Realized P/L today (${realized:,.2f}) does not match the realized history "
            f"(${realized_through:,.2f}); the realized line jumps at today's point."
        )
    return {
        "date": today.valuation_date.isoformat(),
        "option_realized_pl": option_realized,
        **_book_fields("option_realized", option_realized_by_book, option_realized),
        "stock_realized_pl": stock_realized,
        "spread_with_shares_realized_pl": (
            _cents(option_realized_by_book[SPREAD_BOOK] + spread_shares_realized_pl)
            if option_realized_by_book is not None
            else None
        ),
        "stock_other_realized_pl": _cents(stock_realized - spread_shares_realized_pl),
        "dividends_received": dividends,
        "realized_pl": realized,
        "unrealized_stock_pl": unrealized_stock,
        "open_option_pl": open_option,
        "open_option_pl_marked": today.option_open_pl_marked,
        **_book_fields(
            "open_option_pl",
            (
                {book: _cents(today.option_open_pl_by_book.get(book, 0.0)) for book in OPTION_BOOK_NAMES}
                if today.option_open_pl_by_book is not None
                else None
            ),
            open_option,
        ),
        "rounding_adjustment": rounding,
        "total_pl": total,
    }


_SUMMED_TODAY_FIELDS = (
    "option_realized_pl",
    "stock_realized_pl",
    "spread_with_shares_realized_pl",
    "stock_other_realized_pl",
    "dividends_received",
    "realized_pl",
    "unrealized_stock_pl",
    "open_option_pl",
    "total_pl",
)

_SUMMED_ROW_FIELDS = (
    "option_realized_pl",
    "stock_realized_pl",
    "spread_with_shares_realized_pl",
    "stock_other_realized_pl",
    "dividends_received",
    "realized_pl",
)


def combine_pnl_history(histories: Sequence[dict | None]) -> dict:
    """Add several accounts' :func:`pnl_history` results into one.

    On each date every account contributes its latest row on or before it
    (cumulative figures carry forward, like a weekend uses Friday's close);
    an account contributes nothing before its first row. A date's
    ``unpriced_tickers`` and ``fixed_price_tickers`` are every carried row's. The today point is the sum of
    every account's today point, so its total equals the sum of their
    ``mark_to_market_pl`` (what the Combined portfolio reports); dropped,
    with a warning, unless every account with history has one.
    """
    present = [history for history in histories if history]
    warnings = [warning for history in present for warning in history.get("warnings", [])]
    all_days = sorted({row["date"] for history in present for row in history["rows"]})

    rows: list[dict] = []
    positions = [0] * len(present)
    carried: list[dict | None] = [None] * len(present)
    for day in all_days:
        for account, history in enumerate(present):
            account_rows = history["rows"]
            while positions[account] < len(account_rows) and account_rows[positions[account]]["date"] <= day:
                carried[account] = account_rows[positions[account]]
                positions[account] += 1
        contributing = [row for row in carried if row is not None]
        combined = {"date": day}
        for field in _SUMMED_ROW_FIELDS:
            combined[field] = _cents(sum(row[field] for row in contributing))
        combined.update(
            _book_fields(
                "option_realized",
                _sum_books(row.get("option_realized_by_book") for row in contributing),
                combined["option_realized_pl"],
            )
        )
        combined["unrealized_stock_pl"] = _cents(sum(row["unrealized_stock_pl"] for row in contributing))
        combined["total_pl"] = _cents(combined["realized_pl"] + combined["unrealized_stock_pl"])
        for field in ("unpriced_tickers", "fixed_price_tickers"):
            combined[field] = sorted({ticker for row in contributing for ticker in row[field]})
        rows.append(combined)

    today_points = [history.get("today") for history in present]
    today = None
    if today_points and all(point is not None for point in today_points):
        valuation_dates = {point["date"] for point in today_points}
        if len(valuation_dates) == 1:
            today = {"date": valuation_dates.pop()}
            for field in _SUMMED_TODAY_FIELDS:
                today[field] = _cents(sum(point[field] for point in today_points))
            today["open_option_pl_marked"] = all(point["open_option_pl_marked"] for point in today_points)
            today.update(
                _book_fields(
                    "option_realized",
                    _sum_books(point.get("option_realized_by_book") for point in today_points),
                    today["option_realized_pl"],
                )
            )
            today.update(
                _book_fields(
                    "open_option_pl",
                    _sum_books(point.get("open_option_pl_by_book") for point in today_points),
                    today["open_option_pl"],
                )
            )
            today["rounding_adjustment"] = _cents(
                today["total_pl"] - today["realized_pl"] - today["unrealized_stock_pl"] - today["open_option_pl"]
            )
        else:
            warnings.append("Accounts were valued on different days, so today's point was left off the chart.")
    elif any(point is not None for point in today_points):
        warnings.append("Not every account has a current valuation, so today's point was left off the chart.")
    return {"rows": rows, "today": today, "warnings": warnings}


def _book_fields(prefix: str, books: Mapping[str, float] | None, total: float) -> dict:
    """``{prefix}_by_book`` and ``{prefix}_book_rounding``: each book is
    rounded to the cent on its own, so the books can miss the separately
    rounded total by a cent; that gap is its own field, never folded into a
    book. ``{prefix}_non_wheel``: hedges plus spreads, the books other than
    the wheel's, summed from the same cent-rounded books."""
    if books is None:
        return {f"{prefix}_by_book": None, f"{prefix}_book_rounding": None, f"{prefix}_non_wheel": None}
    books = dict(books)
    return {
        f"{prefix}_by_book": books,
        f"{prefix}_book_rounding": _cents(total - sum(books.values())),
        f"{prefix}_non_wheel": _cents(books[HEDGE_BOOK] + books[SPREAD_BOOK]),
    }


def _sum_books(splits: Iterable[Mapping[str, float] | None]) -> dict[str, float] | None:
    """Add per-book splits; None if any account lacks one (a partial sum
    would not add up to the combined total)."""
    splits = list(splits)
    if not splits or any(split is None for split in splits):
        return None
    return {book: _cents(sum(split.get(book, 0.0) for split in splits)) for book in OPTION_BOOK_NAMES}
